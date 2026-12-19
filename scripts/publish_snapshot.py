#!/usr/bin/env python3
"""Export snapshot JSONs and safely merge into docs/ without clobbering valid shards on transient errors."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile


def load_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/civic.db")
    ap.add_argument("--docs", default="docs")
    args = ap.parse_args()

    os.makedirs(args.docs, exist_ok=True)
    prev_index_path = os.path.join(args.docs, "index.json")
    prev_by_id = {}
    if os.path.exists(prev_index_path):
        try:
            prev_idx = load_json(prev_index_path)
            for j in prev_idx.get("jurisdictions", []):
                prev_by_id[j["id"]] = j
        except Exception as e:
            print(f"[publish] warning: could not read previous index.json: {e}", file=sys.stderr)

    with tempfile.TemporaryDirectory(prefix="sw-snap-") as tmp:
        subprocess.check_call([sys.executable, "-m", "tracker.export.snapshot", "--db", args.db, "--out", tmp])
        new_idx = load_json(os.path.join(tmp, "index.json"))
        if new_idx.get("schema") != 1 or not new_idx.get("generated_at") or not new_idx.get("jurisdictions"):
            raise RuntimeError("Exported index.json failed basic schema validation")

        final_jurisdictions = []
        any_updated = False
        for j in new_idx["jurisdictions"]:
            jid = j["id"]
            counts = j.get("counts", {})
            prev_j = prev_by_id.get(jid)
            prev_counts = (prev_j or {}).get("counts", {})

            votes_ok = counts.get("votes", 0) > 0 and counts.get("votes", 0) >= prev_counts.get("votes", 0) * 0.5
            budget_total = counts.get("entries", 0) + counts.get("figures", 0)
            prev_budget_total = prev_counts.get("entries", 0) + prev_counts.get("figures", 0)
            budget_ok = budget_total > 0 and budget_total >= prev_budget_total * 0.5

            if votes_ok:
                shutil.copy2(os.path.join(tmp, f"{jid}.votes.json"), os.path.join(args.docs, f"{jid}.votes.json"))
                any_updated = True
            elif prev_j:
                print(f"[publish] preserving previous {jid}.votes.json (new votes={counts.get('votes', 0)} vs prev={prev_counts.get('votes', 0)})", file=sys.stderr)
                j["counts"]["members"] = prev_counts.get("members", counts.get("members", 0))
                j["counts"]["meetings"] = prev_counts.get("meetings", counts.get("meetings", 0))
                j["counts"]["votes"] = prev_counts.get("votes", counts.get("votes", 0))
                j["vote_range"] = prev_j.get("vote_range")
            else:
                raise RuntimeError(f"No valid votes shard for {jid} (count={counts.get('votes', 0)})")

            if budget_ok:
                shutil.copy2(os.path.join(tmp, f"{jid}.budget.json"), os.path.join(args.docs, f"{jid}.budget.json"))
                any_updated = True
            elif prev_j:
                print(f"[publish] preserving previous {jid}.budget.json (new budget={budget_total} vs prev={prev_budget_total})", file=sys.stderr)
                j["counts"]["entries"] = prev_counts.get("entries", counts.get("entries", 0))
                j["counts"]["figures"] = prev_counts.get("figures", counts.get("figures", 0))
                j["budget_years"] = prev_j.get("budget_years", j.get("budget_years", []))
            else:
                raise RuntimeError(f"No valid budget shard for {jid} (total={budget_total})")

            final_jurisdictions.append(j)

        if not any_updated and prev_by_id:
            print("[publish] no shards improved over existing docs/; keeping previous index.json")
            return

        new_idx["jurisdictions"] = final_jurisdictions
        with open(prev_index_path, "w", encoding="utf-8") as fh:
            json.dump(new_idx, fh, indent=1)
        print("[publish] updated docs/index.json:", json.dumps({j["id"]: j["counts"] for j in final_jurisdictions}))


if __name__ == "__main__":
    main()
