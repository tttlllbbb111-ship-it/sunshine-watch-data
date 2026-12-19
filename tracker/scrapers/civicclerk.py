"""CivicClerk public OData API -> bodies, meetings, agenda_items, documents, votes/member_votes (where structured).

Deterministic: parses JSON only. Idempotent: rows are keyed on (source_system, jurisdiction, source id) and only
rewritten when the scrubbed content hash changes. Incremental: meetings are re-fetched only when the event record
changed, the meeting is recent (minutes may still be posting), or its item tree was never fetched."""
import logging
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

from .. import config, pdf
from ..db import upsert
from ..util import (content_hash, html_to_text, local_date, name_key, now_iso, sha256_bytes, write_gz_json, canon_json)

log = logging.getLogger("tracker.civicclerk")
RECENT_DAYS = 45
DOWNLOAD_TYPES = {"Agenda": "agenda", "Minutes": "minutes"}


def api(host):
    return f"https://{host}.api.civicclerk.com/v1"


def portal(host):
    return f"https://{host}.portal.civicclerk.com"


def doc_type(t):
    return {"Agenda": "agenda", "Agenda Packet": "agenda_packet", "Minutes": "minutes"}.get(t, "other")


def list_events(http, host, since: date, until: date):
    flt = f"startDateTime ge {since.isoformat()}T00:00:00Z and startDateTime le {until.isoformat()}T23:59:59Z"
    url = f"{api(host)}/Events"
    params = {"$filter": flt, "$orderby": "startDateTime asc"}
    r = http.get(url, params=params)
    if r.status_code != 200:
        raise RuntimeError(f"Events list HTTP {r.status_code}")
    while True:
        d = r.json()
        yield from d["value"]
        nxt = d.get("@odata.nextLink")
        if not nxt:
            return
        r = http.get(nxt)
        if r.status_code != 200:
            raise RuntimeError(f"Events page HTTP {r.status_code}")


def walk(items, depth=0, parent=None):
    for it in items:
        yield depth, parent, it
        yield from walk(it.get("childItems") or [], depth + 1, it)


def position_rows(v):
    for key, pos in (("yesVotes", "yes"), ("noVotes", "no"), ("abstainVotes", "abstain"), ("absentVotes", "absent")):
        for n in v.get(key) or []:
            yield n, pos


def ensure_member(con, jurisdiction, name, url, ts):
    nk = name_key(name)
    if not nk:
        return None
    mid, _ = upsert(con, "members", {"jurisdiction": jurisdiction, "name_key": nk},
                    {"full_name": name.strip(), "source_system": "civicclerk", "source_url": url,
                     "retrieved_at": ts, "content_hash": sha256_bytes(f"{jurisdiction}|{nk}".encode())})
    return mid


def scrape_item_votes(con, run, jur, meeting_id, item_id, item, source_url, ts):
    votes = item.get("minutesItemVotes") or []
    for seq, v in enumerate(votes):
        h = content_hash(v)
        names = list(position_rows(v))
        cnt = {p: sum(1 for _, q in names if q == p) for p in ("yes", "no", "abstain", "absent")}
        vid, st = upsert(con, "votes", {"agenda_item_id": item_id, "seq": seq, "extraction_method": "civicclerk_structured"},
                         {"meeting_id": meeting_id, "motion_text": v.get("motionName"), "moved_by": v.get("initiatedBy"),
                          "seconded_by": v.get("secondedBy"), "result_raw": f"passFail={v.get('passFail')}",
                          "yes_count": cnt["yes"], "no_count": cnt["no"], "abstain_count": cnt["abstain"],
                          "absent_count": cnt["absent"], "source_system": "civicclerk", "source_url": source_url,
                          "anchor": f"item:{item['id']}/vote:{seq}", "confidence": "source_structured",
                          "retrieved_at": ts, "content_hash": h})
        run.count(f"votes_{st}")
        if st == "same":
            continue
        con.execute("DELETE FROM member_votes WHERE vote_id=?", (vid,))
        for n, pos in names:
            mid = ensure_member(con, jur, n, source_url, ts)
            con.execute("INSERT OR IGNORE INTO member_votes(vote_id,member_id,member_name_raw,position,position_raw,source_url,"
                        "anchor,extraction_method,confidence,retrieved_at,content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (vid, mid, n, pos, pos, source_url, f"item:{item['id']}/vote:{seq}", "civicclerk_structured",
                         "source_structured", ts, sha256_bytes(f"{vid}|{n}|{pos}".encode())))
            run.count("member_votes")


def store_documents_for_event(con, http, run, jur, host, ev, meeting_id, data_dir, opts, ts):
    ev_id = ev["id"]
    for f in ev.get("publishedFiles") or []:
        fid = f["fileId"]
        dtype = doc_type(f["type"])
        stream = f"{api(host)}/Meetings/GetMeetingFileStream(fileId={fid},plainText=false)"
        slug = {"agenda": "agenda", "agenda_packet": "agendaPacket", "minutes": "minutes"}.get(dtype, "agenda")
        portal_url = f"{portal(host)}/event/{ev_id}/files/{slug}/{fid}"
        meta = {"fileId": fid, "type": f["type"], "name": f.get("name"), "publishOn": f.get("publishOn")}
        existing = con.execute("SELECT id, local_path, sha256, content_hash FROM documents WHERE source_system='civicclerk' "
                               "AND jurisdiction=? AND source_key=?", (jur, str(fid))).fetchone()
        want_download = (f["type"] in DOWNLOAD_TYPES) or (f["type"] == "Agenda Packet" and opts.get("packets"))
        local_path = sha = text = size = mime = None
        chash = sha256_bytes(canon_json(meta).encode())
        if existing and existing["local_path"]:
            want_download = False  # file ids are immutable per publish; re-published files get a new fileId
            chash = existing["content_hash"]
        if want_download:
            rel = f"files/civicclerk/{host}/{ev_id}_{fid}_{dtype}.pdf"
            try:
                sha, size, mime = http.download(stream, data_dir / rel, max_bytes=opts.get("max_file_bytes", 400_000_000))
                local_path, chash = rel, sha
                text = pdf.pdf_text(data_dir / rel)
                run.count("documents_downloaded")
            except Exception as e:  # keep metadata row even if download fails
                run.error(f"download {stream}", e)
        vals = {"meeting_id": meeting_id, "agenda_item_id": None, "doc_type": dtype, "title": f.get("name"),
                "url": stream, "portal_url": portal_url, "published_at": f.get("publishOn"), "retrieved_at": ts,
                "content_hash": chash}
        if local_path:
            vals.update(local_path=local_path, sha256=sha, size_bytes=size, mime_type=mime, extracted_text=text,
                        text_extracted_at=ts if text is not None else None, page_count=pdf.page_count(text))
        did, st = upsert(con, "documents", {"source_system": "civicclerk", "jurisdiction": jur, "source_key": str(fid)}, vals)
        run.count(f"documents_{st}")


def attach_rows(con, http, run, jur, host, ev_id, item_row_id, item, data_dir, opts, ts):
    for a in item.get("attachmentsList") or []:
        if a.get("isPublished") is False:
            continue
        path = a.get("mediaFullPath") or ""
        url = f"https://civicclerk.blob.core.windows.net/{path}" if path and not path.startswith("http") else path
        meta = {"id": a["id"], "fileName": a.get("fileName"), "size": a.get("fileSize"), "path": path}
        chash = sha256_bytes(canon_json(meta).encode())
        existing = con.execute("SELECT local_path FROM documents WHERE source_system='civicclerk' AND jurisdiction=? "
                               "AND source_key=?", (jur, f"att{a['id']}")).fetchone()
        vals = {"meeting_id": None, "agenda_item_id": item_row_id, "doc_type": "attachment",
                "title": a.get("fileName") or a.get("mediaFileName"), "url": url,
                "portal_url": f"{portal(host)}/event/{ev_id}/files/attachment/{a['id']}",
                "mime_type": a.get("contentType"), "size_bytes": a.get("fileSize"), "retrieved_at": ts,
                "content_hash": chash}
        row = con.execute("SELECT meeting_id FROM agenda_items WHERE id=?", (item_row_id,)).fetchone()
        vals["meeting_id"] = row["meeting_id"]
        if opts.get("attachments") and not (existing and existing["local_path"]) and a.get("pdfVersionFullPath") \
                and (a.get("fileSize") or 0) < opts.get("max_attachment_bytes", 60_000_000):
            rel = f"files/civicclerk/{host}/att/{ev_id}_{a['id']}.pdf"
            try:  # signed URL is used transiently, never stored
                sha, size, mime = http.download(a["pdfVersionFullPath"], data_dir / rel)
                text = pdf.pdf_text(data_dir / rel)
                vals.update(local_path=rel, sha256=sha, size_bytes=size, content_hash=sha, extracted_text=text,
                            text_extracted_at=ts if text is not None else None, page_count=pdf.page_count(text))
                run.count("attachments_downloaded")
            except Exception as e:
                run.error(f"attachment {a['id']}", e)
        _, st = upsert(con, "documents", {"source_system": "civicclerk", "jurisdiction": jur, "source_key": f"att{a['id']}"}, vals)
        run.count(f"attachments_meta_{st}")


def scrape_meeting_items(con, http, run, jur, host, meeting_id, ev, data_dir, opts, ts):
    aid = ev["agendaId"]
    url = f"{api(host)}/Meetings/{aid}"
    m = http.get_json(url)
    raw_rel = f"raw/civicclerk/{host}/meeting_{aid}.json.gz"
    write_gz_json(data_dir / raw_rel, m)
    n_items = 0
    for depth, parent, it in walk(m.get("items") or []):
        title = html_to_text(it.get("agendaObjectItemName")) or ""
        desc = html_to_text(it.get("agendaObjectItemDescription"))
        minutes = html_to_text(it.get("agendaObjectItemMinutesHtmlContent"))
        fileno = it.get("resolutionFormattedNumber") or it.get("ordinanceFormattedNumber") or None
        core = {k: v for k, v in it.items() if k not in ("childItems",)}
        h = content_hash(core)
        row = {"parent_source_id": str(parent["id"]) if parent else None,
               "item_number": it.get("agendaObjectItemNumber") or None, "file_number": fileno, "title": title,
               "description": desc, "fiscal_impact_text": html_to_text(it.get("fiscalImpactSummary")),
               "minutes_text": minutes, "sort_order": it.get("sortOrder"), "depth": depth,
               "is_section": int(bool(it.get("isSection"))), "source_url": url, "anchor": f"item:{it['id']}",
               "portal_url": f"{portal(host)}/event/{ev['id']}/overview", "retrieved_at": ts, "content_hash": h}
        iid, st = upsert(con, "agenda_items", {"source_system": "civicclerk", "meeting_id": meeting_id,
                                              "source_id": str(it["id"])}, row)
        n_items += 1
        run.count(f"items_{st}")
        scrape_item_votes(con, run, jur, meeting_id, iid, it, url, ts)
        attach_rows(con, http, run, jur, host, ev["id"], iid, it, data_dir, opts, ts)
    con.execute("UPDATE meetings SET agenda_fetched_at=?, raw_path=? WHERE id=?", (ts, raw_rel, meeting_id))
    return n_items


def run(con, http, run_, jurisdictions, since: date, opts, data_dir):
    until = date.today() + timedelta(days=45)
    for jur in jurisdictions:
        cfg = config.CIVICCLERK[jur]
        host = cfg["host"]
        ts = now_iso()
        # bodies
        cats = http.get_json(f"{api(host)}/EventCategories")["value"]
        core = set(cfg["core_categories"])
        for c in cats:
            upsert(con, "bodies", {"jurisdiction": jur, "source_system": "civicclerk", "source_id": str(c["id"])},
                   {"name": c["categoryDesc"], "is_core": int(c["categoryDesc"] in core),
                    "source_url": f"{api(host)}/EventCategories", "retrieved_at": ts,
                    "content_hash": content_hash({"n": c["categoryDesc"], "core": c["categoryDesc"] in core})})
        body_ids = {r["name"]: r["id"] for r in con.execute(
            "SELECT id,name FROM bodies WHERE jurisdiction=? AND source_system='civicclerk'", (jur,))}
        con.commit()
        seen = 0
        try:
            events = list(list_events(http, host, since, until))
        except Exception as e:
            run_.error(f"{jur} events list", e)
            continue
        for ev in events:
            cat = ev.get("categoryName") or ev.get("eventCategoryName")
            if cat not in core or ev.get("isDeleted") or ev.get("isPublished") not in ("Published", True):
                run_.count(f"{jur}_events_skipped_noncore_or_unpublished")
                continue
            if opts.get("max_meetings") and seen >= opts["max_meetings"]:
                break
            seen += 1
            try:
                ts = now_iso()
                ev_hash = content_hash(ev)
                start = local_date(ev.get("startDateTime"))
                loc = ev.get("eventLocation")
                loc_s = ", ".join(str(loc[k]) for k in ("address1", "city", "state") if isinstance(loc, dict) and loc.get(k)) or None
                vid = ev.get("mediaSourcePath") or ev.get("externalMediaUrl") or None
                existing = con.execute("SELECT id, content_hash, agenda_fetched_at FROM meetings WHERE source_system='civicclerk' "
                                       "AND jurisdiction=? AND source_id=?", (jur, str(ev["id"]))).fetchone()
                mid, st = upsert(con, "meetings", {"source_system": "civicclerk", "jurisdiction": jur,
                                                   "source_id": str(ev["id"])},
                                 {"body_id": body_ids[cat], "agenda_source_id": str(ev["agendaId"]) if ev.get("agendaId") else None,
                                  "title": ev.get("eventName"), "meeting_date": start[:10] if start else None,
                                  "start_local": start, "location": loc_s, "video_url": vid,
                                  "source_url": f"{api(host)}/Events?$filter=id eq {ev['id']}".replace(" ", "%20"),
                                  "portal_url": f"{portal(host)}/event/{ev['id']}/overview", "retrieved_at": ts,
                                  "content_hash": ev_hash})
                run_.count(f"{jur}_meetings_{st}")
                recent = bool(start) and (date.today() - date.fromisoformat(start[:10])).days <= RECENT_DAYS
                need_items = ev.get("agendaId") and (st != "same" or recent or not (existing and existing["agenda_fetched_at"]))
                store_documents_for_event(con, http, run_, jur, host, ev, mid, data_dir, opts, ts)
                if need_items:
                    n = scrape_meeting_items(con, http, run_, jur, host, mid, ev, data_dir, opts, ts)
                    run_.count(f"{jur}_meetings_items_fetched")
                con.commit()
            except Exception as e:
                con.rollback()
                run_.error(f"{jur} event {ev.get('id')}", e)
                log.warning("event %s failed: %s", ev.get("id"), e)
        log.info("%s: %s core meetings processed", jur, seen)
