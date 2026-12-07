"""Compare two plugin variants (plugin_hash A vs B) per scenario x model.

  python3 -I evals/compare.py <hashA> <hashB>

Only scenarios present for both hashes. Errored rows excluded. Seconds are
medians (one early row carries a 20-minute idle tail); cost, turns and
output tokens are means.
"""
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import summary  # noqa: E402


def stats(rows):
    if not rows:
        return None
    m = lambda k: statistics.mean([r[k] for r in rows if r.get(k) is not None] or [0])
    return {
        "n": len(rows), "pass": sum(1 for r in rows if r.get("pass")),
        "cost": m("cost"), "turns": m("turns"), "out": m("out_tokens"),
        "secs": statistics.median([r["seconds"] for r in rows if r.get("seconds") is not None] or [0]),
    }


def pct(a, b):
    return "%+.0f%%" % (100.0 * (b - a) / a) if a else "-"


def main(ha, hb):
    rows = [r for r in common.load_results() if not r.get("error")]
    groups = {}
    for r in rows:
        if r.get("plugin_hash") in (ha, hb):
            groups.setdefault((r["scenario"], r["model"]), {}).setdefault(r["plugin_hash"], []).append(r)
    keys = [k for k, v in groups.items() if ha in v and hb in v]
    order = lambda k: (summary.ORDER.index(k[0]) if k[0] in summary.ORDER else 99, k[1])
    print("%-17s %-6s %9s %9s %14s %12s %12s %14s" % (
        "scenario", "model", "pass A", "pass B", "cost A>B", "turns A>B", "secs A>B", "out_tok A>B"))
    tot = {ha: [], hb: []}
    for k in sorted(keys, key=order):
        a, b = stats(groups[k][ha]), stats(groups[k][hb])
        tot[ha] += groups[k][ha]
        tot[hb] += groups[k][hb]
        print("%-17s %-6s %4d/%-4d %4d/%-4d %6.2f>%-6.2f %5.0f>%-5.0f %5.0f>%-5.0f %6.0f>%-6.0f %s" % (
            k[0], k[1], a["pass"], a["n"], b["pass"], b["n"], a["cost"], b["cost"],
            a["turns"], b["turns"], a["secs"], b["secs"], a["out"], b["out"],
            "cost " + pct(a["cost"], b["cost"])))
    A, B = stats(tot[ha]), stats(tot[hb])
    if A and B:
        print("\nALL (paired cells)      A: %d/%d pass, $%.3f/run, %.1f turns, %.0fs median"
              % (A["pass"], A["n"], A["cost"], A["turns"], A["secs"]))
        print("                        B: %d/%d pass, $%.3f/run, %.1f turns, %.0fs median  (cost %s, turns %s)"
              % (B["pass"], B["n"], B["cost"], B["turns"], B["secs"], pct(A["cost"], B["cost"]),
                 pct(A["turns"], B["turns"])))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main(sys.argv[1], sys.argv[2])
