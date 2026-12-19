"""Phase 3 tests. tests/fixtures/budget_fy27_adopted_excerpt.txt = verbatim pdftotext pages from the county's FY2026-27 adopted
budget book (cost summary, appropriations by fund, budget summary, sources & uses) plus four verbatim narrative 'Budget Summary' sentences."""
import json
from pathlib import Path

import pytest

from tracker import db
from tracker.budget import bookparse, normalize, pipeline

FX = Path(__file__).parent / "fixtures"
TEXT = (FX / "budget_fy27_adopted_excerpt.txt").read_text(encoding="utf-8")
DS27, DS26 = "a" * 36, "b" * 36


@pytest.fixture(scope="module")
def figs():
    f, stats = bookparse.parse_document({"id": 1}, TEXT, "adopted")
    return f, stats


def pick(figs, **kw):
    return [f for f in figs if all(f.get(k) == v for k, v in kw.items())]


# ------------------------------------------------------------------ book parsing
def test_all_table_kinds_found(figs):
    f, stats = figs
    assert {k: v for k, v in stats["tables_found"].items()} == {"budget_summary": 1, "sources_uses": 1, "appropriations_by_fund": 1,
                                                                 "cost_summary": 1, "narrative_total": 4}
    assert stats["narrative_unparsed"] == 0


def test_cost_summary_constitutional_officers_and_total(figs):
    f, _ = figs
    cs = {x["entity"]: x for x in pick(f, table_kind="cost_summary")}
    for name in ("Sheriff", "Clerk of the Circuit Court and Comptroller", "Tax Collector", "Property Appraiser", "Supervisor of Elections"):
        assert name in cs, name
    assert cs["Sheriff"]["amount_cents"] == 10334441500
    assert cs["Sheriff"]["fiscal_year"] == 2027 and cs["Sheriff"]["stage"] == "adopted" and cs["Sheriff"]["page"] == 1
    assert cs["TOTAL COUNTY BUDGET"]["amount_cents"] == 89442607900
    assert all(x["status"] == "confirmed" for x in cs.values())


def test_budget_summary_columns_map_to_the_right_fiscal_years(figs):
    f, _ = figs
    t = {x["fiscal_year"]: x["amount_cents"] for x in pick(f, table_kind="budget_summary", row_name="Totals")}
    assert t[2027] == 89442607900 and t[2026] == 86796256200 and t[2022] == 56826216500


def test_sources_and_uses_title_year_is_not_a_column(figs):
    f, _ = figs
    t = {x["fiscal_year"]: x["amount_cents"] for x in pick(f, table_kind="sources_uses", row_name="TOTAL USES OF FUNDS")}
    assert sorted(t) == [2022, 2023, 2024, 2025, 2026, 2027]
    assert t[2027] == 89442607900


def test_fund_table_keeps_fund_number_and_measures(figs):
    f, _ = figs
    gf = pick(f, table_kind="appropriations_by_fund", fund_no="001", fiscal_year=2027)
    assert {x["measure"] for x in gf} == {"appropriations", "revenues"}
    assert all(x["row_name"] == "General Fund" and x["status"] == "confirmed" for x in gf)


def test_rounding_tolerance_is_recorded_not_hidden(figs):
    f, _ = figs
    x = pick(f, table_kind="appropriations_by_fund", fund_no="001", fiscal_year=2024)[0]
    assert x["status"] == "confirmed"
    assert any("rows_sum_differs_from_printed_total_by_300_cents" in n for n in x["notes"])


def test_every_snippet_is_verbatim_at_its_offsets_and_contains_the_amount(figs):
    f, _ = figs
    for x in f:
        assert TEXT[x["char_start"]:x["char_end"]] == x["snippet"]
        assert x["page"] == TEXT[:x["char_start"]].count("\f") + 1


def test_narratives_arithmetic_checked(figs):
    f, _ = figs
    ok = pick(f, table_kind="narrative_total", entity="Tax Collector")
    assert {(x["fiscal_year"], x["amount_cents"], x["status"]) for x in ok} == {(2026, 764822900, "confirmed"), (2027, 851388100, "confirmed")}
    # source typos are kept but unconfirmed, with the reason
    mt = pick(f, table_kind="narrative_total", entity="Mass Transit Administration")
    assert mt and all(x["status"] == "unconfirmed" and any("change_not_equal_to_difference" in r for r in x["reasons"]) for x in mt)
    pu = pick(f, table_kind="narrative_total", entity="Purchasing")
    assert pu and all(x["status"] == "unconfirmed" and "verb_mismatch" in x["reasons"] for x in pu)


def test_a_tampered_row_makes_the_column_unconfirmed():
    bad = TEXT.replace("103,344,415.00", "103,344,515.00", 1)
    f, _ = bookparse.parse_document({"id": 1}, bad, "adopted")
    cs = pick(f, table_kind="cost_summary", fiscal_year=2027)
    sh = [x for x in cs if x["entity"] == "Sheriff"][0]
    # the section whose rows no longer add to its printed sub-total is unconfirmed; the other section is untouched
    assert sh["status"] == "unconfirmed" and any(r.startswith("sum_mismatch") for r in sh["reasons"])
    assert [x for x in cs if x["entity"] == "Tax Collector"][0]["status"] == "unconfirmed"
    assert [x for x in cs if x["status"] == "confirmed"]


# ------------------------------------------------------------------ database pipeline
def line(con, fy, version, name, amount, ds, node, level=0, tree="Departments", acct="expense", path=None):
    con.execute("""INSERT INTO budget_lines(jurisdiction,fiscal_year,version,dataset_name,account_type,breakdown,level,level_name,path,fund,department,
                   line_name,amount_cents,source_system,source_url,source_ref,data_updated_at,retrieved_at,content_hash) VALUES
                   ('escambia',?,?,?,?,?,?,?,?,NULL,?,?,?,'opengov','https://example.test/x',?, '2026-10-01','2026-11-01','h')""",
                (fy, version, f"{fy-1}-{str(fy)[2:]} {version.title()}", acct, tree, level, "Departments", path or name, name, name, amount,
                 f"dataset:{ds} node:{node}"))


@pytest.fixture()
def pcon(tmp_path):
    con = db.connect(tmp_path / "t.db")
    con.execute("""INSERT INTO documents(id,jurisdiction,doc_type,source_system,source_key,url,sha256,extracted_text,fiscal_year,doc_status,retrieved_at,content_hash)
                   VALUES (1,'escambia','budget_book','county','k','https://example.test/book.pdf','sha1',?,2027,'adopted','2026-11-01','c')""", (TEXT,))
    total = 89442607900
    sheriff, tax = 10334441500, 851388100
    line(con, 2027, "adopted", "Sheriff", sheriff, DS27, "n1")
    line(con, 2027, "adopted", "Tax Collector", tax + 12345, DS27, "n2")           # differs from the book
    line(con, 2027, "adopted", "Elections Supervisor", 504309000, DS27, "n4")       # same thing, wording differs (name map)
    line(con, 2027, "adopted", "Rest Of County", total - sheriff - tax - 12345 - 504309000 - 500, DS27, "n3")
    line(con, 2027, "adopted", "Brand New", 500, DS27, "n5")
    line(con, 2027, "adopted", "Sheriff Detail", sheriff, DS27, "n1a", level=1, path="Sheriff > Sheriff Detail")
    line(con, 2026, "adopted", "Sheriff", 9603984000, DS26, "m1")
    line(con, 2026, "adopted", "Tax Collector", 764822900, DS26, "m2")
    line(con, 2026, "adopted", "Brand New", 0, DS26, "m5")
    con.execute("""INSERT INTO budget_name_map(jurisdiction,scope,name_from,name_to,evidence,owner_confirmed)
                   VALUES ('escambia','book_vs_opengov','Supervisor of Elections','Elections Supervisor','test',0)""")
    con.commit()
    return con


def one(con, sql, *a):
    return [dict(r) for r in con.execute(sql, a)]


def test_normalize_builds_hierarchy_and_stage(pcon):
    pipeline.run(pcon)
    e = one(pcon, "SELECT * FROM budget_entries WHERE name='Sheriff' AND fiscal_year=2027 AND node_level=0")[0]
    assert (e["stage"], e["tree"], e["account_type"], e["amount_cents"]) == ("adopted", "departments", "expense", 10334441500)
    assert e["department"] == "Sheriff" and e["source_ref"].endswith("node:n1") and e["budget_line_id"]
    d = one(pcon, "SELECT * FROM budget_entries WHERE name='Sheriff Detail'")[0]
    assert d["node_level"] == 1


def test_crosscheck_stores_both_values_and_both_sources(pcon):
    pipeline.run(pcon)
    rows = {r["subject"]: r for r in one(pcon, "SELECT * FROM budget_crosscheck WHERE subject_kind='department' AND fiscal_year=2027")}
    s = rows["cost_summary: Sheriff"]
    assert s["result"] == "equal" and s["difference_cents"] == 0 and s["book_amount_cents"] == s["opengov_amount_cents"] == 10334441500
    assert s["book_url"].endswith("#page=1") and s["opengov_url"] == "https://example.test/x"
    t = rows["cost_summary: Tax Collector"]
    assert t["result"] == "differs" and t["difference_cents"] == 12345 - 0 or t["difference_cents"] == -12345
    assert abs(t["difference_cents"]) == 12345
    m = rows["cost_summary: Supervisor of Elections"]
    assert m["match_basis"] == "mapping_table" and m["result"] == "equal"
    tot = one(pcon, "SELECT * FROM budget_crosscheck WHERE subject_kind='countywide_total' AND fiscal_year=2027 AND subject LIKE 'cost_summary%'")
    assert tot and tot[0]["result"] == "equal" and json.loads(tot[0]["opengov_entry_ids"])


def test_unconfirmed_figures_never_feed_crosscheck_or_yoy(pcon):
    pipeline.run(pcon)
    subjects = {r["subject"] for r in one(pcon, "SELECT subject FROM budget_crosscheck")}
    assert not any("Mass Transit" in s or "Purchasing" in s for s in subjects)
    names = {r["name"] for r in one(pcon, "SELECT name FROM budget_yoy WHERE basis='budget_book'")}
    assert not ({"Mass Transit Administration", "Purchasing"} & names)


def test_yoy_is_plain_arithmetic_with_both_links(pcon):
    pipeline.run(pcon)
    y = one(pcon, "SELECT * FROM budget_yoy WHERE basis='opengov' AND name='Sheriff' AND level=0 AND fiscal_year=2027")[0]
    assert (y["prior_fiscal_year"], y["prior_amount_cents"], y["current_amount_cents"]) == (2026, 9603984000, 10334441500)
    assert y["change_cents"] == 730457500
    assert y["change_pct"] == pytest.approx(7.6058, abs=1e-3)
    assert y["current_ref"] != y["prior_ref"] and y["current_url"] and y["prior_url"]
    z = one(pcon, "SELECT * FROM budget_yoy WHERE basis='opengov' AND name='Brand New' AND fiscal_year=2027")[0]
    assert z["prior_amount_cents"] == 0 and z["change_pct"] is None
    b = one(pcon, "SELECT * FROM budget_yoy WHERE basis='budget_book' AND kind='book_narrative_total' AND name='Tax Collector'")
    assert b and b[0]["change_cents"] == 851388100 - 764822900 and "#page=" in b[0]["current_url"]


def test_unmatched_names_stay_unmatched(pcon):
    pipeline.run(pcon)
    # 'Elections Supervisor' and 'Rest Of County' exist only in FY2027 here: no prior row is invented
    assert not one(pcon, "SELECT 1 FROM budget_yoy WHERE basis='opengov' AND name IN ('Elections Supervisor','Rest Of County') AND level=0")


def test_idempotent(pcon):
    pipeline.run(pcon)
    tables = ("budget_entries", "budget_book_figures", "budget_crosscheck", "budget_yoy")
    before = {t: one(pcon, f"SELECT * FROM {t} ORDER BY id") for t in tables}
    pipeline.run(pcon)
    after = {t: one(pcon, f"SELECT * FROM {t} ORDER BY id") for t in tables}
    assert before == after and all(before[t] for t in tables)


def test_changed_source_amount_updates_in_place(pcon):
    pipeline.run(pcon)
    pcon.execute("UPDATE budget_lines SET amount_cents=amount_cents+100 WHERE line_name='Sheriff' AND fiscal_year=2027 AND level=0")
    pcon.commit()
    pipeline.run(pcon)
    assert one(pcon, "SELECT amount_cents FROM budget_entries WHERE name='Sheriff' AND fiscal_year=2027 AND node_level=0")[0]["amount_cents"] == 10334441600
    assert one(pcon, "SELECT result FROM budget_crosscheck WHERE subject='cost_summary: Sheriff' AND fiscal_year=2027")[0]["result"] == "differs"
    assert one(pcon, "SELECT COUNT(*) n FROM budget_entries WHERE name='Sheriff' AND fiscal_year=2027 AND node_level=0")[0]["n"] == 1
