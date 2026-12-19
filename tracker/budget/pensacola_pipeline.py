"""City of Pensacola budget books -> budget_book_figures, cross-check against Pensacola OpenGov, year-over-year arithmetic. Idempotent."""
import json
import re
from collections import defaultdict

from .. import config
from ..db import upsert
from ..util import now_iso
from . import ocr, pensacola
from .pipeline import _result, _yoy_row, h, nkey


def sq(s):
    """equality key for printed labels: case, spaces and punctuation ignored (OCR drops spaces)"""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def books(con):
    rows = con.execute("""SELECT id, jurisdiction, fiscal_year, doc_status, sha256, url, local_path, extracted_text FROM documents
                          WHERE jurisdiction='pensacola' AND doc_type='budget_book' AND doc_status='approved'
                          AND extracted_text IS NOT NULL ORDER BY fiscal_year, id""").fetchall()
    seen, out = set(), []
    for d in rows:
        if d["sha256"] in seen:
            continue
        seen.add(d["sha256"])
        out.append(d)
    return out


def parse_books(con, run_, data_dir):
    ts = now_iso()
    cnt = (lambda k, n=1: run_.count(k, n)) if run_ else (lambda *_: None)
    keep, stats = set(), {}
    for d in books(con):
        keep.add(d["id"])
        ocr.ensure_ocr(con, d, data_dir, run_)
        pages, ocr_pages = ocr.virtual_pages(con, d)
        figs, st = pensacola.parse_document({"id": d["id"], "fiscal_year": d["fiscal_year"]}, pages, ocr_pages)
        stats[d["id"]] = st
        cnt("pensacola_books_parsed")
        seen = set()
        for f in figs:
            f = dict(f)
            reasons, notes = f.pop("reasons"), f.pop("notes", [])
            vals = {"jurisdiction": "pensacola", "page": f["page"], "table_kind": f["table_kind"], "section": f["section"], "row_name": f["row_name"],
                    "entity": f["entity"], "fund_no": None, "amount_cents": f["amount_cents"], "fte": None, "printed_pct": None,
                    "is_total_row": f["is_total_row"], "char_end": f["char_end"], "snippet": f["snippet"], "status": f["status"],
                    "status_reasons": json.dumps(reasons), "notes": json.dumps(sorted(set(notes))), "text_source": f["text_source"],
                    "source_url": f"{d['url']}#page={f['page']}", "extracted_at": ts}
            vals["content_hash"] = h(vals["table_kind"], vals["section"], vals["row_name"], vals["amount_cents"], vals["status"], vals["status_reasons"],
                                     vals["notes"], vals["snippet"], vals["page"], vals["is_total_row"], vals["text_source"])
            key = {"document_id": d["id"], "char_start": f["char_start"], "fiscal_year": f["fiscal_year"], "stage": f["stage"],
                   "measure": f["measure"], "column_header": f["column_header"]}
            _, s = upsert(con, "budget_book_figures", key, vals)
            cnt(f"pensacola_figures_{s}")
            seen.add((f["char_start"], f["fiscal_year"], f["stage"], f["measure"], f["column_header"]))
        stale = [r["id"] for r in con.execute("SELECT id,char_start,fiscal_year,stage,measure,column_header FROM budget_book_figures WHERE document_id=?", (d["id"],))
                 if (r["char_start"], r["fiscal_year"], r["stage"], r["measure"], r["column_header"]) not in seen]
        for i in stale:
            con.execute("DELETE FROM budget_book_figures WHERE id=?", (i,))
        cnt("pensacola_figures_removed", len(stale))
    for r in con.execute("SELECT DISTINCT document_id FROM budget_book_figures WHERE jurisdiction='pensacola'").fetchall():
        if r[0] not in keep:
            con.execute("DELETE FROM budget_book_figures WHERE document_id=?", (r[0],))
    con.commit()
    return stats


# ------------------------------------------------------------------ cross-check against Pensacola OpenGov
BOOK_TO_OG_STAGE = {"proposed": "adopted", "approved": "adopted", "beginning_budget": "adopted", "actual": "actual"}
CITYWIDE = {"TOTAL FINANCIAL USES": "expense", "Total Expenditures/Expenses": "expense", "TOTAL FINANCIAL SOURCES": "revenue", "Total Revenues": "revenue"}


def crosscheck(con, run_=None):
    ts = now_iso()
    cnt = (lambda k, n=1: run_.count(k, n)) if run_ else (lambda *_: None)
    seen = set()
    tot, funds = {}, {}
    for r in con.execute("SELECT * FROM budget_entries WHERE jurisdiction='pensacola' AND stage IN ('adopted','actual')"):
        if r["node_level"] == 0 and r["tree"] in ("departments", "funds"):
            t = tot.setdefault((r["fiscal_year"], r["stage"], r["account_type"], r["tree"]), {"ids": [], "sum": 0, "url": r["source_url"]})
            t["ids"].append(r["id"]); t["sum"] += r["amount_cents"]
        if r["tree"] == "funds" and r["fund"] and r["name"] == r["fund"]:
            funds.setdefault((r["fiscal_year"], r["stage"], r["account_type"], nkey(r["fund"])), []).append(r)

    def store(fig, kind, subject, basis, ids, desc, og_amount, og_url):
        diff = og_amount - fig["amount_cents"]
        og_stage = BOOK_TO_OG_STAGE[fig["stage"]]
        vals = {"jurisdiction": "pensacola", "fiscal_year": fig["fiscal_year"], "stage": og_stage, "subject": subject, "match_basis": basis,
                "book_amount_cents": fig["amount_cents"], "opengov_entry_ids": json.dumps(ids), "opengov_amount_cents": og_amount,
                "difference_cents": diff, "result": _result(diff, fig["amount_cents"]), "book_url": fig["source_url"], "opengov_url": og_url, "computed_at": ts}
        vals["content_hash"] = h("pz", fig["fiscal_year"], og_stage, subject, basis, fig["amount_cents"], vals["opengov_entry_ids"], og_amount, fig["source_url"], og_url)
        _, s = upsert(con, "budget_crosscheck", {"book_figure_id": fig["id"], "subject_kind": kind, "opengov_description": desc}, vals)
        seen.add((fig["id"], kind, desc))
        cnt(f"pensacola_crosscheck_{s}")

    figs = con.execute("""SELECT * FROM budget_book_figures WHERE jurisdiction='pensacola' AND status='confirmed'
                          AND stage IN ('approved','beginning_budget','actual')""").fetchall()
    for f in figs:
        og_stage = BOOK_TO_OG_STAGE[f["stage"]]
        if f["table_kind"] == "summary_by_function" and f["row_name"] in CITYWIDE:
            at = CITYWIDE[f["row_name"]]
            for tree in ("departments", "funds"):
                t = tot.get((f["fiscal_year"], og_stage, at, tree))
                if t:
                    store(f, "citywide_total", f"{f['table_kind']}: {f['row_name']}", "table_total", t["ids"],
                          f"sum of {len(t['ids'])} level-0 {tree} entries ({at})", t["sum"], t["url"])
        elif f["table_kind"] == "fund_expenditure" and f["is_total_row"] and f["row_name"].upper().startswith(("TOTAL EXPENDITURES", "TOTAL EXPENSES")):
            c = funds.get((f["fiscal_year"], og_stage, "expense", nkey(f["entity"])))
            if c and len(c) == 1:
                store(f, "fund", f"fund: {f['entity']}", "normalized_name_equal", [c[0]["id"]], c[0]["path"], c[0]["amount_cents"], c[0]["source_url"])
            elif c:
                cnt("pensacola_crosscheck_ambiguous_name_skipped")
    for r in con.execute("SELECT id, book_figure_id, subject_kind, opengov_description FROM budget_crosscheck WHERE jurisdiction='pensacola'").fetchall():
        if (r["book_figure_id"], r["subject_kind"], r["opengov_description"]) not in seen:
            con.execute("DELETE FROM budget_crosscheck WHERE id=?", (r["id"],))
            cnt("pensacola_crosscheck_removed")
    con.commit()


# ------------------------------------------------------------------ year-over-year (budget book vs budget book)
def yoy(con, run_=None):
    """Same row, same column stage, consecutive fiscal years: 'approved' from the book of year N vs the book of year N-1;
    'actual' from the two consecutive actual columns printed side by side in one book. Rows that occur a different number of times
    in the two sources are not paired."""
    ts = now_iso()
    cnt = (lambda k, n=1: run_.count(k, n)) if run_ else (lambda *_: None)
    seen = set()
    figs = con.execute("""SELECT f.*, d.fiscal_year book_fy FROM budget_book_figures f JOIN documents d ON d.id=f.document_id
                          WHERE f.jurisdiction='pensacola' AND f.status='confirmed' AND f.stage IN ('approved','proposed','actual')
                          ORDER BY f.document_id, f.char_start""").fetchall()
    occ = defaultdict(int)
    keyed = defaultdict(list)       # (doc, kind, section, entity, row, measure, fy, stage) -> [fig,...] in print order
    for f in figs:
        keyed[(f["document_id"], f["table_kind"], sq(f["section"]), sq(f["entity"]), sq(f["row_name"]), f["measure"], f["fiscal_year"], f["stage"])].append(f)

    def pair(cur_list, pri_list, fy, stage, kind, basis_note):
        if len(cur_list) != len(pri_list):
            cnt("pensacola_yoy_unmatched_occurrence_count")
            return
        for n, (c, p) in enumerate(zip(cur_list, pri_list)):
            ch, pct = _yoy_row(c["amount_cents"], p["amount_cents"])
            path = " | ".join([c["section"] or "", c["entity"], c["row_name"], c["measure"], f"#{n}"])
            vals = {"prior_fiscal_year": fy - 1, "level": None, "name": c["row_name"] if c["entity"] == c["row_name"] else f"{c['entity']} / {c['row_name']}",
                    "match_basis": basis_note, "current_amount_cents": c["amount_cents"], "prior_amount_cents": p["amount_cents"], "change_cents": ch,
                    "change_pct": pct, "current_ref": f"budget_book_figures:{c['id']}", "prior_ref": f"budget_book_figures:{p['id']}",
                    "current_url": c["source_url"], "prior_url": p["source_url"], "computed_at": ts}
            vals["content_hash"] = h("pzyoy", fy, stage, kind, path, c["amount_cents"], p["amount_cents"], c["source_url"], p["source_url"])
            key = {"basis": "budget_book", "jurisdiction": "pensacola", "fiscal_year": fy, "stage": stage, "kind": kind, "account_type": "", "tree": "", "path": path}
            _, s = upsert(con, "budget_yoy", key, vals)
            seen.add(tuple(key.values()))
            cnt(f"pensacola_yoy_{s}")

    byfy = {d["fiscal_year"]: d["id"] for d in books(con)}
    for k, cur in keyed.items():
        doc, kind, section, entity, row, measure, fy, stage = k
        if fy < 2024:
            continue
        if stage in ("approved", "proposed") and byfy.get(fy) == doc and fy == next((d["fiscal_year"] for d in books(con) if d["id"] == doc), None):
            # the book's own-year column of an approved budget book (the FY2027 book still prints the word PROPOSED in its column headers)
            stage = "approved"
            prior_doc = byfy.get(fy - 1)
            if prior_doc:
                pst = next((x for x in ("approved", "proposed") if (prior_doc, kind, section, entity, row, measure, fy - 1, x) in keyed), None)
                pri = keyed.get((prior_doc, kind, section, entity, row, measure, fy - 1, pst)) if pst else None
                if pri:
                    note = "same_row_in_prior_year_book"
                    if k[7] != "approved" or pst != "approved":
                        note += f"_printed_stage_{k[7]}_vs_{pst}"
                    pair(cur, pri, fy, stage, "book_pensacola_" + kind, note)
                else:
                    cnt("pensacola_yoy_unmatched")
        elif stage == "actual":
            pri = keyed.get((doc, kind, section, entity, row, measure, fy - 1, stage))
            if pri:
                pair(cur, pri, fy, stage, "book_pensacola_" + kind, "same_row_adjacent_column_same_book")
    for r in con.execute("SELECT id,basis,jurisdiction,fiscal_year,stage,kind,account_type,tree,path FROM budget_yoy WHERE basis='budget_book' AND jurisdiction='pensacola'").fetchall():
        if (r["basis"], r["jurisdiction"], r["fiscal_year"], r["stage"], r["kind"], r["account_type"] or "", r["tree"] or "", r["path"]) not in seen:
            con.execute("DELETE FROM budget_yoy WHERE id=?", (r["id"],))
            cnt("pensacola_yoy_removed")
    con.commit()


def run(con, run_=None, data_dir=None):
    data_dir = data_dir or config.data_dir()
    parse_books(con, run_, data_dir)
    crosscheck(con, run_)
    yoy(con, run_)
