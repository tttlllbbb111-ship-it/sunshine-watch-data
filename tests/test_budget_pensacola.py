"""Phase 3b tests (City of Pensacola budget books). tests/fixtures/pensacola_fy26_excerpt.txt = verbatim pdftotext pages of the
FY2026 Approved Budget (fund-type summary, summary by function, uses of funds, General Fund expenditures, Parking Fund)."""
from pathlib import Path

import pytest

from tracker import db
from tracker.budget import normalize, ocr, pensacola, pensacola_pipeline
from tracker.scrapers import budgetbooks

FX = Path(__file__).parent / "fixtures"
TEXT = (FX / "pensacola_fy26_excerpt.txt").read_text(encoding="utf-8")


def parse(text=TEXT):
    return pensacola.parse_document({"id": 1, "fiscal_year": 2026}, text.split("\f"))


@pytest.fixture(scope="module")
def figs():
    return parse()[0]


def pick(figs, **kw):
    return [f for f in figs if all(f.get(k) == v for k, v in kw.items())]


def test_tables_found(figs):
    _, st = parse()
    assert (st["function_summary"], st["fund_type_matrix"], st["pie_tables"], st["fund_page_groups"]) == (1, 1, 1, 3)
    assert st["fund_page_groups_header_unparsed"] == 0


def test_summary_by_function_columns_stages_and_totals(figs):
    t = {(f["fiscal_year"], f["stage"]): f for f in pick(figs, table_kind="summary_by_function", row_name="TOTAL FINANCIAL USES")}
    assert {k: v["amount_cents"] for k, v in t.items()} == {(2023, "actual"): 28731265600, (2024, "actual"): 28723178700,
                                                            (2025, "beginning_budget"): 31139980000, (2026, "approved"): 33327360000}
    assert all(v["status"] == "confirmed" and v["page"] == 2 for v in t.values())


def test_fund_type_matrix_cells_land_in_the_right_columns(figs):
    row = {f["measure"]: f["amount_cents"] for f in pick(figs, table_kind="summary_by_fund_type", row_name="TOTAL FINANCIAL USES")}
    assert row["general_fund"] == 8080280000 and row["enterprise_funds"] == 13522120000 and row["total"] == 33327360000
    assert sum(v for k, v in row.items() if k != "total") == row["total"]
    sparse = {f["measure"] for f in pick(figs, table_kind="summary_by_fund_type", row_name="Ad Valorem Taxes - City")}
    assert sparse == {"general_fund", "total"}
    assert all(f["status"] == "confirmed" for f in figs if f["table_kind"] == "summary_by_fund_type")


def test_general_fund_department_subtotals_with_headings(figs):
    gf = {f["entity"]: f for f in pick(figs, table_kind="fund_expenditure", section="GENERAL FUND", row_name="SUB-TOTAL", fiscal_year=2026)}
    assert gf["CITY COUNCIL"]["amount_cents"] == 114700000 and gf["POLICE"]["amount_cents"] == 3089030000 and gf["FIRE"]["amount_cents"] == 1597020000
    tot = pick(figs, table_kind="fund_expenditure", section="GENERAL FUND", row_name="TOTAL EXPENDITURES", fiscal_year=2026)[0]
    assert tot["amount_cents"] == 8069910000 and tot["status"] == "confirmed" and tot["is_total_row"] == 1
    assert sum(f["amount_cents"] for f in gf.values()) == tot["amount_cents"]     # the book's own sub-totals re-add


def test_fund_pages_continue_across_pages(figs):
    pages = {f["page"] for f in pick(figs, table_kind="fund_expenditure", section="GENERAL FUND")}
    assert pages == {4, 5, 6, 7}


def test_parking_fund_revenue_sub_total_that_includes_fund_balance_logic(figs):
    t = pick(figs, table_kind="fund_revenue", section="PARKING FUND", row_name="TOTAL REVENUES AND FUND BALANCE", fiscal_year=2026)[0]
    assert t["amount_cents"] == 203120000 and t["status"] == "confirmed"


def test_uses_of_funds_page(figs):
    u = {f["row_name"]: f["amount_cents"] for f in pick(figs, table_kind="uses_of_funds")}
    assert u["Public Safety"] == 5060120000 and u["TOTAL FINANCIAL USES"] == 33327360000
    assert "FY 2026" not in u            # the page footer is not a row


def test_every_snippet_is_verbatim_at_its_offsets(figs):
    for f in figs:
        assert TEXT[f["char_start"]:f["char_end"]] == f["snippet"]
        assert f["page"] == TEXT[:f["char_start"]].count("\f") + 1


def test_tampered_detail_row_makes_the_block_unconfirmed():
    assert TEXT.count("923,268") == 1
    bad = TEXT.replace("923,268", "924,268", 1)               # City Council personnel services, FY2023 column
    f, _ = parse(bad)
    council = [x for x in f if x["table_kind"] == "fund_expenditure" and x["entity"] == "CITY COUNCIL" and x["row_name"] == "SUB-TOTAL"]
    by_fy = {x["fiscal_year"]: x for x in council}
    assert by_fy[2023]["status"] == "unconfirmed" and any("sub_total" in r for r in by_fy[2023]["reasons"])
    assert by_fy[2025]["status"] == "confirmed"                # other columns of the same row still re-add
    assert [x for x in f if x["entity"] == "POLICE" and x["row_name"] == "SUB-TOTAL"][0]["status"] == "confirmed"


def test_tampered_matrix_total_column_is_unconfirmed():
    bad = TEXT.replace("333,273,600", "333,273,601", 1)
    f, _ = parse(bad)
    cells = pick(f, table_kind="summary_by_fund_type", row_name="TOTAL FINANCIAL USES")
    assert cells and all(c["status"] == "unconfirmed" for c in cells if c["measure"] == "total")


# ------------------------------------------------------------------ OCR layout (no engine needed)
def test_ocr_layout_puts_numbers_right_aligned_and_merges_split_rows():
    boxes = [(10, 100, 200, 120, "Ad Valorem Taxes - City"), (900, 100, 1000, 120, "29,364,200"), (1500, 100, 1600, 120, "29,364,200"),
             (10, 140, 150, 160, "Interest Income"), (900, 150, 1000, 168, "1,700,000"), (1200, 150, 1300, 168, "110,000")]
    txt = ocr.layout_text(boxes, 1700)
    lines = [l.strip() for l in txt.splitlines()]
    assert len(lines) == 2 and lines[1].startswith("Interest Income")
    row = pensacola.prow(lines[0], 2)
    assert row and row[0] == "Ad Valorem Taxes - City" and row[1] == ["29,364,200", "29,364,200"]


# ------------------------------------------------------------------ scraper classification
def test_archive_titles_are_classified():
    assert budgetbooks.classify_pensacola("FY 2027 Approved Budget (PDF)") == (2027, "approved")
    assert budgetbooks.classify_pensacola("FY 2025 Approved Budget in Brief (PDF)") == (2025, "in_brief")
    assert budgetbooks.classify_pensacola("FY 2024 Approved Budget In Brief (PDF)")[1] == "in_brief"
    assert budgetbooks.classify_pensacola("Something else")[1] == "other"


# ------------------------------------------------------------------ pipeline
@pytest.fixture()
def pcon(tmp_path):
    con = db.connect(tmp_path / "t.db")
    con.execute("""INSERT INTO documents(id,jurisdiction,doc_type,source_system,source_key,url,sha256,extracted_text,fiscal_year,doc_status,retrieved_at,content_hash)
                   VALUES (1,'pensacola','budget_book','cityofpensacola','ADID:1','https://example.test/pz26.pdf','sha1',?,2026,'approved','2026-11-01','c')""", (TEXT,))
    for acct, amt in (("expense", 28723178700), ("revenue", 31244930600)):
        con.execute("""INSERT INTO budget_lines(jurisdiction,fiscal_year,version,dataset_name,account_type,breakdown,level,level_name,path,fund,department,line_name,
                       amount_cents,source_system,source_url,source_ref,data_updated_at,retrieved_at,content_hash) VALUES
                       ('pensacola',2024,'actual','FY2024 Actual',?,'Departments',0,'Departments','Everything',NULL,'Everything','Everything',?,'opengov',
                        'https://example.test/og','dataset:'||?||' node:n','2026-10-01','2026-11-01','h')""", (acct, amt, "c" * 36))
    con.commit()
    return con


def one(con, sql, *a):
    return [dict(r) for r in con.execute(sql, a)]


def test_pipeline_figures_crosscheck_and_yoy(pcon, tmp_path):
    normalize.run(pcon)
    pensacola_pipeline.run(pcon, None, tmp_path)
    n = one(pcon, "SELECT COUNT(*) n FROM budget_book_figures WHERE jurisdiction='pensacola' AND status='confirmed'")[0]["n"]
    assert n > 300
    f = one(pcon, "SELECT * FROM budget_book_figures WHERE row_name='TOTAL FINANCIAL USES' AND table_kind='summary_by_function' AND fiscal_year=2026")[0]
    assert f["source_url"] == "https://example.test/pz26.pdf#page=2" and f["text_source"] == "pdf_text"
    cc = one(pcon, "SELECT * FROM budget_crosscheck WHERE jurisdiction='pensacola' AND subject LIKE '%TOTAL FINANCIAL USES' AND stage='actual'")
    assert cc and cc[0]["result"] == "equal" and cc[0]["book_amount_cents"] == cc[0]["opengov_amount_cents"] == 28723178700
    assert cc[0]["book_url"].endswith("#page=2") and cc[0]["opengov_url"] == "https://example.test/og"
    y = one(pcon, """SELECT * FROM budget_yoy WHERE jurisdiction='pensacola' AND stage='actual' AND fiscal_year=2024
                     AND kind='book_pensacola_summary_by_function' AND name='TOTAL FINANCIAL USES'""")[0]
    assert (y["prior_amount_cents"], y["current_amount_cents"]) == (28731265600, 28723178700)
    assert y["change_cents"] == -8086900 and y["change_pct"] == pytest.approx(-0.02814, abs=1e-4)
    assert y["current_url"].endswith("#page=2") and y["prior_url"].endswith("#page=2") and y["current_ref"] != y["prior_ref"]


def test_pipeline_idempotent_and_does_not_touch_escambia(pcon, tmp_path):
    pcon.execute("""INSERT INTO documents(id,jurisdiction,doc_type,source_system,source_key,url,sha256,extracted_text,fiscal_year,doc_status,retrieved_at,content_hash)
                    VALUES (2,'escambia','budget_book','county','k','https://example.test/e.pdf','sha2','x',2027,'adopted','2026-11-01','c')""")
    pcon.commit()
    normalize.run(pcon)
    pensacola_pipeline.run(pcon, None, tmp_path)
    tables = ("budget_book_figures", "budget_crosscheck", "budget_yoy")
    before = {t: one(pcon, f"SELECT * FROM {t} ORDER BY id") for t in tables}
    normalize.run(pcon)
    pensacola_pipeline.run(pcon, None, tmp_path)
    after = {t: one(pcon, f"SELECT * FROM {t} ORDER BY id") for t in tables}
    assert before == after and all(before[t] for t in tables)


# ---- Phase 4 / Step B: OCR thousands separators, position-aware cells, account-level pages ----
def test_fix_thousands_ocr_dots():
    from tracker.budget import pensacola as P
    assert P.cents("412.836") == 41283600
    assert P.cents("91.,200") == 9120000
    assert P.cents("(8,400)") == -840000
    assert P.cents("12.50") == 1250        # a real two-decimal figure is not a thousands token


def test_row_cells_keeps_blank_columns_blank():
    from tracker.budget import pensacola as P
    centers = [40, 52, 64]
    ln = "Capital Outlay" + " " * 20 + "26,329" + " " * 6 + "5,000"
    # build a line whose numbers end at x=40 and x=64 (columns 0 and 2)
    ln = "Capital Outlay".ljust(34) + "26,329".rjust(6) + " " * 18 + "5,000".rjust(5)
    r = P.row_cells(ln, 3, centers, 26)
    assert r[0] == "Capital Outlay" and r[1] == [2632900, None, 500000]


def _acct_page(rows, fund="Fund 112 - PARKING MANAGEMENT FUND", dept="1120 PARKING"):
    def fmt(v):
        return "" if v is None else f"{v:,}"
    hdr = " " * 40 + "".join(h.rjust(14) for h in ["FY 2024", "FY 2025", "FY 2026", "FY 2027", "FY 2027"])
    st = " " * 40 + "".join(h.rjust(14) for h in ["ACTUAL", "ACTUAL", "BUDGET", "RECOMMENDED", "APPROVED"])
    out = [fund, dept, hdr, st, "Account/Title"]
    for name, vals in rows:
        out.append(name.ljust(40) + "".join(fmt(v).rjust(14) for v in vals))
    return "\n".join(out)


def test_account_pages_confirm_only_when_the_page_re_adds():
    from tracker.budget import pensacola as P
    from tracker.budget.bookparse import page_offsets
    good = [("511100 SALARIES", [100, 110, 120, 130, 130]), ("511800 MEDICARE", [10, 11, None, 13, 13]), ("513300 RETIREMENT", [5, 6, 7, 8, 8]),
            ("SUBTOTAL PERSONNEL SERVICES", [115, 127, 127, 151, 151]), ("533100 OFFICE SUPPLIES", [1, 2, 3, 4, 4]),
            ("533200 SUPPLIES", [2, 2, 2, 2, 2]), ("533300 REPAIRS", [3, 3, 3, 3, 3]), ("SUBTOTAL OPERATING EXPENSES", [6, 7, 8, 9, 9]),
            ("SUBTOTAL 1120 PARKING", [121, 134, 135, 160, 160])]
    pg = _acct_page(good)
    figs, st = P.parse_account_pages({"id": 1}, [pg], page_offsets(pg), set())
    assert st["account_rows"] == len(good)
    assert all(not f["reasons"] for f in figs), [f["reasons"] for f in figs if f["reasons"]][:2]
    med = [f for f in figs if "MEDICARE" in f["row_name"]]
    assert len(med) == 4                       # the blank FY2026 cell produces no figure
    assert {f["stage"] for f in figs} == {"actual", "beginning_budget", "proposed", "approved"}
    bad = [(n, v) for n, v in good]
    bad[0] = ("511100 SALARIES", [999, 110, 120, 130, 130])      # misread digit: block no longer re-adds
    pg2 = _acct_page(bad)
    figs2, _ = P.parse_account_pages({"id": 1}, [pg2], page_offsets(pg2), set())
    assert any(f["reasons"] for f in figs2 if f["column_header"].startswith("FY 2024"))
    assert all(not f["reasons"] for f in figs2 if f["column_header"].startswith("FY 2025"))
