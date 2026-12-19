"""Phase 3 driver: normalise OpenGov lines, parse budget books, cross-check, year-over-year arithmetic. Idempotent."""
import csv, hashlib, json, re
from pathlib import Path

from ..db import upsert
from ..util import now_iso
from . import bookparse, normalize

SEED = Path(__file__).resolve().parent.parent / "seed" / "budget_name_map.csv"
CORE_STATUS = ("proposed", "adopted")


def nkey(s: str) -> str:
    s = (s or "").lower().replace("&", " and ").replace("’", "'")
    s = re.sub(r"\bfund\s*\d+\b", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"\b(the|of)\b", " ", s)
    return " ".join(s.split())


def h(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()


# ------------------------------------------------------------------ name map
def load_name_map(con):
    if not SEED.exists():
        return
    with open(SEED, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            con.execute("""INSERT INTO budget_name_map(jurisdiction,scope,name_from,name_to,from_fiscal_year,to_fiscal_year,evidence,owner_confirmed)
                           VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(jurisdiction,scope,name_from,name_to) DO UPDATE SET
                           from_fiscal_year=excluded.from_fiscal_year,to_fiscal_year=excluded.to_fiscal_year,evidence=excluded.evidence""",
                        (r["jurisdiction"], r["scope"], r["name_from"], r["name_to"], int(r["from_fiscal_year"]) if r["from_fiscal_year"] else None,
                         int(r["to_fiscal_year"]) if r["to_fiscal_year"] else None, r["evidence"], int(r["owner_confirmed"] or 0)))
    con.commit()


def equivalents(con, jur, scope, fy_lo=None, fy_hi=None):
    """{normalised name -> set of normalised equivalent names} from the explicit mapping table (symmetric)."""
    out = {}
    for r in con.execute("SELECT * FROM budget_name_map WHERE jurisdiction=? AND scope=?", (jur, scope)):
        if r["from_fiscal_year"] and fy_lo and fy_lo < r["from_fiscal_year"]:
            continue
        if r["to_fiscal_year"] and fy_hi and fy_hi > r["to_fiscal_year"]:
            continue
        a, b = nkey(r["name_from"]), nkey(r["name_to"])
        out.setdefault(a, set()).add(b)
        out.setdefault(b, set()).add(a)
    return out


# ------------------------------------------------------------------ budget books -> figures
def parse_books(con, run_=None):
    ts = now_iso()
    cnt = (lambda k, n=1: run_.count(k, n)) if run_ else (lambda *_: None)
    docs = con.execute("""SELECT id, jurisdiction, fiscal_year, doc_status, sha256, url, extracted_text FROM documents
                          WHERE doc_type='budget_book' AND doc_status IN ('proposed','adopted') AND extracted_text IS NOT NULL
                          ORDER BY id""").fetchall()
    seen_sha, stats = set(), {}
    keep_docs = set()
    for d in docs:
        key = d["sha256"] or f"id{d['id']}"
        if key in seen_sha:
            cnt("books_duplicate_file_skipped")
            continue
        seen_sha.add(key)
        keep_docs.add(d["id"])
        figs, st = bookparse.parse_document({"id": d["id"]}, d["extracted_text"], d["doc_status"])
        stats[d["id"]] = st
        cnt("books_parsed")
        seen = set()
        for f in figs:
            f = dict(f)
            reasons, notes = f.pop("reasons"), f.pop("notes", [])
            vals = {**{k: f[k] for k in ("jurisdiction",) if k in f}, "jurisdiction": d["jurisdiction"], "page": f["page"],
                    "table_kind": f["table_kind"], "section": f["section"], "row_name": f["row_name"], "entity": f["entity"],
                    "fund_no": f["fund_no"], "amount_cents": f["amount_cents"], "fte": f["fte"], "printed_pct": f["printed_pct"],
                    "is_total_row": f["is_total_row"], "char_end": f["char_end"], "snippet": f["snippet"], "status": f["status"],
                    "status_reasons": json.dumps(reasons), "notes": json.dumps(notes),
                    "source_url": f"{d['url']}#page={f['page']}", "extracted_at": ts}
            vals["content_hash"] = h(vals["table_kind"], vals["section"], vals["row_name"], vals["amount_cents"], vals["fte"],
                                     vals["printed_pct"], vals["status"], vals["status_reasons"], vals["notes"], vals["snippet"],
                                     vals["page"], vals["is_total_row"])
            key = {"document_id": d["id"], "char_start": f["char_start"], "fiscal_year": f["fiscal_year"], "stage": f["stage"],
                   "measure": f["measure"], "column_header": f["column_header"]}
            _, s = upsert(con, "budget_book_figures", key, vals)
            cnt(f"figures_{s}")
            seen.add((f["char_start"], f["fiscal_year"], f["stage"], f["measure"], f["column_header"]))
        stale = [r["id"] for r in con.execute("SELECT id,char_start,fiscal_year,stage,measure,column_header FROM budget_book_figures WHERE document_id=?", (d["id"],))
                 if (r["char_start"], r["fiscal_year"], r["stage"], r["measure"], r["column_header"]) not in seen]
        for i in stale:
            con.execute("DELETE FROM budget_book_figures WHERE id=?", (i,))
        cnt("figures_removed", len(stale))
    # figures of documents that are no longer parsed (e.g. duplicates) are removed
    for r in con.execute("SELECT DISTINCT document_id FROM budget_book_figures WHERE jurisdiction='escambia'").fetchall():
        if r[0] not in keep_docs:
            con.execute("DELETE FROM budget_book_figures WHERE document_id=?", (r[0],))
    con.commit()
    return stats


# ------------------------------------------------------------------ cross-check OpenGov vs books
def _result(diff, book_cents):
    """equal | equal_to_whole_dollar (book prints whole dollars, OpenGov carries cents; |diff| < $0.50) | differs"""
    if diff == 0:
        return "equal"
    if book_cents % 100 == 0 and abs(diff) < 50:
        return "equal_to_whole_dollar"
    return "differs"


def crosscheck(con, run_=None):
    ts = now_iso()
    cnt = (lambda k, n=1: run_.count(k, n)) if run_ else (lambda *_: None)
    seen = set()

    def store(jur, fy, stage, kind, subject, basis, fig, ids, desc, og_amount, og_url):
        diff = og_amount - fig["amount_cents"]
        vals = {"jurisdiction": jur, "fiscal_year": fy, "stage": stage, "subject": subject, "match_basis": basis,
                "book_amount_cents": fig["amount_cents"], "opengov_entry_ids": json.dumps(ids), "opengov_amount_cents": og_amount,
                "difference_cents": diff, "result": _result(diff, fig["amount_cents"]), "book_url": fig["source_url"],
                "opengov_url": og_url, "computed_at": ts}
        vals["content_hash"] = h(vals["jurisdiction"], fy, stage, subject, basis, vals["book_amount_cents"], vals["opengov_entry_ids"],
                                 og_amount, vals["book_url"], og_url)
        key = {"book_figure_id": fig["id"], "subject_kind": kind, "opengov_description": desc}
        _, s = upsert(con, "budget_crosscheck", key, vals)
        seen.add((fig["id"], kind, desc))
        cnt(f"crosscheck_{s}")

    figs = con.execute("SELECT * FROM budget_book_figures WHERE status='confirmed' AND jurisdiction='escambia'").fetchall()
    # OpenGov expense totals per (jur, fy, stage, tree) from level-0 entries
    tot = {}
    for r in con.execute("""SELECT id, jurisdiction, fiscal_year, stage, tree, amount_cents, source_url FROM budget_entries
                            WHERE node_level=0 AND account_type='expense' AND tree IN ('departments','funds')"""):
        t = tot.setdefault((r["jurisdiction"], r["fiscal_year"], r["stage"], r["tree"]), {"ids": [], "sum": 0, "url": r["source_url"]})
        t["ids"].append(r["id"])
        t["sum"] += r["amount_cents"]
    # --- countywide totals (printed total rows). Only stages the book states (adopted/actual/proposed) vs the same stage in OpenGov.
    for f in figs:
        if f["jurisdiction"] != "escambia" or not f["is_total_row"] or f["stage"] not in ("adopted", "actual", "proposed"):
            continue
        name = f["row_name"].upper()
        is_total = (f["table_kind"] == "budget_summary" and name.startswith("TOTALS") and f["section"] == "BUDGET SUMMARY") or \
                   (f["table_kind"] == "cost_summary" and name.startswith("TOTAL COUNTY BUDGET")) or \
                   (f["table_kind"] == "sources_uses" and name.startswith("TOTAL USES")) or \
                   (f["table_kind"] == "appropriations_by_fund" and name.startswith("TOTAL ALL FUNDS") and f["measure"] in ("total", "appropriations"))
        if not is_total:
            continue
        for tree in ("departments", "funds"):
            t = tot.get((f["jurisdiction"], f["fiscal_year"], f["stage"], tree))
            if t:
                store(f["jurisdiction"], f["fiscal_year"], f["stage"], "countywide_total", f"{f['table_kind']}: {f['row_name']}", "table_total", f,
                      t["ids"], f"sum of {len(t['ids'])} level-0 {tree} entries (expense)", t["sum"], t["url"])
    # --- departments: cost-summary rows + narrative current-year figures vs OpenGov departments (level 0 and 1)
    eq = equivalents(con, "escambia", "book_vs_opengov")
    ent = {}
    for r in con.execute("SELECT * FROM budget_entries WHERE jurisdiction='escambia' AND tree='departments' AND account_type='expense' AND node_level<=1"):
        ent.setdefault((r["fiscal_year"], r["stage"], nkey(r["name"])), []).append(r)
    for f in figs:
        if f["jurisdiction"] != "escambia" or f["is_total_row"] or f["table_kind"] not in ("cost_summary", "narrative_total"):
            continue
        if f["stage"] not in ("adopted", "actual"):
            continue
        k0 = nkey(f["entity"])
        cands, basis = ent.get((f["fiscal_year"], f["stage"], k0), []), "normalized_name_equal"
        if not cands:
            for alt in eq.get(k0, ()):
                cands = ent.get((f["fiscal_year"], f["stage"], alt), [])
                if cands:
                    basis = "mapping_table"
                    break
        if f["table_kind"] == "cost_summary" and cands:
            cands = [c for c in cands if c["node_level"] == 0] or cands
        if len(cands) == 1:
            c = cands[0]
            store("escambia", f["fiscal_year"], f["stage"], "department", f"{f['table_kind']}: {f['row_name']}", basis, f, [c["id"]],
                  c["path"], c["amount_cents"], c["source_url"])
        elif len(cands) > 1:
            cnt("crosscheck_ambiguous_name_skipped")
    # --- funds: appropriations-by-fund rows vs OpenGov funds (level 1 under Escambia = individual funds)
    fe = {}
    for r in con.execute("SELECT * FROM budget_entries WHERE jurisdiction='escambia' AND tree='funds' AND account_type='expense' AND fund IS NOT NULL"):
        fe.setdefault((r["fiscal_year"], r["stage"], nkey(r["fund"])), []).append(r)
    for f in figs:
        if f["jurisdiction"] != "escambia" or f["table_kind"] != "appropriations_by_fund" or f["is_total_row"]:
            continue
        if f["stage"] not in ("adopted", "actual") or f["measure"] not in ("total", "appropriations"):
            continue
        cands = fe.get((f["fiscal_year"], f["stage"], nkey(f["entity"])), [])
        if len(cands) == 1:
            c = cands[0]
            store("escambia", f["fiscal_year"], f["stage"], "fund", f"fund {f['fund_no']}: {f['row_name']}", "normalized_name_equal", f, [c["id"]],
                  c["path"], c["amount_cents"], c["source_url"])
    for r in con.execute("SELECT id, book_figure_id, subject_kind, opengov_description FROM budget_crosscheck WHERE jurisdiction='escambia'").fetchall():
        if (r["book_figure_id"], r["subject_kind"], r["opengov_description"]) not in seen:
            con.execute("DELETE FROM budget_crosscheck WHERE id=?", (r["id"],))
            cnt("crosscheck_removed")
    con.commit()


# ------------------------------------------------------------------ year-over-year (plain arithmetic)
def _yoy_row(cur_amt, pri_amt):
    ch = cur_amt - pri_amt
    return ch, (round(ch / pri_amt * 100, 6) if pri_amt else None)


def yoy(con, run_=None):
    ts = now_iso()
    cnt = (lambda k, n=1: run_.count(k, n)) if run_ else (lambda *_: None)
    seen = set()

    def store(basis, jur, fy, stage, account_type, tree, level, kind, name, path, mbasis, cur, pri, cref, pref, curl, pril):
        ch, pct = _yoy_row(cur, pri)
        vals = {"prior_fiscal_year": fy - 1, "level": level, "name": name, "match_basis": mbasis, "current_amount_cents": cur,
                "prior_amount_cents": pri, "change_cents": ch, "change_pct": pct, "current_ref": cref, "prior_ref": pref,
                "current_url": curl, "prior_url": pril, "computed_at": ts}
        vals["content_hash"] = h(basis, jur, fy, stage, kind, name, path, mbasis, cur, pri, cref, pref, curl, pril)
        key = {"basis": basis, "jurisdiction": jur, "fiscal_year": fy, "stage": stage, "kind": kind, "account_type": account_type,
               "tree": tree, "path": path}
        # NULL keys can't be matched with '=' in the natural-key upsert: use '' sentinels
        key = {k: ("" if v is None else v) for k, v in key.items()}
        _, s = upsert(con, "budget_yoy", key, vals)
        seen.add(tuple(key.values()))
        cnt(f"yoy_{s}")

    # --- OpenGov entries: same stage, previous fiscal year, same path (or normalised-equal path, or mapping table)
    ents = {}
    for r in con.execute("SELECT * FROM budget_entries WHERE stage IN ('adopted','actual','proposed')"):
        ents[(r["jurisdiction"], r["stage"], r["account_type"], r["tree"], r["fiscal_year"], r["path"])] = r
    norm_index = {}
    for k, r in ents.items():
        norm_index.setdefault(k[:5] + (" > ".join(nkey(p) for p in r["path"].split(" > ")),), []).append(r)
    maps = {}
    for jur in {k[0] for k in ents}:
        maps[(jur, "departments")] = equivalents(con, jur, "opengov_dept")
        maps[(jur, "funds")] = equivalents(con, jur, "opengov_fund")
    for k, r in ents.items():
        jur, stage, at, tree, fy, path = k
        pri, basis = ents.get((jur, stage, at, tree, fy - 1, path)), "same_path"
        if pri is None:
            cand = norm_index.get((jur, stage, at, tree, fy - 1, " > ".join(nkey(p) for p in path.split(" > "))), [])
            if len(cand) == 1:
                pri, basis = cand[0], "normalized_name_equal"
        if pri is None and r["node_level"] == 0:
            for alt in maps.get((jur, tree), {}).get(nkey(r["name"]), ()):
                cand = norm_index.get((jur, stage, at, tree, fy - 1, alt), [])
                if len(cand) == 1:
                    pri, basis = cand[0], "mapping_table"
                    break
        if pri is None:
            cnt("yoy_unmatched_opengov")
            continue
        store("opengov", jur, fy, stage, at, tree, r["node_level"], "opengov_entry", r["name"], path, basis,
              r["amount_cents"], pri["amount_cents"], f"budget_entries:{r['id']}", f"budget_entries:{pri['id']}", r["source_url"], pri["source_url"])
    # --- budget books: two columns of the same row in the same book (same stage), consecutive fiscal years
    figs = con.execute("SELECT * FROM budget_book_figures WHERE status='confirmed' AND jurisdiction='escambia' AND table_kind IN ('budget_summary','sources_uses','appropriations_by_fund')").fetchall()
    rows = {}
    for f in figs:
        rows.setdefault((f["document_id"], f["table_kind"], f["section"], f["row_name"], f["fund_no"], f["measure"], f["stage"], f["page"], f["char_start"]), {})[f["fiscal_year"]] = f
    for k, by_fy in rows.items():
        for fy, cur in by_fy.items():
            pri = by_fy.get(fy - 1)
            if pri and fy >= 2024:
                store("budget_book", cur["jurisdiction"], fy, cur["stage"], None, None, None, f"book_{cur['table_kind']}", cur["row_name"],
                      f"doc{cur['document_id']}|{cur['section']}|{cur['row_name']}|{cur['fund_no']}|{cur['measure']}", "same_row_same_book",
                      cur["amount_cents"], pri["amount_cents"], f"budget_book_figures:{cur['id']}", f"budget_book_figures:{pri['id']}",
                      cur["source_url"], pri["source_url"])
    # (the book's own columns can differ in stage, e.g. 'Actual' FY24 next to 'Adopted' FY25; those are not paired)
    # same-stage pairs in different columns (prior=Adopted, current=Adopted) are handled above; narrative: prior vs current as stated
    for f in con.execute("SELECT * FROM budget_book_figures WHERE status='confirmed' AND jurisdiction='escambia' AND table_kind='narrative_total' AND stage='prior_year_as_stated'"):
        cur = con.execute("""SELECT * FROM budget_book_figures WHERE document_id=? AND char_start=? AND status='confirmed'
                             AND stage IN ('adopted','proposed')""", (f["document_id"], f["char_start"])).fetchone()
        if cur and cur["fiscal_year"] >= 2024:
            store("budget_book", cur["jurisdiction"], cur["fiscal_year"], cur["stage"], None, None, None, "book_narrative_total", cur["row_name"],
                  f"doc{cur['document_id']}|{cur['char_start']}", "same_sentence", cur["amount_cents"], f["amount_cents"],
                  f"budget_book_figures:{cur['id']}", f"budget_book_figures:{f['id']}", cur["source_url"], f["source_url"])
    # cost summary across consecutive adopted books (explicit name map for renames; otherwise unmatched)
    cs = {}
    # two adopted FY2027 files exist on the county site; the one with the highest document id is used for book-to-book pairs
    for f in con.execute("SELECT * FROM budget_book_figures WHERE status='confirmed' AND jurisdiction='escambia' AND table_kind='cost_summary' AND is_total_row=0 ORDER BY document_id"):
        lst = cs.setdefault((f["fiscal_year"], nkey(f["entity"])), [])
        lst[:] = [x for x in lst if x["document_id"] == f["document_id"]] + [f]
        lst[:] = [x for x in lst if x["document_id"] == f["document_id"]]
    for (fy, nk), lst in list(cs.items()):
        if len(lst) != 1:
            continue
        cur = lst[0]
        if fy < 2024:
            continue
        pri = cs.get((fy - 1, nk))
        basis = "normalized_name_equal"
        if not pri:
            for alt in equivalents(con, cur["jurisdiction"], "book_dept", fy - 1, fy).get(nk, ()):
                pri = cs.get((fy - 1, alt))
                if pri:
                    basis = "mapping_table"
                    break
        if pri and len(pri) == 1:
            store("budget_book", cur["jurisdiction"], fy, "adopted", None, None, None, "book_cost_summary", cur["row_name"],
                  f"cost_summary|{cur['section']}|{nk}", basis, cur["amount_cents"], pri[0]["amount_cents"],
                  f"budget_book_figures:{cur['id']}", f"budget_book_figures:{pri[0]['id']}", cur["source_url"], pri[0]["source_url"])
        else:
            cnt("yoy_unmatched_cost_summary")
    for r in con.execute("SELECT id,basis,jurisdiction,fiscal_year,stage,kind,account_type,tree,path FROM budget_yoy WHERE basis='opengov' OR jurisdiction='escambia'").fetchall():
        if (r["basis"], r["jurisdiction"], r["fiscal_year"], r["stage"], r["kind"], r["account_type"] or "", r["tree"] or "", r["path"]) not in seen:
            con.execute("DELETE FROM budget_yoy WHERE id=?", (r["id"],))
            cnt("yoy_removed")
    con.commit()


def run(con, run_=None, log=print, data_dir=None):
    from . import pensacola_pipeline
    load_name_map(con)
    normalize.run(con, run_)
    parse_books(con, run_)
    crosscheck(con, run_)
    yoy(con, run_)
    pensacola_pipeline.run(con, run_, data_dir)


def summary(con):
    q = lambda sql, a=(): [tuple(r) for r in con.execute(sql, a).fetchall()]
    return {
        "entries_by_fy_stage": q("""SELECT jurisdiction, fiscal_year, stage, COUNT(*) FILTER (WHERE tree='departments' AND node_level=0 AND account_type='expense') depts_expense,
                                   COUNT(*) FILTER (WHERE tree='funds' AND node_level=0 AND account_type='expense') fund_types, COUNT(*) total
                                   FROM budget_entries GROUP BY 1,2,3 ORDER BY 1,2,3"""),
        "book_figures": q("SELECT table_kind, status, COUNT(*) FROM budget_book_figures GROUP BY 1,2 ORDER BY 1,2"),
        "crosscheck": q("SELECT subject_kind, result, COUNT(*) FROM budget_crosscheck GROUP BY 1,2 ORDER BY 1,2"),
        "yoy": q("SELECT basis, kind, COUNT(*) FROM budget_yoy GROUP BY 1,2 ORDER BY 1,2"),
    }
