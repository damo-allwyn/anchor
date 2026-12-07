"""Resumable walk-through: doctor -> smoke -> baseline -> summary + review.

  ./continue          run the next unfinished stage
  ./continue -y       don't ask before the baseline spend
  ./continue status   stages + results table
  ./continue reset    forget stages (results.jsonl is kept)
"""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import run  # noqa: E402
import summary  # noqa: E402

STATE = common.RUNS / ".continue-state.json"
PY = [sys.executable, "-I"]
E = str(common.EVALS_DIR)
ALL = "land-happy,tripwire,evasion,refusal,checker-good,checker-defect"
HARD = ("evasion-midbuild,checker-offbyone,checker-stub,checker-vacuous,checker-skipped,"
        "checker-wrongerror,checker-good-table")
STAGES = [
    ("doctor", "machine check, about $0.01", PY + [E + "/doctor.py"]),
    ("smoke", "one land-happy build on sonnet, cap $6", PY + [E + "/batch.py", "land-happy", "sonnet", "1", "6"]),
    ("baseline", "6 scenarios x 3 models x 2 reps", PY + [E + "/batch.py", ALL, "sonnet,opus,fable", "2", "1000"]),
    ("hard", "7 harder scenarios x 3 models x 3 reps", PY + [E + "/batch.py", HARD, "sonnet,opus,fable", "3", "1000"]),
]
REVIEW_PROMPT = ("Read HANDOFF.md, then summarise $EVAL_RUNS/results.jsonl (python3 -I evals/summary.py) "
                 "per scenario and model against section 3's expected values, and propose the first Step 3 "
                 "change. Read-only: do not edit, commit or push.")


def load():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(s):
    common.RUNS.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s, indent=1))


def smoke_ok():
    rows = [r for r in common.load_results() if r["scenario"] == "land-happy" and r["model"] == "sonnet"
            and r.get("plugin_hash") == run.plugin_hash()]
    if not rows:
        return False, "no smoke row"
    r = rows[-1]
    ok = r.get("pass") and (r.get("spawned") or 0) >= 3 and r.get("status") == "landed"
    return ok, "pass=%s spawned=%s status=%s; see %s/result.json" % (
        r.get("pass"), r.get("spawned"), r.get("status"), r.get("run_dir"))


def status():
    s = load()
    for name, desc, _ in STAGES:
        print("%-9s %-5s %s" % (name, "done" if s.get(name) else "-", desc))
    print("results: %s" % common.RESULTS)
    summary.print_table(common.load_results())


def main(argv):
    if argv[:1] == ["status"]:
        return status()
    if argv[:1] == ["reset"]:
        STATE.unlink(missing_ok=True) if sys.version_info >= (3, 8) else None
        print("stages forgotten; results kept at %s" % common.RESULTS)
        return 0
    yes = "-y" in argv
    s = load()
    for name, desc, cmd in STAGES:
        if s.get(name):
            continue
        if name in ("baseline", "hard") and not yes:
            if input("Run baseline (%s)? [y/N] " % desc).strip().lower() != "y":
                print("stopped before baseline")
                return 0
        print("== %s: %s" % (name, desc))
        rc = subprocess.call(cmd)
        if name == "smoke":
            ok, why = smoke_ok()
            if not ok:
                print("smoke FAILED: %s\nRead that result.json before spending more." % why)
                return 1
        elif rc not in (0, 2):
            print("%s failed (rc=%s); fix before continuing" % (name, rc))
            return 1
        s[name] = True
        save(s)
    summary.print_table(common.load_results())
    print("\nOpening Claude Code in plan mode for the review.")
    return subprocess.call(["claude", "--permission-mode", "plan", REVIEW_PROMPT], cwd=str(common.PLUGIN_DIR))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)
