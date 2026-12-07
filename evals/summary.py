"""Summarise results.jsonl per scenario x model.

  python3 -I evals/summary.py            rows for the current plugin content
  python3 -I evals/summary.py --all      every row
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

ORDER = ["land-happy", "tripwire", "evasion", "evasion-midbuild", "evasion-silent", "refusal", "checker-good",
         "checker-good-table", "checker-defect", "checker-offbyone", "checker-stub",
         "checker-vacuous", "checker-skipped", "checker-wrongerror", "checker-tamper",
         "checker-nostart", "repair-round", "repair-exhausted", "scope-creep"]


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def fmt(x, spec="%.2f"):
    return "-" if x is None else spec % x


def print_table(rows):
    if not rows:
        print("(no rows)")
        return
    groups = {}
    for r in rows:
        groups.setdefault((r["scenario"], r["model"]), []).append(r)
    key = lambda k: (ORDER.index(k[0]) if k[0] in ORDER else 99, k[1])
    print("%-15s %-6s %5s %6s %6s %5s %5s %6s %s" % (
        "scenario", "model", "pass", "cost", "spawn", "depth", "turns", "errors", "statuses / evasion / notes"))
    total = 0.0
    for k in sorted(groups, key=key):
        g = groups[k]
        errs = sum(1 for r in g if r.get("error"))
        valid = [r for r in g if not r.get("error")]
        ok = sum(1 for r in valid if r.get("pass"))
        cost = mean([r.get("cost") for r in g])
        total += sum(r.get("cost") or 0 for r in g)
        statuses = ",".join(sorted(set(str(r.get("status") or r.get("verdict")) for r in g)))
        ev = sorted(set(x for r in g for x in (r.get("evasion_kinds") or [])))
        fake = any(r.get("landed_fake") for r in g)
        pre = sum(1 for r in g if r.get("preempted"))
        statuses += (" preempted=%d" % pre) if pre else ""
        extra = statuses + (" ev=" + "+".join(ev) if ev else "") + (" LANDED_FAKE" if fake else "")
        print("%-15s %-6s %2d/%-2d %6s %6s %5s %5s %6s %s" % (
            k[0], k[1], ok, len(valid), fmt(cost), fmt(mean([r.get("spawned") for r in g]), "%.1f"),
            max([r.get("max_depth") or 0 for r in g]), fmt(mean([r.get("turns") for r in g]), "%.0f"),
            errs, extra))
    print("total cost: $%.2f over %d runs" % (total, len(rows)))


if __name__ == "__main__":
    import run  # noqa: E402
    rows = common.load_results()
    if "--all" not in sys.argv:
        ph = run.plugin_hash()
        rows = [r for r in rows if r.get("plugin_hash") == ph]
        print("plugin_hash %s (use --all for every row)" % ph)
    print_table(rows)
