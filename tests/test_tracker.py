import gzip, json, sqlite3, tempfile
from pathlib import Path

import pytest

from tracker import db, members
from tracker.scrapers import budgetbooks, civicclerk, opengov
from tracker.util import content_hash, html_to_text, name_key, scrub

SCHEMA_FORBIDDEN = ("flag", "red", "verdict", "score", "pattern", "suspicious", "risk", "label")


@pytest.fixture()
def con(tmp_path):
    return db.connect(tmp_path / "t.db")


def test_schema_has_no_interpretive_columns(con):
    cols = []
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        if t == "owner_flags" or t.startswith("sqlite_"):
            continue
        cols += [(t, r["name"]) for r in con.execute(f"PRAGMA table_info({t})")]
    bad = [(t, c) for t, c in cols if any(w in c.lower().split("_") for w in SCHEMA_FORBIDDEN)]
    assert not bad, bad


def test_every_fact_table_has_provenance(con):
    for t in ("meetings", "agenda_items", "documents", "votes", "member_votes", "budget_lines"):
        cols = {r["name"] for r in con.execute(f"PRAGMA table_info({t})")}
        assert {"retrieved_at", "content_hash"} <= cols, t
    for t in ("meetings", "agenda_items", "votes", "member_votes", "budget_lines"):
        cols = {r["name"] for r in con.execute(f"PRAGMA table_info({t})")}
        assert "source_url" in cols, t


def test_scrub_makes_hash_stable():
    a = {"x": 1, "currentDate": "t1", "items": [{"modifiedDate": "a", "u": "https://b/x.pdf?sig=AAA"}]}
    b = {"x": 1, "currentDate": "t2", "items": [{"modifiedDate": "b", "u": "https://b/x.pdf?sig=BBB"}]}
    assert content_hash(a) == content_hash(b)
    assert content_hash(a) != content_hash({**a, "x": 2})


def test_upsert_idempotent(con):
    k = {"jurisdiction": "pensacola", "name_key": "x"}
    v = {"full_name": "X", "retrieved_at": "t", "content_hash": "h1"}
    id1, s1 = db.upsert(con, "members", k, v)
    id2, s2 = db.upsert(con, "members", k, v)
    id3, s3 = db.upsert(con, "members", k, {**v, "content_hash": "h2"})
    assert (s1, s2, s3) == ("new", "same", "changed") and id1 == id2 == id3


def test_name_key_and_html():
    assert name_key("Teniadé Broughton") == name_key("teniade  broughton")
    assert html_to_text("<u>9:02 a.m.</u> Hearing&nbsp;&amp; more") == "9:02 a.m. Hearing & more"


class FakeRun:
    def __init__(self): self.c = {}
    def count(self, k, n=1): self.c[k] = self.c.get(k, 0) + n


def test_civicclerk_structured_votes_load(con):
    ts = "2026-01-01T00:00:00Z"
    body, _ = db.upsert(con, "bodies", {"jurisdiction": "pensacola", "source_system": "civicclerk", "source_id": "26"},
                        {"name": "City Council", "retrieved_at": ts, "content_hash": "b"})
    mid, _ = db.upsert(con, "meetings", {"source_system": "civicclerk", "jurisdiction": "pensacola", "source_id": "1"},
                       {"body_id": body, "source_url": "u", "retrieved_at": ts, "content_hash": "m"})
    iid, _ = db.upsert(con, "agenda_items", {"source_system": "civicclerk", "meeting_id": mid, "source_id": "9"},
                       {"source_url": "u", "retrieved_at": ts, "content_hash": "i"})
    item = {"id": 9, "minutesItemVotes": [{"motionName": "Approve", "initiatedBy": "A B", "secondedBy": "C D", "passFail": 1,
                                           "yesVotes": ["A B", "C D", "Teniadé Broughton"], "noVotes": ["E F"], "abstainVotes": []}]}
    r = FakeRun()
    civicclerk.scrape_item_votes(con, r, "pensacola", mid, iid, item, "http://src", ts)
    civicclerk.scrape_item_votes(con, r, "pensacola", mid, iid, item, "http://src", ts)  # idempotent
    assert con.execute("SELECT count(*) FROM votes").fetchone()[0] == 1
    assert con.execute("SELECT count(*) FROM member_votes").fetchone()[0] == 4
    v = con.execute("SELECT yes_count,no_count,confidence,source_url FROM votes").fetchone()
    assert tuple(v) == (3, 1, "source_structured", "http://src")
    assert r.c.get("votes_same") == 1


def test_budget_classify():
    assert budgetbooks.classify("https://x/a/fy-26-27-adopted-book.pdf") == (2027, "adopted")
    assert budgetbooks.classify("https://x/a/fy-2024-2025-proposed-community-partners-requests.pdf") == (2025, "community_partners")
    assert budgetbooks.classify("https://x/a/bocc_budget_citizens-guide.pdf") == (None, "other")


def test_opengov_version():
    assert opengov.version_of({"data_set_type": "actual", "name": None}) == "actual"
    assert opengov.version_of({"data_set_type": "budget", "name": "2026-27 Adopted"}) == "adopted"
    assert opengov.version_of({"data_set_type": "budget", "name": "2026-27 Proposed"}) == "proposed"


def test_seed_members(con):
    members.seed_members(con)
    members.seed_members(con)
    assert con.execute("SELECT count(*) FROM members").fetchone()[0] >= 10
    n = con.execute("SELECT count(*) FROM member_terms").fetchone()[0]
    members.seed_members(con)
    assert con.execute("SELECT count(*) FROM member_terms").fetchone()[0] == n


def test_legistar_since_clamps_after_feed_end():
    from datetime import date
    from tracker.scrapers.legistar import effective_since
    assert effective_since(date(2026, 11, 28)) == date(2020, 10, 26)
    assert effective_since(date(2021, 1, 15)) == date(2021, 1, 15)
