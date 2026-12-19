"""Batch extraction: minutes text already in the DB -> extracted_votes / extracted_member_votes (idempotent)."""
import hashlib, json, re
from datetime import date

from ..db import upsert
from ..util import name_key, now_iso
from . import bcc, llm, pensacola
from .common import page_of, surname


def _doc_rows(con, jurisdictions, since):
    q = """SELECT d.id doc_id, d.jurisdiction, d.meeting_id, d.url, d.portal_url, d.extracted_text text, d.published_at,
                  m.meeting_date, m.title mtitle
           FROM documents d JOIN meetings m ON m.id=d.meeting_id
           WHERE d.doc_type='minutes' AND d.extracted_text IS NOT NULL AND m.source_system='civicclerk'
             AND d.jurisdiction IN (%s) ORDER BY m.meeting_date, d.id""" % ",".join("?" * len(jurisdictions))
    rows = con.execute(q, jurisdictions).fetchall()
    latest = {}
    for r in rows:  # latest minutes document per meeting
        k = r["meeting_id"]
        if k not in latest or (r["published_at"] or "", r["doc_id"]) > (latest[k]["published_at"] or "", latest[k]["doc_id"]):
            latest[k] = r
    out = list(latest.values())
    if since:
        return out, [r for r in out if (r["meeting_date"] or "") >= since]
    return out, out


def _resolve_member(con, jur, full_name, cache):
    k = (jur, full_name)
    if k in cache:
        return cache[k]
    toks = [t for t in full_name.replace(",", " ").split() if t.strip(".")]
    cands = [name_key(full_name), name_key(toks[0] + toks[-1]) if len(toks) > 1 else None]  # drop middle initials
    r = None
    for nk in filter(None, cands):
        r = con.execute("SELECT id FROM members WHERE jurisdiction=? AND name_key=?", (jur, nk)).fetchone()
        if r:
            break
    if not r and len(toks) > 1:  # same surname + same first initial (e.g. Mike/Michael); lowest id = the seeded canonical row
        sk, fi = name_key(surname(full_name)), name_key(toks[0])[:1]
        rows = con.execute("SELECT id, name_key FROM members WHERE jurisdiction=? AND name_key LIKE ? ORDER BY id", (jur, fi + "%" + sk)).fetchall()
        r = rows[0] if rows else None
    cache[k] = r["id"] if r else None
    return cache[k]


# ------------------------------------------------------------ cross-check against structured votes
def _toks(s):
    return {t for t in re.findall(r"[a-z0-9]{4,}", (s or "").lower())}


def _structured(con, meeting_id):
    items = {}
    for v in con.execute("""SELECT v.id vid, v.seq, a.id aid, a.title, a.file_number, a.item_number FROM votes v
                            JOIN agenda_items a ON a.id=v.agenda_item_id WHERE v.meeting_id=?
                            AND v.extraction_method='civicclerk_structured' ORDER BY a.sort_order, v.seq""", (meeting_id,)):
        pos = {}
        for mv in con.execute("SELECT member_name_raw, position FROM member_votes WHERE vote_id=?", (v["vid"],)):
            if mv["position"] in ("yes", "no", "abstain"):
                pos[name_key(surname(mv["member_name_raw"]))] = mv["position"]
        if not pos:
            continue  # placeholder without member positions: nothing to compare
        items.setdefault(v["aid"], {"title": v["title"], "file": v["file_number"], "votes": []})["votes"].append((v["vid"], pos))
    return items


def _score(label, item):
    if item["file"] and item["file"] in (label or ""):
        return 1.0
    a, b = _toks(item["title"]), _toks(label)
    return len(a & b) / len(a) if a else 0.0


def cross_check(votes, structured):
    """votes: list of (Vote). Sets v.structured = (vote_id, 'agree'|'disagree', detail) where a counterpart exists."""
    groups = {}
    for v in votes:
        if not v.members or not v.item_label:
            continue
        scored = sorted(((_score(v.item_label, it), aid) for aid, it in structured.items()), reverse=True)
        if scored and scored[0][0] >= 0.85 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            groups.setdefault(scored[0][1], []).append(v)
    for aid, vs in groups.items():
        svs = structured[aid]["votes"]
        if len(vs) != len(svs):
            continue
        def mine_of(v):
            return {name_key(surname(m["full_name"] or m["name_raw"])): m["position"] for m in v.members
                    if m["position"] in ("yes", "no", "abstain")}
        vs = sorted(vs, key=lambda x: x.seq)
        left = list(svs)
        pairs = []
        for v in vs:  # first pair votes whose recorded positions are identical (motion order differs between sources)
            hit = next((s for s in left if s[1] == mine_of(v)), None)
            if hit:
                left.remove(hit)
                pairs.append((v, hit))
        for v in vs:
            if not any(v is p[0] for p in pairs):
                pairs.append((v, left.pop(0)))
        for v, (vid, spos) in pairs:
            mine = mine_of(v)
            conflict = [f"{k}: minutes={mine[k]} structured={spos[k]}" for k in sorted(set(mine) & set(spos)) if mine[k] != spos[k]]
            missing = [f"{k}: minutes={mine.get(k)} structured={spos.get(k)}" for k in sorted(set(mine) ^ set(spos))]
            v.structured = (vid, "disagree" if conflict else ("agree" if not missing else "partial"),
                            "; ".join(conflict + missing) or None)


# ------------------------------------------------------------ storage
def _vote_hash(v, doc):
    return hashlib.sha256(json.dumps(["resolver2", v.char_start, v.char_end, v.quote, v.item_label, v.motion_text, v.moved_by,
                                      v.seconded_by, v.disposition, v.result_raw, v.stated_yes, v.stated_no, v.status,
                                      v.reasons, v.method, v.model, getattr(v, "structured", None),
                                      [(m["full_name"], m["position"], m["basis"], m["detail"]) for m in v.members]],
                                     sort_keys=True, default=str).encode()).hexdigest()


def store(con, doc, votes, text, cache):
    seen, st = set(), {"new": 0, "changed": 0, "same": 0}
    ts = now_iso()
    base = doc["portal_url"] or doc["url"]
    for v in votes:
        page = page_of(text, v.char_start)
        sv = getattr(v, "structured", None)
        vals = {"jurisdiction": doc["jurisdiction"], "meeting_id": doc["meeting_id"], "seq": v.seq, "page": page,
                "char_end": v.char_end, "quote": v.quote, "quote_sha256": hashlib.sha256(v.quote.encode()).hexdigest(),
                "item_text": v.item_label, "item_char_start": v.item_span[0] if v.item_span else None,
                "item_char_end": v.item_span[1] if v.item_span else None, "motion_text": v.motion_text,
                "moved_by_raw": v.moved_by, "seconded_by_raw": v.seconded_by, "disposition_raw": v.disposition,
                "result_raw": v.result_raw, "stated_yes": v.stated_yes, "stated_no": v.stated_no, "status": v.status,
                "status_reasons": json.dumps(v.reasons), "model": v.model, "source_url": f"{base}#page={page}",
                "structured_vote_id": sv[0] if sv else None, "structured_check": sv[1] if sv else None,
                "structured_detail": sv[2] if sv else None, "extracted_at": ts, "content_hash": _vote_hash(v, doc)}
        if v.status == "needs_review" and not v.method.startswith("llm_"):
            # keep an earlier validated LLM reading of the very same quote rather than downgrading it
            keep = con.execute("""SELECT 1 FROM extracted_votes WHERE document_id=? AND char_start=? AND extraction_method LIKE 'llm_%'
                                  AND status='confirmed' AND quote_sha256=?""",
                               (doc["doc_id"], v.char_start, vals["quote_sha256"])).fetchone()
            if keep:
                seen.add((v.char_start, "keep_llm"))
                st["same"] += 1
                continue
        vid, s = upsert(con, "extracted_votes", {"document_id": doc["doc_id"], "char_start": v.char_start,
                                                 "extraction_method": v.method}, vals)
        st[s] += 1
        seen.add((v.char_start, v.method))
        if s == "same":
            continue
        con.execute("DELETE FROM extracted_member_votes WHERE extracted_vote_id=?", (vid,))
        for m in v.members:
            sp = m.get("span") or (v.char_start, v.char_end)
            nm = m["name_raw"]
            con.execute("""INSERT OR REPLACE INTO extracted_member_votes(extracted_vote_id, member_id, member_name_raw,
                member_full_name, district, position, basis, basis_detail, support_start, support_end, support_quote,
                source_url, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (vid, _resolve_member(con, doc["jurisdiction"], m["full_name"], cache), nm, m["full_name"],
                         m["district"], m["position"], m["basis"], m["detail"], sp[0], sp[1], text[sp[0]:sp[1]][:1500],
                         f"{base}#page={page_of(text, sp[0])}",
                         hashlib.sha256(f"{vid}|{nm}|{m['position']}|{m['basis']}".encode()).hexdigest()))
    # drop rows from earlier runs/parser versions that no longer exist (one row per quote: rule OR llm reading)
    keep_llm = {cs for cs, m in seen if m == "keep_llm"}
    stale = [r["id"] for r in con.execute("SELECT id, char_start, extraction_method FROM extracted_votes WHERE document_id=?",
                                          (doc["doc_id"],))
             if (r["char_start"], r["extraction_method"]) not in seen
             and not (r["char_start"] in keep_llm and r["extraction_method"].startswith("llm_"))]
    for rid in stale:
        con.execute("DELETE FROM extracted_member_votes WHERE extracted_vote_id=?", (rid,))
        con.execute("DELETE FROM llm_calls WHERE extracted_vote_id=?", (rid,))
        con.execute("DELETE FROM extracted_votes WHERE id=?", (rid,))
    st["removed"] = len(stale)
    return st


# ------------------------------------------------------------ driver
def run(con, jurisdictions=("escambia", "pensacola"), since=None, provider=None, run_=None, log=print):
    cnt = lambda k, n=1: run_.count(k, n) if run_ else None
    cache = {}
    for jur in jurisdictions:
        allrows, rows = _doc_rows(con, [jur], since)
        roster_fn = None
        if jur == "escambia":
            hdrs = {r["doc_id"]: (date.fromisoformat(r["meeting_date"]), bcc.parse_header(r["text"])) for r in allrows}
            roster_fn = bcc.build_rosters(hdrs)
        for r in rows:
            text = r["text"]
            try:
                d = date.fromisoformat(r["meeting_date"])
                hdr = bcc.parse_header(text) if jur == "escambia" else pensacola.parse_header(text)
                if jur == "escambia":
                    rmap = roster_fn(d)
                    votes = bcc.build_votes(text, hdr, rmap, d)
                    for v in votes:
                        bcc.validate(v, text)
                    roster_names, present = list(rmap.values()), [n for n, _ in (hdr["present"] if hdr else [])]
                else:
                    votes = pensacola.build_votes(text, hdr, d)
                    for v in votes:
                        pensacola.validate(v, text)
                    roster_names = [n for n, _ in (hdr["present"] + hdr["absent"])] if hdr else []
                    present = [n for n, _ in (hdr["present"] if hdr else [])]
                cnt(f"{jur}_docs")
                cnt(f"{jur}_blocks", len(votes))
                parsed_ok = sum(1 for v in votes if v.status != "needs_review")
                cnt(f"{jur}_blocks_parsed", parsed_ok)
                # optional LLM fallback for unresolved passages only
                if provider and hdr:
                    for v in votes:
                        if v.status != "needs_review" or v.members:
                            continue
                        start = v.item_span[0] if v.item_span else max(0, v.char_start - 1500)
                        tail = text[v.char_end:v.char_end + 600]
                        nxt = re.search(r"Motion:|by the following vote:", tail)
                        passage = (text[start:v.char_end] + (tail[:nxt.start()] if nxt else tail))[-3500:]
                        stated = (v.stated_yes, v.stated_no) if v.stated_yes is not None else None
                        mem, reasons, audit = llm.resolve(provider, v, passage, roster_names, present, stated)
                        v._audit = audit
                        if mem is not None:
                            v.members, v.status, v.reasons = mem, "confirmed", []
                            v.method, v.model = f"llm_{provider.name}", provider.model
                            v.result_raw = audit.get("result_raw") or v.result_raw
                            cnt("llm_accepted")
                        else:
                            v.reasons = v.reasons + reasons
                            cnt("llm_rejected")
                if jur == "escambia" or True:
                    cross_check([v for v in votes if v.status != "needs_review"], _structured(con, r["meeting_id"]))
                s = store(con, r, votes, text, cache)
                for v in votes:
                    a = getattr(v, "_audit", None)
                    if a:
                        evid = con.execute("SELECT id FROM extracted_votes WHERE document_id=? AND char_start=? AND extraction_method=?",
                                           (r["doc_id"], v.char_start, v.method)).fetchone()
                        con.execute("""INSERT INTO llm_calls(extracted_vote_id,provider,model,prompt_sha256,response_text,accepted,reject_reasons,called_at)
                                       VALUES (?,?,?,?,?,?,?,?)""", (evid["id"] if evid else None, a["provider"], a["model"],
                                    a["prompt_sha256"], a["response_text"], int(v.method.startswith("llm_")),
                                    json.dumps(v.reasons), now_iso()))
                for k, n in s.items():
                    cnt(f"votes_{k}", n)
                con.commit()
            except Exception as e:  # one bad document must not stop the batch
                con.rollback()
                if run_:
                    run_.error(f"extract doc {r['doc_id']}", e)
                log(f"error doc {r['doc_id']}: {e}")


def summary(con):
    q = lambda s, a=(): con.execute(s, a).fetchall()
    out = {}
    for jur in ("escambia", "pensacola"):
        out[jur] = {
            "status": {r[0]: r[1] for r in q("SELECT status, count(*) FROM extracted_votes WHERE jurisdiction=? GROUP BY 1", (jur,))},
            "cross": {str(r[0]): r[1] for r in q("SELECT structured_check, count(*) FROM extracted_votes WHERE jurisdiction=? GROUP BY 1", (jur,))},
            "cross_confirmed": {str(r[0]): r[1] for r in q("SELECT structured_check, count(*) FROM extracted_votes WHERE jurisdiction=? AND status='confirmed' GROUP BY 1", (jur,))},
            "member_rows": q("SELECT count(*) FROM extracted_member_votes mv JOIN extracted_votes e ON e.id=mv.extracted_vote_id WHERE e.jurisdiction=?", (jur,))[0][0],
            "reasons": {r[0]: r[1] for r in q("""SELECT substr(j.value,1,60) r, count(*) FROM extracted_votes e, json_each(e.status_reasons) j
                                             WHERE e.jurisdiction=? GROUP BY 1 ORDER BY 2 DESC LIMIT 12""", (jur,))},
        }
    return out
