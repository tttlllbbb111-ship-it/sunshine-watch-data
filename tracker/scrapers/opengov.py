"""OpenGov transparency portal -> budget_lines.

Endpoints (undocumented; the public portal's own JSON API, anonymous, found in its JS bundle):
  GET  /api/v1/reports/{id}                      report metadata + datasets (budget/actual per fiscal year)
  POST /api/transparency/v1/package/{coa_id}     chart-of-accounts node tree
  POST /api/transparency/v1/select/{coa_id}      aggregated amounts per node and dataset (values are cents)
Public report ids are read from the portal's own page. Only datasets not yet stored are pulled each run."""
import json, logging, re

from .. import config
from ..db import upsert
from ..util import content_hash, now_iso, sha256_bytes, write_gz_json

log = logging.getLogger("tracker.opengov")
ACCOUNTS = {"revenues": "revenue", "expenses": "expense"}


def version_of(ds):
    name = (ds.get("name") or "").lower()
    if ds.get("data_set_type") == "actual":
        return "actual"
    if "proposed" in name:
        return "proposed"
    if "adopted" in name:
        return "adopted"
    return ds.get("data_set_type") or "budget"


def public_reports(http, base):
    html = http.get(f"{base}/transparency").text
    m = re.search(r"gon\s*=\s*(\{.*?\});\s*\n", html, re.S)
    gon = json.loads(m.group(1))
    return gon["entity"], [r for r in gon.get("reports", []) if r.get("visibility") == "public"]


def select(http, base, coa, pk, rep, datasets, breakdown, acct, expanded):
    checked = [k for k in pk["trees"] if k not in ("assets", "liabilities")]
    body = {"data_sets": datasets, "coa_mask_id": rep["coa_mask_id"], "cache_key": pk["cache_key"],
            "breakdown": breakdown,
            "visible_accounts": [{"id": "revenues", "active": True if acct == "revenues" else None},
                                 {"id": "expenses", "active": True if acct == "expenses" else None}],
            "time_period": {"start": "earliest", "end": "latest"}, "mask": None, "serve_old": True,
            "state_scale": False, "ungroup": None, "selection": None, "checked_nodes": checked,
            "expanded_nodes": expanded, "api": None}
    return http.post_json(f"{base}/api/transparency/v1/select/{coa}", body)


def run(con, http, run_, jurisdictions, opts, data_dir):
    for jur in jurisdictions:
        sub = config.OPENGOV[jur]["subdomain"]
        base = f"https://{sub}.opengov.com"
        try:
            entity, reports = public_reports(http, base)
        except Exception as e:
            run_.error(f"{jur} opengov report list", e)
            continue
        done_ds = {r[0] for r in con.execute(
            "SELECT DISTINCT substr(source_ref, 9, 36) FROM budget_lines WHERE jurisdiction=?", (jur,))}
        seen_ds = set()
        min_fy = opts.get("budget_min_fy", 2024)
        reports = [r for r in reports if "chart use only" not in r["name"].lower() and "for chart" not in r["name"].lower()]
        for rep_meta in sorted(reports, key=lambda r: -r["id"]):
            try:
                rep = http.get_json(f"{base}/api/v1/reports/{rep_meta['id']}")
                dsets = {d["id"]: d for d in rep.get("data_sets", [])}
                # pull a dataset once per run, and only if new or the source says it changed since the stored copy
                todo = [d for i, d in dsets.items() if (d.get("fiscal_year") or 0) >= min_fy and i not in seen_ds and
                        (i not in done_ds or opts.get("full") or _changed(con, jur, d))]
                seen_ds.update(dsets)
                if not todo:
                    run_.count(f"{jur}_opengov_reports_unchanged")
                    continue
                ids = [d["id"] for d in todo]
                coa = rep["coa_id"]
                pk = http.post_json(f"{base}/api/transparency/v1/package/{coa}",
                                    {"coa_mask_id": rep["coa_mask_id"], "data_sets": ids, "mask": None, "serve_old": True,
                                     "state_scale": False, "ungroup": None, "api": None})
                nodes = pk["nodes"]
                write_gz_json(data_dir / f"raw/opengov/{sub}_report_{rep['id']}_meta.json.gz",
                              {"report": rep, "tree_names": {k: v.get("name") for k, v in pk["trees"].items()}})
                trees = {v["name"]: k for k, v in pk["trees"].items() if not v.get("isAccountTypeTree")}
                plan = []
                for bname, tname in (("Departments", "Departments"), ("Funds", "Funds")):
                    if tname in trees:
                        plan.append((bname, trees[tname], None))
                plan.append(("Expense/Revenue Category", "types", "types"))
                ts = now_iso()
                n_rows = 0
                for acct, acct_type in ACCOUNTS.items():
                    for bname, bid, special in plan:
                        if special == "types":
                            exp = [n["id"] for n in nodes.values() if n["tree_id"] == acct and n.get("children")]
                        else:
                            exp = [n["id"] for n in nodes.values() if n["tree_id"] == bid and n.get("children")]
                        r = select(http, base, coa, pk, rep, ids, bid, acct, exp)
                        write_gz_json(data_dir / f"raw/opengov/{sub}_select_{rep['id']}_{acct}_{bname.replace('/', '_').replace(' ', '')}.json.gz", r)
                        pairs = {}
                        for nid, byds in (r["amounts"].get(acct) or {}).items():
                            pairs[nid] = byds
                        for parent, kids in (r.get("subamounts") or {}).items():
                            for nid, byds in kids.items():
                                pairs.setdefault(nid, byds)
                        level_names = (pk["trees"].get(bid) or pk["trees"].get(acct) or {}).get("categories") or []
                        for nid, byds in pairs.items():
                            nd = nodes.get(nid)
                            if not nd:
                                continue
                            if nd["tree_id"] not in (bid, acct):
                                continue
                            chain, cur = [], nd
                            while cur:
                                chain.append(cur)
                                cur = nodes.get(cur["parent_id"]) if cur.get("parent_id") else None
                            chain.reverse()
                            path = " > ".join(c["name"] for c in chain)
                            for dsid, amt in byds.items():
                                d = dsets.get(dsid)
                                if d is None or dsid not in ids or amt is None:
                                    continue
                                ref = f"dataset:{dsid} node:{nid}"
                                url = f"{base}/transparency#/{rep['id']}/accountType={acct}&breakdown={bid}&embed=n"
                                vals = {"fiscal_year": d["fiscal_year"], "version": version_of(d), "dataset_name": d.get("name") or d.get("description"),
                                        "level": nd["depth"], "level_name": level_names[nd["depth"]] if nd["depth"] < len(level_names) else None,
                                        "path": path, "fund": chain[-1]["name"] if bname == "Funds" and nd["depth"] == 1 else None,
                                        "department": chain[0]["name"] if bname == "Departments" else None,
                                        "line_name": nd["name"], "account_codes": json.dumps(nd.get("account_codes") or []),
                                        "amount_cents": int(amt), "source_url": url, "data_updated_at": d.get("data_updated_at"),
                                        "retrieved_at": ts,
                                        "content_hash": sha256_bytes(f"{path}|{dsid}|{acct}|{int(amt)}".encode())}
                                _, st = upsert(con, "budget_lines", {"jurisdiction": jur, "source_system": "opengov",
                                                                    "breakdown": bname, "account_type": acct_type,
                                                                    "source_ref": ref}, {**vals})
                                run_.count(f"{jur}_budget_lines_{st}")
                                n_rows += 1
                con.commit()
                log.info("%s report %s: %s rows", jur, rep["id"], n_rows)
            except Exception as e:
                con.rollback()
                run_.error(f"{jur} opengov report {rep_meta['id']}", e)


def _changed(con, jur, d):
    r = con.execute("SELECT max(data_updated_at) m FROM budget_lines WHERE jurisdiction=? AND source_ref LIKE ?",
                    (jur, f"dataset:{d['id']}%")).fetchone()
    return (r["m"] or "") != (d.get("data_updated_at") or "")
