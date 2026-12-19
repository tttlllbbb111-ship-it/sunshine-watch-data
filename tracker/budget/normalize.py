"""budget_lines (OpenGov) -> budget_entries: one consistent hierarchy, fiscal year and stage. Pure re-keying, no arithmetic."""
from ..db import upsert
from ..util import now_iso, sha256_bytes

TREES = {"Departments": "departments", "Funds": "funds", "Expense/Revenue Category": "categories"}
FUND_DIMS = {"Fund Category": "fund_category", "Fund Type": "fund_type", "Funds": "fund"}


def stage_of(version: str, dataset_name: str) -> str:
    n = (dataset_name or "").lower()
    for w in ("adopted", "proposed", "actual"):
        if w in n:
            return w
    return "budget_unlabeled" if (version == "budget") else version


def run(con, run_=None, min_fy=2024):
    ts = now_iso()
    cnt = (lambda k, n=1: run_.count(k, n)) if run_ else (lambda *_: None)
    # one dataset per (jurisdiction, fiscal year, stage): the most recently updated; 'budget_unlabeled' keeps all datasets
    rows = con.execute("""SELECT jurisdiction, fiscal_year, version, dataset_name, substr(source_ref, 9, 36) ds,
                                 MAX(data_updated_at) upd FROM budget_lines WHERE fiscal_year>=? GROUP BY 1,2,3,4,5""", (min_fy,)).fetchall()
    best = {}
    for r in rows:
        st = stage_of(r["version"], r["dataset_name"])
        k = (r["jurisdiction"], r["fiscal_year"], st)
        if st == "budget_unlabeled":
            best.setdefault(k, []).append((r["ds"], r["dataset_name"]))
        elif k not in best or (r["upd"] or "") > best[k][1]:
            best[k] = ((r["ds"], r["dataset_name"]), r["upd"] or "")
    chosen = {}
    for (j, fy, st), v in best.items():
        for ds, name in (v if st == "budget_unlabeled" else [v[0]]):
            chosen[(j, fy, ds)] = (st, name)
    level_names = {}
    for r in con.execute("SELECT DISTINCT jurisdiction, breakdown, level, level_name FROM budget_lines"):
        level_names[(r["jurisdiction"], r["breakdown"], r["level"])] = r["level_name"]
    keep_ids = set()
    for r in con.execute("SELECT * FROM budget_lines WHERE fiscal_year>=?", (min_fy,)):
        ds = r["source_ref"][8:44]
        c = chosen.get((r["jurisdiction"], r["fiscal_year"], ds))
        if not c:
            continue
        stage, stage_src = c
        tree = TREES.get(r["breakdown"], r["breakdown"].lower())
        parts = r["path"].split(" > ")
        d = {k: None for k in ("department", "division", "program", "unit", "fund_category", "fund_type", "fund")}
        if tree == "departments":
            for i, p in enumerate(parts[:4]):
                d[("department", "division", "program", "unit")[i]] = p if i < 3 else parts[-1] if len(parts) > 3 else None
            if len(parts) > 3:
                d["unit"] = parts[-1]
        elif tree == "funds":
            for i, p in enumerate(parts):
                dim = FUND_DIMS.get(level_names.get((r["jurisdiction"], r["breakdown"], i)))
                if dim:
                    d[dim] = p
        vals = {"budget_line_id": r["id"], "jurisdiction": r["jurisdiction"], "fiscal_year": r["fiscal_year"], "stage": stage,
                "stage_source": stage_src, "account_type": r["account_type"], "tree": tree, "node_level": r["level"],
                "node_level_name": r["level_name"], "name": r["line_name"], "path": r["path"], **d,
                "amount_cents": r["amount_cents"], "dataset_id": ds, "source_url": r["source_url"],
                "source_ref": r["source_ref"], "retrieved_at": r["retrieved_at"]}
        vals["content_hash"] = sha256_bytes("|".join(str(vals[k]) for k in sorted(vals) if k != "retrieved_at").encode())
        key = {"budget_line_id": r["id"]}
        vals_wo = {k: v for k, v in vals.items() if k != "budget_line_id"}
        _, s = upsert(con, "budget_entries", key, vals_wo)
        cnt(f"entries_{s}")
        keep_ids.add(r["id"])
    # entries whose dataset is no longer the chosen one
    stale = [x[0] for x in con.execute("SELECT id, budget_line_id FROM budget_entries") if x[1] not in keep_ids]
    for i in stale:
        con.execute("DELETE FROM budget_entries WHERE id=?", (i,))
    cnt("entries_removed", len(stale))
    con.commit()
