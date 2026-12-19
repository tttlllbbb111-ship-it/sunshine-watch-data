"""Phase 2 tests. Fixtures in tests/fixtures are verbatim excerpts of real minutes PDFs (pdftotext -layout output)."""
import json
import re
from datetime import date
from pathlib import Path

import pytest

from tracker import db
from tracker.extract import bcc, llm, pensacola, pipeline
from tracker.extract.common import page_of
from tracker.extract.providers import (GeminiProvider, MockProvider, OllamaProvider, get_provider)

FX = Path(__file__).parent / "fixtures"


def load(name):
    return (FX / name).read_text(encoding="utf-8")


def bcc_votes(name, d):
    t = load(name)
    h = bcc.parse_header(t)
    rm = bcc.build_rosters({1: (d, h)})(d)
    vs = bcc.build_votes(t, h, rm, d)
    for v in vs:
        bcc.validate(v, t)
    return t, h, rm, vs


def pos(v):
    return {m["full_name"].split()[-1]: m["position"] for m in v.members}


# ------------------------------------------------------------------ rule parser: Escambia
def test_bcc_header_and_roster():
    t, h, rm, _ = bcc_votes("bcc_2023-12-07.txt", date(2023, 12, 7))
    assert [d for _, d in h["present"]] == ["5", "4", "1", "2", "3"]
    assert rm["5"] == "Steven L. Barry" and len(rm) == 5


def test_bcc_unanimous_abstain_and_no():
    t, h, rm, vs = bcc_votes("bcc_2023-12-07.txt", date(2023, 12, 7))
    assert [v.status for v in vs] == ["confirmed"] * len(vs)
    una = next(v for v in vs if v.disposition == "Carried unanimously")
    assert set(pos(una).values()) == {"yes"} and una.unanimous
    ab = next(v for v in vs if "abstaining" in v.disposition)
    assert pos(ab)["Barry"] == "abstain" and sorted(pos(ab).values()).count("yes") == 4
    no = next(v for v in vs if "voting" in v.disposition and "Bender" in v.disposition)
    assert pos(no)["Bender"] == "no" and pos(no)["Kohler"] == "no" and list(pos(no).values()).count("yes") == 3
    for v in vs:  # provenance: verbatim quote at stored offsets, page derivable
        assert t[v.char_start:v.char_end] == v.quote
        assert v.quote.startswith("Motion:") and "Disposition:" in v.quote
        assert page_of(t, v.char_start) >= 1


def test_bcc_absent_and_temporarily_out():
    _, _, _, vs = bcc_votes("bcc_2024-01-23.txt", date(2024, 1, 23))
    v = vs[0]
    assert v.status == "confirmed"
    p = pos(v)
    assert p["May"] == "absent" and p["Kohler"] == "absent"
    assert {m["detail"] for m in v.members if m["position"] == "absent"} == {"temporarily_out", "absent"}


def test_bcc_failed_vote_tally():
    _, _, _, vs = bcc_votes("bcc_2025-01-09.txt", date(2025, 1, 9))
    v = vs[0]
    assert v.status == "confirmed" and v.result_raw == "Failed"
    assert sorted(pos(v).items()) == sorted({"Barry": "no", "May": "no", "Hofberger": "no", "Kohler": "yes", "Bergosh": "yes"}.items()) \
        or list(pos(v).values()).count("no") == 3


@pytest.mark.parametrize("d,ok,named,y,n", [
    ("Carried unanimously", True, [], None, None),
    ("Carried 4 - 0", True, [], 4, 0),
    ("Carried 3-0, with Commissioner May temporarily out of Board Chambers", True, [("May", "absent", "temporarily_out")], 3, 0),
    ("Carried 4-0, with Commissioner Barry abstaining and filing Form 8B, Memorandum and Voting Conflict for County, Municipal, and other Local Public Officers", True, [("Barry", "abstain", "abstaining")], 4, 0),
    ("Failed 2-3, with Commissioners Barry, May, and Hofberger voting “no”", True, [("Barry", "no", "voted_no"), ("May", "no", "voted_no"), ("Hofberger", "no", "voted_no")], 2, 3),
    ("Carried 3-2, with Commissioner Barry and Commissioner May voting “no”", True, [("Barry", "no", "voted_no"), ("May", "no", "voted_no")], 3, 2),
    ("So moved", False, None, None, None),
    ("Carried 4-1, with Foo bar", False, None, None, None),
    ("Kristy Rosen, John Moore", False, None, None, None),
])
def test_disposition_grammar(d, ok, named, y, n):
    p = bcc.parse_disposition(d)
    assert p["ok"] is ok
    if ok:
        assert p["named"] == named and p["y"] == y and p["n"] == n


def test_unresolvable_passage_is_needs_review_not_guessed():
    t = "Present: Commissioner A Barry, District 5\n Commissioner B Bender, District 4\n Commissioner C Bergosh, District 1\n" \
        " Commissioner D Kohler, District 2\n Commissioner E May, District 3\nLocation: x\n\n" \
        "  Motion: Move it\n  Made by: Commissioner May\n  Seconded by: Commissioner Barry\n  Disposition: So moved\n"
    h = bcc.parse_header(t)
    vs = bcc.build_votes(t, h, bcc.build_rosters({1: (date(2024, 1, 1), h)})(date(2024, 1, 1)), date(2024, 1, 1))
    assert vs[0].status == "needs_review" and not vs[0].members


# ------------------------------------------------------------------ validator failures -> 'unconfirmed'
def test_validator_tally_mismatch_name_and_quote():
    t, h, rm, vs = bcc_votes("bcc_2023-12-07.txt", date(2023, 12, 7))
    base = next(v for v in vs if "voting" in v.disposition and "Bender" in v.disposition)
    import copy
    v = copy.deepcopy(base); v.stated_yes = 4; v.status = "pending"
    bcc.validate(v, t)
    assert v.status == "unconfirmed" and any(r.startswith("tally_mismatch") for r in v.reasons)
    v = copy.deepcopy(base); v.named_unknown = ["Zed"]; v.status = "pending"
    bcc.validate(v, t)
    assert v.status == "unconfirmed" and any("not_seated" in r for r in v.reasons)
    v = copy.deepcopy(base); v.quote = v.quote.replace("Bender", "Bandar"); v.status = "pending"
    bcc.validate(v, t)
    assert v.status == "unconfirmed" and "quote_not_verbatim_at_offsets" in v.reasons
    v = copy.deepcopy(base); v.members = v.members[:4]; v.status = "pending"
    bcc.validate(v, t)
    assert v.status == "unconfirmed" and any(r.startswith("roster_size") for r in v.reasons)


# ------------------------------------------------------------------ rule parser: Pensacola
def test_pensacola_header_wrapped_names_and_page_break():
    t = load("pensacola_2023-12-14.txt")
    h = pensacola.parse_header(t)
    assert len(h["present"]) == 7 and not h["absent"]
    vs = pensacola.build_votes(t, h)
    for v in vs:
        pensacola.validate(v, t)
    assert [v.status for v in vs] == ["confirmed", "confirmed"]
    a, b = vs
    assert pos(a) == {"Jones": "yes", "Moore": "yes", "Broughton": "yes", "Patton": "yes", "Wiggins": "yes", "Bare": "no", "Brahier": "no"}
    assert (a.stated_yes, a.stated_no) == (5, 2)
    assert set(pos(b).values()) == {"yes"} and len(b.members) == 7  # Yes list sits after a page break
    assert a.moved_by == "Moore" and a.seconded_by == "Wiggins"
    assert t[a.char_start:a.char_end] == a.quote and a.quote.startswith("The motion passed by the following vote:")


def test_pensacola_count_mismatch_is_unconfirmed():
    t = load("pensacola_2023-12-14.txt").replace("Yes: 5 ", "Yes: 6 ", 1)
    h = pensacola.parse_header(t)
    v = pensacola.build_votes(t, h)[0]
    pensacola.validate(v, t)
    assert v.status in ("unconfirmed", "needs_review")  # never 'confirmed' when the printed count disagrees


# ------------------------------------------------------------------ LLM fallback (mock only; no network)
ROSTER = ["Steven L. Barry", "Robert D. Bender", "Jeffrey W. Bergosh", "Michael S. Kohler", "Lumon J. May"]
PASSAGE = "Motion: Move it\nMade by: Commissioner May\nSeconded by: Commissioner Barry\nDisposition: So moved\n" \
          "Commissioner Kohler voted no."
GOOD = {"result": "So moved", "unanimous": False, "yes": ["Barry", "Bender", "Bergosh", "May"], "no": ["Kohler"],
        "abstain": [], "absent": [], "quote": "Commissioner Kohler voted no."}


def run_llm(ans, stated=None, present=None):
    p = MockProvider(json.dumps(ans) if isinstance(ans, dict) else ans)
    return llm.resolve(p, None, PASSAGE, ROSTER, present or ROSTER, stated)


def test_llm_accepts_only_validated_answer():
    mem, reasons, audit = run_llm(GOOD, stated=(4, 1))
    assert mem and not reasons and {m["name_raw"]: m["position"] for m in mem}["Kohler"] == "no"
    assert audit["provider"] == "mock" and len(audit["prompt_sha256"]) == 64


@pytest.mark.parametrize("mut,frag", [
    ({"quote": "Commissioner Kohler abstained."}, "quote_not_found"),
    ({"no": ["Kohler", "Smith"]}, "name_not_seated"),
    ({"yes": ["Barry", "Bender", "Bergosh"]}, "unaccounted"),
    ({"yes": ["Barry", "Bender", "Bergosh", "May", "Kohler"]}, "listed_twice"),
])
def test_llm_rejects_hallucinations(mut, frag):
    mem, reasons, _ = run_llm({**GOOD, **mut})
    assert mem is None and any(frag in r for r in reasons)


def test_llm_tally_mismatch_and_bad_json_and_not_present():
    mem, reasons, _ = run_llm(GOOD, stated=(3, 2))
    assert mem is None and "llm_tally_mismatch_with_printed_tally" in reasons
    mem, reasons, audit = run_llm("not json at all")
    assert mem is None and reasons[0].startswith("llm_error") and audit["response_text"] == "not json at all"
    mem, reasons, _ = run_llm(GOOD, present=[n for n in ROSTER if "Kohler" not in n])
    assert mem is None and any("not_in_present_header" in r for r in reasons)


def test_no_grok_or_xai_anywhere(monkeypatch):
    with pytest.raises(ValueError):
        GeminiProvider(api_key="k", model="grok-2")
    with pytest.raises(ValueError):
        OllamaProvider(host="https://api.x.ai")
    with pytest.raises(ValueError):
        get_provider("grok")
    src = "".join(p.read_text() for p in Path(pipeline.__file__).parent.glob("*.py"))
    assert not re.search(r"api\.x\.ai|XAI_API_KEY", src, re.I)


def test_no_provider_available_means_needs_review(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:9")
    assert get_provider("none") is None and get_provider("gemini") is None
    assert get_provider("ollama") is None and get_provider("auto") is None


# ------------------------------------------------------------------ DB: schema, idempotency, fallback, cross-check
def mkdb(tmp_path, text, jur="escambia", doc_type="minutes", mdate="2023-12-07"):
    con = db.connect(tmp_path / "t.db")
    con.execute("INSERT INTO bodies(id,jurisdiction,name,source_system,source_id,is_core,retrieved_at,content_hash) VALUES (1,?,?,?,?,1,'t','h')",
                (jur, "Board", "civicclerk", "1"))
    con.execute("INSERT INTO meetings(id,body_id,jurisdiction,source_system,source_id,meeting_date,source_url,retrieved_at,content_hash) VALUES (1,1,?,?,?,?,?,'t','h')",
                (jur, "civicclerk", "1", mdate, "u"))
    con.execute("INSERT INTO documents(id,jurisdiction,meeting_id,doc_type,source_system,source_key,url,portal_url,extracted_text,retrieved_at,content_hash) VALUES (1,?,1,?,?,?,?,?,?,'t','h')",
                (jur, doc_type, "civicclerk", "k", "https://x/doc.pdf", "https://x/portal", text))
    con.commit()
    return con


def test_pipeline_idempotent_and_provenance(tmp_path):
    t = load("bcc_2023-12-07.txt")
    con = mkdb(tmp_path, t)
    pipeline.run(con, ["escambia"], None, None, None, log=lambda *_: None)
    n1 = con.execute("SELECT count(*) FROM extracted_votes").fetchone()[0]
    m1 = con.execute("SELECT count(*) FROM extracted_member_votes").fetchone()[0]
    h1 = con.execute("SELECT group_concat(content_hash) FROM extracted_votes").fetchone()[0]
    assert n1 >= 3 and m1 == n1 * 5
    pipeline.run(con, ["escambia"], None, None, None, log=lambda *_: None)
    assert con.execute("SELECT count(*) FROM extracted_votes").fetchone()[0] == n1
    assert con.execute("SELECT count(*) FROM extracted_member_votes").fetchone()[0] == m1
    assert con.execute("SELECT group_concat(content_hash) FROM extracted_votes").fetchone()[0] == h1
    for r in con.execute("SELECT e.*, d.extracted_text t FROM extracted_votes e JOIN documents d ON d.id=e.document_id"):
        assert r["t"][r["char_start"]:r["char_end"]] == r["quote"]
        assert r["page"] == page_of(r["t"], r["char_start"]) and r["source_url"].endswith(f"#page={r['page']}")
    # every member row carries the supporting text it was derived from
    assert con.execute("SELECT count(*) FROM extracted_member_votes WHERE support_quote IS NULL OR support_quote=''").fetchone()[0] == 0
    # edited source text -> rows that no longer exist are removed
    con.execute("UPDATE documents SET extracted_text=?", (t[:t.index("Motion:")] + "nothing here",))
    con.commit()
    pipeline.run(con, ["escambia"], None, None, None, log=lambda *_: None)
    assert con.execute("SELECT count(*) FROM extracted_votes").fetchone()[0] == 0


def test_pipeline_llm_fallback_with_mock_and_audit(tmp_path):
    t = ("Present:     Commissioner Steven L. Barry, Chairman, District 5\n Commissioner Robert D. Bender, District 4\n"
         " Commissioner Jeffrey W. Bergosh, District 1\n Commissioner Michael S. Kohler, District 2\n"
         " Commissioner Lumon J. May, District 3\nLocation: x\n\n  1. Recommendation: Do the thing.\n\n"
         "  Motion: Move it\n  Made by: Commissioner May\n  Seconded by: Commissioner Barry\n  Disposition: So moved\n"
         "  Commissioner Kohler voted no.\n")
    con = mkdb(tmp_path, t)
    pipeline.run(con, ["escambia"], None, None, None, log=lambda *_: None)
    assert con.execute("SELECT status FROM extracted_votes").fetchone()[0] == "needs_review"
    prov = MockProvider(json.dumps(GOOD))
    pipeline.run(con, ["escambia"], None, prov, None, log=lambda *_: None)
    r = con.execute("SELECT status, extraction_method, model FROM extracted_votes").fetchone()
    assert tuple(r) == ("confirmed", "llm_mock", "mock-1")
    assert con.execute("SELECT count(*) FROM llm_calls WHERE accepted=1").fetchone()[0] == 1
    pipeline.run(con, ["escambia"], None, None, None, log=lambda *_: None)  # a later run without a provider must not downgrade it
    assert [tuple(r) for r in con.execute("SELECT status, extraction_method FROM extracted_votes")] == [("confirmed", "llm_mock")]
    # a hallucinating model leaves it needs_review, never confirmed
    bad = MockProvider(json.dumps({**GOOD, "quote": "Commissioner Kohler abstained."}))
    con.execute("DELETE FROM llm_calls"); con.execute("DELETE FROM extracted_member_votes"); con.execute("DELETE FROM extracted_votes"); con.commit()
    pipeline.run(con, ["escambia"], None, bad, None, log=lambda *_: None)
    assert con.execute("SELECT status FROM extracted_votes").fetchone()[0] == "needs_review"
    assert con.execute("SELECT count(*) FROM llm_calls WHERE accepted=0").fetchone()[0] == 1


def test_cross_check_agree_disagree_partial():
    class V:  # minimal stand-in for a parsed vote
        def __init__(self, seq, label, ms):
            self.seq, self.item_label, self.members = seq, label, [{"full_name": n, "name_raw": n, "position": p} for n, p in ms]
    structured = {7: {"title": "Award of contract for modular shelters", "file": "24-1166",
                      "votes": [(70, {"jones": "yes", "bare": "no"})]}}
    for ms, want in [([("Casey Jones", "yes"), ("Charles Bare", "no")], "agree"),
                     ([("Casey Jones", "no"), ("Charles Bare", "no")], "disagree"),
                     ([("Casey Jones", "yes")], "partial")]:
        v = V(0, "36. 24-1166 AWARD OF CONTRACT", ms)
        pipeline.cross_check([v], structured)
        assert v.structured[1] == want and v.structured[0] == 70


def test_schema_has_no_interpretive_columns(tmp_path):
    con = db.connect(tmp_path / "s.db")
    bad = {"flag", "red", "verdict", "score", "pattern", "suspicious", "risk", "label", "concern", "rating"}
    for t in ("extracted_votes", "extracted_member_votes", "llm_calls"):
        cols = [r["name"] for r in con.execute(f"PRAGMA table_info({t})")]
        assert not [c for c in cols if bad & set(c.lower().split("_"))], (t, cols)
    assert {r[0] for r in con.execute("SELECT DISTINCT status FROM extracted_votes")} <= {"confirmed", "unconfirmed", "needs_review"}
