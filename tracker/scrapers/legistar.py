"""Pensacola Legistar Web API (frozen Oct 2023): meetings, items, per-member votes. Fills history before CivicClerk."""
import logging
from datetime import date, timedelta

from .. import config
from ..db import upsert
from ..util import content_hash, name_key, now_iso, sha256_bytes, write_gz_json
from .civicclerk import ensure_member
from ..util import canon_json as canon

log = logging.getLogger("tracker.legistar")
BASE = "https://webapi.legistar.com/v1"
POS = {"affirmative": "yes", "yes": "yes", "aye": "yes", "negative": "no", "no": "no", "nay": "no",
       "abstain": "abstain", "absent": "absent", "recused": "other", "not present": "absent"}


def effective_since(since: date) -> date:
    """The feed froze on 2023-10-26. A default '3 years back from today' starts after that date,
    so we take the last ~3 years of the feed itself unless the caller asked for an earlier start."""
    end = date.fromisoformat(config.LEGISTAR["last_event"])
    if since > end:
        return date(end.year - 3, end.month, end.day)
    return since


def run(con, http, run_, since: date, opts, data_dir):
    cfg = config.LEGISTAR
    client, jur = cfg["client"], cfg["jurisdiction"]
    since = effective_since(since)
    log.info("legistar window starting %s (feed ends %s)", since, cfg["last_event"])
    root = f"{BASE}/{client}"
    ts = now_iso()
    bodies = http.get_json(f"{root}/bodies")
    core_ids = set(cfg["core_body_ids"])
    for b in bodies:
        upsert(con, "bodies", {"jurisdiction": jur, "source_system": "legistar", "source_id": str(b["BodyId"])},
               {"name": b["BodyName"].strip(), "is_core": int(b["BodyId"] in core_ids), "source_url": f"{root}/bodies",
                "retrieved_at": ts, "content_hash": content_hash({"n": b["BodyName"], "core": b["BodyId"] in core_ids})})
    body_ids = {int(r["source_id"]): r["id"] for r in con.execute(
        "SELECT id, source_id FROM bodies WHERE jurisdiction=? AND source_system='legistar'", (jur,))}
    con.commit()
    flt = f"EventDate ge datetime'{since.isoformat()}' and (" + " or ".join(f"EventBodyId eq {i}" for i in sorted(core_ids)) + ")"
    events = http.get_json(f"{root}/events", params={"$filter": flt, "$orderby": "EventDate asc"})
    n = 0
    for ev in events:
        if opts.get("max_meetings") and n >= opts["max_meetings"]:
            break
        n += 1
        try:
            ts = now_iso()
            eid = ev["EventId"]
            src = f"{root}/events/{eid}"
            existing = con.execute("SELECT agenda_fetched_at, content_hash FROM meetings WHERE source_system='legistar' AND jurisdiction=? "
                                   "AND source_id=?", (jur, str(eid))).fetchone()
            h = content_hash({k: v for k, v in ev.items() if k != "EventItems"})
            mid, st = upsert(con, "meetings", {"source_system": "legistar", "jurisdiction": jur, "source_id": str(eid)},
                             {"body_id": body_ids[ev["EventBodyId"]], "title": ev["EventBodyName"].strip(),
                              "meeting_date": ev["EventDate"][:10], "start_local": f"{ev['EventDate'][:10]} {ev.get('EventTime') or ''}".strip(),
                              "location": ev.get("EventLocation"), "video_url": ev.get("EventVideoPath"),
                              "source_url": src, "portal_url": ev.get("EventInSiteURL"), "retrieved_at": ts, "content_hash": h})
            run_.count(f"legistar_meetings_{st}")
            for dt, key in (("agenda", "EventAgendaFile"), ("minutes", "EventMinutesFile")):
                if ev.get(key):
                    upsert(con, "documents", {"source_system": "legistar", "jurisdiction": jur, "source_key": f"{eid}_{dt}"},
                           {"meeting_id": mid, "doc_type": dt, "title": f"{ev['EventBodyName'].strip()} {ev['EventDate'][:10]} {dt}",
                            "url": ev[key], "portal_url": ev.get("EventInSiteURL"), "retrieved_at": ts,
                            "content_hash": sha256_bytes(ev[key].encode())})
                    # file download is cheap here (small PDFs) but optional
            if existing and existing["agenda_fetched_at"] and st == "same":
                continue
            items = http.get_json(f"{root}/events/{eid}/eventitems",
                                  params={"AgendaNote": 1, "MinutesNote": 1, "Attachments": 1})
            write_gz_json(data_dir / f"raw/legistar/event_{eid}.json.gz", items)
            for it in items:
                row = {"parent_source_id": None, "item_number": it.get("EventItemAgendaNumber"),
                       "file_number": it.get("EventItemMatterFile"),
                       "title": (it.get("EventItemTitle") or "").strip(), "description": it.get("EventItemMatterName"),
                       "fiscal_impact_text": None, "minutes_text": it.get("EventItemMinutesNote"),
                       "sort_order": it.get("EventItemAgendaSequence"), "depth": 0, "is_section": 0,
                       "source_url": f"{root}/events/{eid}/eventitems", "anchor": f"EventItemId:{it['EventItemId']}",
                       "portal_url": ev.get("EventInSiteURL"), "retrieved_at": ts, "content_hash": content_hash(it)}
                iid, ist = upsert(con, "agenda_items", {"source_system": "legistar", "meeting_id": mid,
                                                       "source_id": str(it["EventItemId"])}, row)
                run_.count(f"legistar_items_{ist}")
                for a in it.get("EventItemMatterAttachments") or []:
                    url = a.get("MatterAttachmentHyperlink")
                    if not url:
                        continue
                    _, s2 = upsert(con, "documents", {"source_system": "legistar", "jurisdiction": jur,
                                                      "source_key": f"att{a['MatterAttachmentId']}"},
                                   {"meeting_id": mid, "agenda_item_id": iid, "doc_type": "attachment",
                                    "title": a.get("MatterAttachmentName"), "url": url, "portal_url": ev.get("EventInSiteURL"),
                                    "retrieved_at": ts, "content_hash": sha256_bytes(canon(a).encode())})
                # EventItemRollCallFlag marks attendance ("ROLL CALL"), not legislative votes.
                # Per-member votes live on items that have a Pass/Fail (or a mover) and are
                # returned by /votes with VoteEventItemId equal to this item. Consent-agenda
                # children often echo the parent vote; those are stored only on the parent.
                if it.get("EventItemPassedFlag") is None and not it.get("EventItemMover"):
                    continue
                vs = http.get_json(f"{root}/eventitems/{it['EventItemId']}/votes") or []
                vs = [v for v in vs if v.get("VoteEventItemId") in (None, it["EventItemId"])]
                if not vs:
                    continue
                vurl = f"{root}/eventitems/{it['EventItemId']}/votes"
                vh = content_hash(vs)
                vid, vst = upsert(con, "votes", {"agenda_item_id": iid, "seq": 0, "extraction_method": "legistar_structured"},
                                  {"meeting_id": mid, "motion_text": it.get("EventItemActionName") or it.get("EventItemActionText"),
                                   "moved_by": it.get("EventItemMover"), "seconded_by": it.get("EventItemSeconder"),
                                   "result_raw": it.get("EventItemPassedFlagName"),
                                   "yes_count": sum(1 for v in vs if POS.get((v.get("VoteValueName") or "").lower()) == "yes"),
                                   "no_count": sum(1 for v in vs if POS.get((v.get("VoteValueName") or "").lower()) == "no"),
                                   "abstain_count": sum(1 for v in vs if POS.get((v.get("VoteValueName") or "").lower()) == "abstain"),
                                   "absent_count": sum(1 for v in vs if POS.get((v.get("VoteValueName") or "").lower()) == "absent"),
                                   "source_system": "legistar", "source_url": vurl, "anchor": f"EventItemId:{it['EventItemId']}",
                                   "confidence": "source_structured", "retrieved_at": ts, "content_hash": vh})
                run_.count(f"legistar_votes_{vst}")
                if vst == "same":
                    continue
                con.execute("DELETE FROM member_votes WHERE vote_id=?", (vid,))
                for v in vs:
                    nm = v.get("VotePersonName") or ""
                    raw = v.get("VoteValueName") or ""
                    mem = ensure_member(con, jur, nm, vurl, ts)
                    con.execute("INSERT OR IGNORE INTO member_votes(vote_id,member_id,member_name_raw,position,position_raw,source_url,"
                                "anchor,extraction_method,confidence,retrieved_at,content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                (vid, mem, nm, POS.get(raw.lower(), "other"), raw, vurl, f"VoteId:{v.get('VoteId')}",
                                 "legistar_structured", "source_structured", ts, sha256_bytes(f"{vid}|{nm}|{raw}".encode())))
                    run_.count("legistar_member_votes")
            con.execute("UPDATE meetings SET agenda_fetched_at=? WHERE id=?", (ts, mid))
            con.commit()
        except Exception as e:
            con.rollback()
            run_.error(f"legistar event {ev.get('EventId')}", e)
