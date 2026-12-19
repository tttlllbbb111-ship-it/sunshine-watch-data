"""Seed officials from tracker/seed/members.csv and derive 'observed_in_votes' terms (first/last vote date seen)."""
import csv
from pathlib import Path

from .db import upsert
from .util import name_key, now_iso, sha256_bytes

SEED = Path(__file__).with_name("seed") / "members.csv"


def seed_members(con, run_=None):
    ts = now_iso()
    with open(SEED, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            nk = name_key(r["full_name"])
            mid, _ = upsert(con, "members", {"jurisdiction": r["jurisdiction"], "name_key": nk},
                            {"full_name": r["full_name"], "source_system": "seed", "source_url": r["source_url"],
                             "retrieved_at": ts, "content_hash": sha256_bytes(f"{r['jurisdiction']}|{nk}".encode())})
            body = con.execute("SELECT id FROM bodies WHERE jurisdiction=? AND name=? ORDER BY is_core DESC LIMIT 1",
                               (r["jurisdiction"], r["body"])).fetchone()
            _, st = upsert(con, "member_terms",
                           {"member_id": mid, "jurisdiction": r["jurisdiction"], "basis": "seed_research",
                            "role": r["role"], "district": r["district"]},
                           {"body_id": body["id"] if body else None, "term_start": r["term_start"] or None,
                            "term_end": r["term_end"] or None, "source_url": r["source_url"], "retrieved_at": ts,
                            "content_hash": sha256_bytes("|".join(r.values()).encode())})
            if run_:
                run_.count(f"seed_members_{st}")
    con.commit()


def observed_terms(con, run_=None):
    """First/last meeting date on which each member has a recorded vote (facts from votes, not official term dates)."""
    ts = now_iso()
    rows = con.execute("""
        SELECT mv.member_id, m.jurisdiction, MIN(m.meeting_date) first_d, MAX(m.meeting_date) last_d
        FROM member_votes mv JOIN votes v ON v.id=mv.vote_id JOIN meetings m ON m.id=v.meeting_id
        WHERE mv.member_id IS NOT NULL AND mv.position IN ('yes','no','abstain') GROUP BY mv.member_id, m.jurisdiction""").fetchall()
    for r in rows:
        upsert(con, "member_terms", {"member_id": r["member_id"], "jurisdiction": r["jurisdiction"],
                                     "basis": "observed_in_votes", "role": "first/last recorded vote", "district": None},
               {"term_start": r["first_d"], "term_end": r["last_d"], "source_url": None, "retrieved_at": ts,
                "content_hash": sha256_bytes(f"{r['member_id']}|{r['first_d']}|{r['last_d']}".encode())})
    con.commit()
    if run_:
        run_.count("observed_terms", len(rows))
