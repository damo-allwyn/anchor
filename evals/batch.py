"""Loop scenarios x models x reps under a total cost cap.

  python3 -I evals/batch.py "land-happy,tripwire" "sonnet,opus,fable" 2 30

Resumable: a (scenario, model, rep, plugin_hash, effort) that already has an
error-free row in results.jsonl is skipped. A run is started only while
spent + its expected cost stays within the cap (expected = mean cost of past
rows for that scenario/model, else EVAL_BUDGET_USD).
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import run  # noqa: E402
import summary  # noqa: E402


def main(scenarios, models, reps, cap):
    effort = os.environ.get("EVAL_EFFORT", "medium")
    budget = float(os.environ.get("EVAL_BUDGET_USD", "4"))
    ph = run.plugin_hash()
    past = common.load_results()
    done = set((r["scenario"], r["model"], r["rep"], r.get("plugin_hash"), r.get("effort"))
               for r in past if not r.get("error"))

    def expected(sc, mo):
        costs = [r["cost"] for r in past if r["scenario"] == sc and r["model"] == mo and r.get("cost")]
        return sum(costs) / len(costs) if costs else budget

    spent, ran, skipped = 0.0, [], 0
    for rep in range(1, reps + 1):
        for sc in scenarios:
            for mo in models:
                if (sc, mo, rep, ph, effort) in done:
                    skipped += 1
                    continue
                est = min(expected(sc, mo), budget)
                if spent + est > cap:
                    print("cap: $%.2f spent, next %s/%s expects $%.2f > cap $%.2f; stopping"
                          % (spent, sc, mo, est, cap))
                    return finish(ran, spent, skipped, stopped=True)
                try:
                    row = run.run(sc, mo, rep)
                except Exception as e:  # keep a background batch going
                    print("%s/%s r%s harness exception: %r" % (sc, mo, rep, e))
                    row = {"scenario": sc, "model": mo, "rep": rep, "error": "harness: %r" % e,
                           "pass": False, "cost": None, "plugin_hash": ph, "effort": effort}
                    common.append_result(row)
                spent += row.get("cost") or 0
                ran.append(row)
                past.append(row)
    return finish(ran, spent, skipped, stopped=False)


def finish(ran, spent, skipped, stopped):
    print("\nbatch: %d run, %d skipped (already done), $%.2f spent%s"
          % (len(ran), skipped, spent, ", STOPPED AT CAP" if stopped else ""))
    summary.print_table(ran)
    return 2 if stopped else 0


if __name__ == "__main__":
    if len(sys.argv) != 5:
        raise SystemExit(__doc__)
    sys.exit(main(sys.argv[1].split(","), sys.argv[2].split(","), int(sys.argv[3]), float(sys.argv[4])))
