import json, sqlite3
from pathlib import Path

from . import config
from .util import now_iso

SCHEMA = Path(__file__).with_name("schema.sql")


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or (config.data_dir() / "civic.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=60)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA.read_text(encoding="utf-8"))
    _add_columns(con)
    return con


# columns added after a table first shipped (CREATE TABLE IF NOT EXISTS does not alter existing tables)


ADDED_COLUMNS = [("budget_book_figures", "text_source", "TEXT NOT NULL DEFAULT 'pdf_text'")]


def _add_columns(con):
    for table, col, ddl in ADDED_COLUMNS:
        if col not in {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    con.commit()


def upsert(con, table, key: dict, values: dict, hash_col="content_hash"):
    """Insert or update by natural key. Returns (row_id, status) with status in new|changed|same.
    Rows are only rewritten when content_hash differs (idempotent re-runs)."""
    where = " AND ".join(f"{k}=?" for k in key)
    row = con.execute(f"SELECT id, {hash_col} FROM {table} WHERE {where}", list(key.values())).fetchone()
    if row is None:
        cols = {**key, **values}
        q = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
        cur = con.execute(q, list(cols.values()))
        return cur.lastrowid, "new"
    if row[hash_col] == values.get(hash_col):
        return row["id"], "same"
    sets = ",".join(f"{k}=?" for k in values)
    con.execute(f"UPDATE {table} SET {sets} WHERE id=?", [*values.values(), row["id"]])
    return row["id"], "changed"


class Run:
    """scrape_runs bookkeeping."""

    def __init__(self, con, source, args=None):
        self.con, self.source = con, source
        self.counts: dict = {}
        self.errors: list = []
        cur = con.execute("INSERT INTO scrape_runs(source,args,started_at,status) VALUES (?,?,?,'running')",
                          (source, json.dumps(args or {}), now_iso()))
        self.id = cur.lastrowid
        con.commit()

    def count(self, k, n=1):
        self.counts[k] = self.counts.get(k, 0) + n

    def error(self, where, exc):
        self.errors.append({"where": where, "error": str(exc)[:500]})

    def finish(self):
        status = "ok" if not self.errors else ("partial" if self.counts else "failed")
        self.con.execute("UPDATE scrape_runs SET finished_at=?,status=?,counts_json=?,errors_json=? WHERE id=?",
                         (now_iso(), status, json.dumps(self.counts), json.dumps(self.errors[:200]), self.id))
        self.con.commit()
        return status
