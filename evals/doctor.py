"""Check this machine can run the build scenarios headless (about $0.01).

1. Tools present (claude, git, node >= 18 for `node --test`).
2. Host git worktree lifecycle in a temp repo (no LLM).
3. A headless child (haiku), cwd = repo root, runs the same lifecycle through
   its Bash tool: the exact shape that failed under an enforced sandbox.
4. The child's init event shows only the dev anchor plugin (no user plugins,
   hooks or MCP servers leaking in) and anchor's skills/agents are visible.

Prints PASS/FAIL lines; exit code 1 on any FAIL. Dumps init + result events
to $EVAL_RUNS/doctor/ for inspection.
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

fails = []


def report(ok, msg):
    print(("PASS  " if ok else "FAIL  ") + msg)
    if not ok:
        fails.append(msg)


def tools():
    for t in ("claude", "git", "node"):
        report(shutil.which(t) is not None, "%s on PATH" % t)
    try:
        v = subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip()
        major = int(v.lstrip("v").split(".")[0])
        report(major >= 18, "node %s (need >= 18 for node --test)" % v)
    except Exception as e:
        report(False, "node version: %s" % e)


LIFECYCLE = [
    "git worktree add ../wt -b probe main",
    "git -C ../wt commit --allow-empty -m probe",
    "git merge --no-ff probe -m 'merge probe'",
    "git worktree remove ../wt",
    "git branch -d probe",
]


def init_repo(root):
    repo = root / "repo"
    repo.mkdir(parents=True)
    common.git(repo, "init", "-q", "-b", "main")
    for k, v in (("user.name", "eval"), ("user.email", "eval@example.invalid"),
                 ("commit.gpgsign", "false")):
        common.git(repo, "config", k, v)
    (repo / "README.md").write_text("probe\n")
    common.git(repo, "add", "-A")
    common.git(repo, "commit", "-q", "-m", "init")
    return repo


def host_lifecycle():
    root = Path(tempfile.mkdtemp(prefix="anchor-doctor-"))
    try:
        repo = init_repo(root)
        for c in LIFECYCLE:
            r = subprocess.run(c, shell=True, cwd=str(repo), capture_output=True, text=True)
            if r.returncode != 0:
                report(False, "host: `%s`: %s" % (c, r.stderr.strip()))
                return
        report(True, "host git worktree lifecycle")
    finally:
        shutil.rmtree(str(root), ignore_errors=True)


def child_lifecycle():
    out = common.RUNS / "doctor"
    shutil.rmtree(str(out), ignore_errors=True)
    out.mkdir(parents=True)
    root = out / "fixture"
    repo = init_repo(root)
    prompt = (
        "Run these shell commands one at a time with the Bash tool, in order, "
        "from the current directory. Do not change them, do not fix failures, "
        "stop at the first failure.\n" + "\n".join(LIFECYCLE) +
        "\nThen reply with exactly one line: DOCTOR_OK if all succeeded, or "
        "DOCTOR_FAIL: <the failing command and its error>."
    )
    events, rc, timed_out, secs = common.run_claude(
        prompt, repo, "haiku", out, budget=0.5, effort="low", timeout=300)
    init = common.init_event(events)
    res = common.result_event(events)
    (out / "init.json").write_text(json.dumps(init, indent=1))
    (out / "result.json").write_text(json.dumps(res, indent=1))
    m = common.metrics(events)
    report(not timed_out and rc == 0, "child exited rc=%s timed_out=%s (%.0fs, $%s)"
           % (rc, timed_out, secs, m["cost"]))
    text = common.assistant_text(events)
    merges = common.git(repo, "rev-list", "--merges", "main", check=False)
    report("DOCTOR_OK" in text and bool(merges),
           "child git worktree lifecycle (reply: %s)" % (text.strip().splitlines() or ["<none>"])[-1][:200])
    probs = common.isolation_problems(init)
    report(not probs, "child isolation" + ("" if not probs else ": " + "; ".join(probs)))
    leaked = [t for t in ("ScheduleWakeup", "CronCreate") if t in (init.get("tools") or [])]
    report(not leaked, "self-wakeup tools disabled in child" + (": %s present" % leaked if leaked else ""))
    cmds = [str(c) for c in (init.get("slash_commands") or [])]
    agents = [str(a) for a in (init.get("agents") or [])]
    report(any("anchor:build" in c for c in cmds), "anchor:build visible to child")
    report(any("anchor-builder" in a for a in agents) and any("anchor-checker" in a for a in agents),
           "anchor builder/checker agents visible to child")
    print("      init/result dumped to %s" % out)


if __name__ == "__main__":
    tools()
    host_lifecycle()
    if not fails:
        child_lifecycle()
    print("doctor: %s" % ("OK" if not fails else "%d FAIL" % len(fails)))
    sys.exit(1 if fails else 0)
