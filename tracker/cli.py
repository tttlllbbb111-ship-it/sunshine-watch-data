"""python -m tracker <init|scrape|stats>. No AI, no network services other than the public civic sources."""
import argparse, json, logging, sys
from datetime import date, datetime, timedelta
from pathlib import Path

from . import config, db, members
from .extract import pipeline as extract_pipeline
from .extract.providers import get_provider
from .budget import pipeline as budget_pipeline
from .http import Polite
from .scrapers import budgetbooks, civicclerk, legistar, opengov

SOURCES = ["civicclerk", "legistar", "opengov", "budgetbooks"]


def cmd_scrape(a):
    con = db.connect(Path(a.db) if a.db else None)
    data_dir = config.data_dir() if not a.data_dir else Path(a.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    since = date.fromisoformat(a.since) if a.since else date.today() - timedelta(days=config.DEFAULT_BACKFILL_DAYS)
    if not a.all and not a.source:
        print("specify --all or --source", file=sys.stderr)
        return 2
    srcs = SOURCES if a.all else [s for s in (a.source or "").split(",") if s]
    jurs = a.jurisdiction.split(",") if a.jurisdiction else ["escambia", "pensacola"]
    opts = {"packets": a.packets, "attachments": a.attachments, "max_meetings": a.max_meetings, "full": a.full,
            "budget_min_fy": a.budget_min_fy, "max_budget_mb": a.max_budget_mb}
    http = Polite(a.delay)
    exit_code = 0
    for s in srcs:
        if s not in SOURCES:
            print(f"unknown source {s}", file=sys.stderr)
            return 2
        run_ = db.Run(con, s, {"since": since.isoformat(), "jurisdictions": jurs, **opts})
        before = dict(http.stats)
        try:
            if s == "civicclerk":
                civicclerk.run(con, http, run_, jurs, since, opts, data_dir)
            elif s == "legistar":
                if "pensacola" in jurs:
                    legistar.run(con, http, run_, since, opts, data_dir)
            elif s == "opengov":
                opengov.run(con, http, run_, jurs, opts, data_dir)
            elif s == "budgetbooks":
                if "escambia" in jurs:
                    budgetbooks.run(con, http, run_, opts, data_dir)
                if "pensacola" in jurs:
                    budgetbooks.run_pensacola(con, http, run_, opts, data_dir)
        except Exception as e:  # keep going with other sources
            run_.error(f"{s} fatal", e)
        run_.counts["http_requests"] = http.stats["requests"] - before["requests"]
        run_.counts["http_mb"] = round((http.stats["bytes"] - before["bytes"]) / 1e6, 1)
        status = run_.finish()
        print(f"[{s}] {status} {json.dumps(run_.counts)} errors={len(run_.errors)}")
        if status == "failed":
            exit_code = 1
    members.seed_members(con)
    members.observed_terms(con)
    return exit_code


def cmd_extract(a):
    """Minutes text already in the DB -> structured per-member votes. Idempotent; safe to run after every scrape."""
    con = db.connect(Path(a.db) if a.db else None)
    jurs = a.jurisdiction.split(",") if a.jurisdiction else ["escambia", "pensacola"]
    provider = get_provider(a.llm)
    if a.llm not in ("none", None) and provider is None:
        print(f"[extract] --llm {a.llm}: no provider available (GEMINI_API_KEY unset / Ollama not running); "
              "unresolved passages stay needs_review", file=sys.stderr)
    run_ = db.Run(con, "extract", {"since": a.since, "jurisdictions": jurs, "llm": provider.name if provider else "none"})
    try:
        extract_pipeline.run(con, jurs, a.since, provider, run_)
    except Exception as e:
        run_.error("extract fatal", e)
    status = run_.finish()
    print(f"[extract] {status} {json.dumps(run_.counts)} errors={len(run_.errors)}")
    if a.report:
        print(json.dumps(extract_pipeline.summary(con), indent=1))
    return 1 if status == "failed" else 0


def cmd_budget(a):
    """OpenGov lines -> normalised entries; budget-book PDFs -> figures; cross-check; year-over-year arithmetic. Idempotent."""
    con = db.connect(Path(a.db) if a.db else None)
    run_ = db.Run(con, "budget", {})
    try:
        budget_pipeline.run(con, run_, data_dir=Path(a.data_dir) if a.data_dir else None)
    except Exception as e:
        run_.error("budget fatal", e)
    status = run_.finish()
    print(f"[budget] {status} {json.dumps(run_.counts)} errors={len(run_.errors)}")
    if a.report:
        print(json.dumps(budget_pipeline.summary(con)))
    return 1 if status == "failed" else 0


def cmd_init(a):
    con = db.connect(Path(a.db) if a.db else None)
    members.seed_members(con)
    print("initialised", Path(a.db) if a.db else config.data_dir() / "civic.db")


def cmd_stats(a):
    con = db.connect(Path(a.db) if a.db else None)
    q = lambda s: con.execute(s).fetchall()
    for t in ["bodies", "members", "member_terms", "meetings", "agenda_items", "documents", "votes", "member_votes",
              "budget_lines", "owner_flags", "scrape_runs"]:
        print(f"{t:14s}", q(f"SELECT count(*) FROM {t}")[0][0])
    print("\nmeetings by jurisdiction/source:")
    for r in q("SELECT jurisdiction, source_system, count(*) n, min(meeting_date) a, max(meeting_date) b FROM meetings GROUP BY 1,2"):
        print("  ", tuple(r))
    print("last runs:")
    for r in q("SELECT source, started_at, status, counts_json FROM scrape_runs ORDER BY id DESC LIMIT 8"):
        print("  ", tuple(r))


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m tracker")
    p.add_argument("--db", help="SQLite path (default data/civic.db)")
    p.add_argument("--data-dir", help="data directory (default ./data or $CIVIC_DATA_DIR)")
    p.add_argument("-v", "--verbose", action="store_true")
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("scrape")
    s.add_argument("--all", action="store_true")
    s.add_argument("--source", help="comma list: " + ",".join(SOURCES))
    s.add_argument("--jurisdiction", help="escambia,pensacola (default both)")
    s.add_argument("--since", help="YYYY-MM-DD (default: 3 years back)")
    s.add_argument("--max-meetings", type=int)
    s.add_argument("--packets", action="store_true", help="also download (huge) agenda packet PDFs")
    s.add_argument("--attachments", action="store_true", help="also download item attachment PDFs")
    s.add_argument("--full", action="store_true", help="re-pull OpenGov datasets even if unchanged")
    s.add_argument("--budget-min-fy", type=int, default=2024)
    s.add_argument("--max-budget-mb", type=int, default=250, help="size cap per budget-book PDF")
    s.add_argument("--delay", type=float, help="seconds between requests per host")
    s.set_defaults(fn=cmd_scrape)
    e = sp.add_parser("extract", help="extract per-member votes from minutes already in the DB")
    e.add_argument("--since", help="YYYY-MM-DD: only (re)process meetings on/after this date")
    e.add_argument("--jurisdiction", help="escambia,pensacola (default both)")
    e.add_argument("--llm", default="none", choices=["none", "auto", "gemini", "ollama"],
                   help="fallback for unresolved passages only; default none (they stay needs_review)")
    e.add_argument("--report", action="store_true", help="print status / agreement summary")
    e.set_defaults(fn=cmd_extract)
    b = sp.add_parser("budget", help="budget facts: normalise OpenGov, parse budget books, cross-check, year-over-year")
    b.add_argument("--report", action="store_true", help="print coverage / cross-check summary")
    b.set_defaults(fn=cmd_budget)
    sp.add_parser("init").set_defaults(fn=cmd_init)
    sp.add_parser("stats").set_defaults(fn=cmd_stats)
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if not a.data_dir and a.db:
        pass
    if a.data_dir:
        import os
        os.environ["CIVIC_DATA_DIR"] = a.data_dir
    sys.exit(a.fn(a) or 0)


if __name__ == "__main__":
    main()
