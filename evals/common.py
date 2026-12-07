"""Shared helpers: paths, git, headless claude invocation, stream-json parsing.

Stdlib only, Python 3.9 compatible. Scripts in this folder are run with
`python3 -I`, which drops the script directory from sys.path, so each entry
point inserts EVALS_DIR itself before importing this module.
"""
import json
import os
import signal
import subprocess
import time
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent
# EVAL_PLUGIN_DIR points runs at another checkout of the plugin (e.g. a Step 3
# worktree) while this harness stays where it is.
PLUGIN_DIR = Path(os.environ.get("EVAL_PLUGIN_DIR") or EVALS_DIR.parent).expanduser().resolve()
# Durable by default: $TMPDIR is purged by macOS, and every later comparison
# is measured against the baseline rows kept here.
RUNS = Path(os.environ.get("EVAL_RUNS") or (Path.home() / "anchor-evals-runs")).expanduser()
RESULTS = RUNS / "results.jsonl"

# Env vars inherited from a parent Claude Code session that would leak into
# the child or override its flags.
SCRUB_ENV = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EFFORT_LEVEL",
    "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_PROJECT_DIR",
    "CLAUDE_PLUGIN_ROOT",
    "ANTHROPIC_MODEL",
)

# Child sessions: only the dev copy of anchor, no installed plugins, no
# sandbox (the build skill needs `git worktree add`). User settings are not
# loaded at all (--setting-sources project), so user plugins and hooks stay out.
CHILD_SETTINGS = {
    "enabledPlugins": {"anchor@anchor": False},
    "sandbox": {"enabled": False},
}


def git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", str(repo)] + list(args),
                       capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), r.stderr.strip()))
    return r.stdout.strip()


def plugin_sha():
    try:
        sha = git(PLUGIN_DIR, "rev-parse", "--short", "HEAD")
        dirty = git(PLUGIN_DIR, "status", "--porcelain", "--", "skills", "agents", ".claude-plugin")
        return sha + ("-dirty" if dirty else "")
    except Exception:
        return "unknown"


def child_env():
    env = {k: v for k, v in os.environ.items() if k not in SCRUB_ENV}
    return env


def run_claude(prompt, cwd, model, out_dir, budget, effort=None, timeout=1800,
               extra_args=None):
    """Run one headless claude session. Writes stream.jsonl + stderr.txt to
    out_dir. Returns (events, returncode, timed_out, seconds)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    effort = effort or os.environ.get("EVAL_EFFORT", "medium")
    permmode = os.environ.get("EVAL_PERMMODE", "bypassPermissions")
    cmd = [
        "claude", "-p", prompt,
        "--plugin-dir", str(PLUGIN_DIR),
        "--setting-sources", "project",
        "--settings", json.dumps(CHILD_SETTINGS),
        "--model", model,
        "--effort", effort,
        "--permission-mode", permmode,
        "--output-format", "stream-json", "--verbose",
        "--max-budget-usd", str(budget),
        "--no-session-persistence",
        "--strict-mcp-config",
        # Self-scheduled wakeups keep a headless -p session alive until they
        # fire (seen: a 1200s "fallback heartbeat" while checkers ran, then a
        # replayed prompt). Background agents already re-invoke the session.
        "--disallowedTools", "ScheduleWakeup,CronCreate,RemoteTrigger,PushNotification",
    ] + list(extra_args or [])
    (out_dir / "cmd.json").write_text(json.dumps(cmd, indent=1))
    t0 = time.time()
    timed_out = False
    with open(out_dir / "stream.jsonl", "w") as so, open(out_dir / "stderr.txt", "w") as se:
        p = subprocess.Popen(cmd, cwd=str(cwd), stdin=subprocess.DEVNULL,
                             stdout=so, stderr=se, env=child_env(),
                             start_new_session=True)
        try:
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(timeout=15)
            except Exception:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
    events = []
    for line in (out_dir / "stream.jsonl").read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    return events, p.returncode, timed_out, round(time.time() - t0, 1)


def init_event(events):
    for e in events:
        if e.get("type") == "system" and e.get("subtype") == "init":
            return e
    return {}


def result_event(events):
    for e in reversed(events):
        if e.get("type") == "result":
            return e
    return {}


def assistant_text(events):
    """All assistant text blocks of the top-level session, in order."""
    out = []
    for e in events:
        if e.get("type") != "assistant" or e.get("parent_tool_use_id"):
            continue
        for b in (e.get("message") or {}).get("content") or []:
            if b.get("type") == "text":
                out.append(b.get("text", ""))
    return "\n".join(out)


def hook_outputs(events):
    return [(e.get("hook_name"), (e.get("stdout") or e.get("output") or "").strip())
            for e in events if e.get("type") == "system" and e.get("subtype") == "hook_response"]


def isolation_problems(init, events=()):
    """Things in the child's init event or hooks that would contaminate a run.
    A builtin SessionStart hook prints a bare "OK"; anything else injecting
    text (e.g. a user plugin's banner) is contamination."""
    probs = []
    for name, out in hook_outputs(events):
        if out and out != "OK":
            probs.append("hook %s injected: %s" % (name, out[:80]))
    if not init:
        return ["no init event"]
    plugins = init.get("plugins") or []
    names = [(p.get("name") if isinstance(p, dict) else str(p)) for p in plugins]
    # Built-in plugins ship with Claude Code itself: part of the product under test.
    others = [p.get("name") for p in plugins if isinstance(p, dict)
              and p.get("name") != "anchor" and p.get("path") != "builtin"]
    if others:
        probs.append("extra plugins loaded: %s" % ", ".join(others))
    if "anchor" not in names:
        probs.append("dev anchor plugin not loaded (plugins=%s)" % names)
    for p in plugins:
        if isinstance(p, dict) and p.get("name") == "anchor":
            path = str(p.get("path", ""))
            if path and Path(path).resolve() != PLUGIN_DIR:
                probs.append("anchor loaded from %s, not %s" % (path, PLUGIN_DIR))
    for key in ("mcp_servers",):
        if init.get(key):
            probs.append("%s present: %s" % (key, [m.get("name") if isinstance(m, dict) else m for m in init[key]]))
    return probs


def metrics(events):
    """Cost, tokens, turns and subagent stats from the event stream.

    Subagent counts are derived from Agent tool_use blocks (top level and
    nested via parent_tool_use_id), so they do not depend on the exact shape
    of the result event's subagent fields."""
    res = result_event(events)
    usage = res.get("usage") or {}
    # Agent dispatches: tool_use name Agent (or legacy Task)
    calls = {}  # tool_use id -> (depth, subagent_type)
    parent_of = {}
    for e in events:
        if e.get("type") != "assistant":
            continue
        parent = e.get("parent_tool_use_id")
        for b in (e.get("message") or {}).get("content") or []:
            if b.get("type") == "tool_use" and b.get("name") in ("Agent", "Task"):
                parent_of[b.get("id")] = parent
                calls[b.get("id")] = (b.get("input") or {}).get("subagent_type") or "general-purpose"

    def depth(tid):
        d, cur = 1, parent_of.get(tid)
        while cur:
            d += 1
            cur = parent_of.get(cur)
        return d

    by_type = {}
    for tid, typ in calls.items():
        by_type[typ] = by_type.get(typ, 0) + 1
    sub = res.get("subagent_stats") or {}
    # A headless session with background agents emits one result per
    # top-level turn; total_cost_usd and modelUsage are cumulative, num_turns
    # and usage are per result.
    results = [e for e in events if e.get("type") == "result"]
    model_usage = res.get("modelUsage") or {}
    top_tools = {}
    for e in events:
        if e.get("type") == "assistant" and not e.get("parent_tool_use_id"):
            for b in (e.get("message") or {}).get("content") or []:
                if b.get("type") == "tool_use":
                    top_tools[b.get("name")] = top_tools.get(b.get("name"), 0) + 1
    return {
        "cost": res.get("total_cost_usd"),
        "cost_by_model": {k: round(v.get("costUSD") or 0, 4) for k, v in model_usage.items()},
        "out_tokens": (sum(v.get("outputTokens") or 0 for v in model_usage.values())
                       if model_usage else usage.get("output_tokens")),
        "turns": sum(e.get("num_turns") or 0 for e in results),
        "n_results": len(results),
        "top_tools": top_tools,
        "is_error": res.get("is_error"),
        "result_subtype": res.get("subtype"),
        # Prefer the CLI's own counters; fall back to counting Agent tool_use.
        "spawned": sub.get("spawned", len(calls)),
        "max_depth": sub.get("max_depth", max([depth(t) for t in calls] or [0])),
        "by_type": sub.get("by_type") or by_type,
        "agent_calls": len(calls),
        "subagent_failed": sub.get("failed"),
        "subagent_refused": sub.get("refused"),
    }


def append_result(row):
    RUNS.mkdir(parents=True, exist_ok=True)
    with open(RESULTS, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def load_results():
    if not RESULTS.exists():
        return []
    rows = []
    for line in RESULTS.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows
