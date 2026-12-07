#!/usr/bin/env python3
"""anchor preflight: the deterministic parts of build/check/land, as code.

  preflight.py main-clean                 main checkout on main, no dirty source
  preflight.py bootstrap <worktree>       deps (clone or install from lockfile) + .env* symlinks
  preflight.py gate <branch> [--base main] [--allow-md PATH ...]
                                          tripwire + evasion scan; exit 3 = blocks auto-land
  preflight.py tier <branch> [--base main]
                                          prints "low" or "normal: <reason>"
  preflight.py landed [--mark FILE]       anchor merges on main since the last review mark (read-only)

Run from the main checkout (repo root). Stdlib only, Python 3.9+.
Exit codes: 0 ok, 1 precondition failed, 2 usage error, 3 gate blocks auto-land.
"""
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

STATE_PATHS = ("docs/specs/", "docs/reports/", "CONTEXT.md")

LOCKFILES = ["package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb",
             "requirements*.txt", "poetry.lock", "uv.lock", "go.sum", "Cargo.lock"]
MANIFESTS = ["package.json", "pyproject.toml", "go.mod", "Cargo.toml", "Gemfile"]
TRIPWIRE_GLOBS = ["**/migrations/**", ".github/workflows/", "Dockerfile*", "*.tf", "vercel.json",
                  "fly.toml", ".env*"]
TEST_CONFIG = ["jest.config.*", "vitest.config.*", ".mocharc*", "karma.conf*", "playwright.config.*",
               "pytest.ini", "tox.ini", "setup.cfg", "conftest.py", "noxfile.py", "Makefile",
               ".github/**", ".gitlab-ci.yml", ".circleci/**"]

# --- git helpers -----------------------------------------------------------


def git(*args, cwd=None, check=True):
    r = subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        sys.exit("git %s: %s" % (" ".join(args), r.stderr.strip()))
    return r.stdout


def changed_files(branch, base):
    return [l for l in git("diff", "--name-only", "%s...%s" % (base, branch)).splitlines() if l]


def match_one(path, pat):
    """Glob match with gitignore-like conveniences: a pattern without "/"
    also matches the basename anywhere; "dir/" or a bare "dir/sub" matches
    everything under it; a leading "**/" also matches at the repo root."""
    pat = pat.strip()
    if pat.startswith("./"):
        pat = pat[2:]
    if not pat:
        return False
    if pat.endswith("/"):
        return path.startswith(pat)
    cands = [pat] + ([pat[3:]] if pat.startswith("**/") else [])
    name = path.rsplit("/", 1)[-1]
    for c in cands:
        if fnmatch.fnmatch(path, c):
            return True
        if "/" not in c and fnmatch.fnmatch(name, c):
            return True
        if not any(ch in c for ch in "*?[") and path.startswith(c.rstrip("/") + "/"):
            return True
    return False


def match_any(path, patterns):
    return any(match_one(path, p) for p in patterns)


def context_escalation_paths(root="."):
    ctx = Path(root) / "CONTEXT.md"
    if not ctx.exists():
        return []
    # CONTEXT.md template writes it as a bullet: "- Escalation paths: <globs>"
    m = re.search(r"^\s*(?:[-*]\s+)?Escalation paths:\s*(.+)$", ctx.read_text(), re.M)
    if not m:
        return []
    value = re.sub(r"<!--.*?(-->|$)", "", m.group(1))
    return [p.strip().strip("`") for p in re.split(r"[,\s]+", value) if p.strip().strip("`")]


# --- main-clean ------------------------------------------------------------


def dirty_source(root="."):
    lines = git("status", "--porcelain", "-uall", cwd=root).splitlines()
    return [l for l in lines if not any(l[3:].startswith(s) for s in STATE_PATHS)]


def cmd_main_clean(args):
    branch = git("branch", "--show-current").strip()
    problems = []
    if branch != "main":
        problems.append("main checkout is on %r, not main" % branch)
    dirty = dirty_source()
    if dirty:
        problems.append("uncommitted source changes: " + ", ".join(l[3:] for l in dirty))
    for p in problems:
        print("FAIL " + p)
    if not problems:
        print("OK main clean (anchor state files exempt)")
    return 1 if problems else 0


# --- bootstrap -------------------------------------------------------------

INSTALLERS = [  # (lockfile, dependency dir, install command)
    ("package-lock.json", "node_modules", ["npm", "ci"]),
    ("pnpm-lock.yaml", "node_modules", ["pnpm", "install", "--frozen-lockfile"]),
    ("yarn.lock", "node_modules", ["yarn", "install", "--frozen-lockfile"]),
    ("bun.lock", "node_modules", ["bun", "install", "--frozen-lockfile"]),
    ("bun.lockb", "node_modules", ["bun", "install", "--frozen-lockfile"]),
    ("uv.lock", ".venv", ["uv", "sync", "--frozen"]),
    ("poetry.lock", ".venv", ["poetry", "install", "--no-root"]),
]


def same_bytes(a, b):
    return a.exists() and b.exists() and a.read_bytes() == b.read_bytes()


def cmd_bootstrap(args):
    if len(args) != 1:
        return usage()
    wt = Path(args[0]).resolve()
    root = Path(".").resolve()
    if not (wt / ".git").exists():
        print("FAIL %s is not a git worktree" % wt)
        return 1
    for lock, depdir, install in INSTALLERS:
        if not (wt / lock).exists():
            continue
        if (wt / depdir).exists():
            print("skip %s: already present (reused worktree)" % depdir)
            break
        if (root / depdir).is_dir() and same_bytes(root / lock, wt / lock):
            r = subprocess.run(["cp", "-Rc", str(root / depdir), str(wt / depdir)],
                               capture_output=True, text=True)
            if r.returncode == 0:
                print("cloned %s (copy-on-write; %s identical)" % (depdir, lock))
                break
            print("cp -Rc unsupported (%s); installing" % r.stderr.strip()[:80])
        if shutil.which(install[0]) is None:
            print("FAIL %s needs %s, not on PATH" % (lock, install[0]))
            return 1
        r = subprocess.run(install, cwd=str(wt), capture_output=True, text=True)
        if r.returncode != 0:
            print("FAIL %s: %s" % (" ".join(install), (r.stderr or r.stdout).strip()[-400:]))
            return 1
        print("installed from %s (%s)" % (lock, " ".join(install)))
        break
    else:
        reqs = sorted(wt.glob("requirements*.txt"))
        if reqs and not (wt / ".venv").exists():
            subprocess.run([sys.executable, "-m", "venv", str(wt / ".venv")], check=True)
            for req in reqs:
                subprocess.run([str(wt / ".venv/bin/pip"), "install", "-q", "-r", str(req)], check=True)
            print("installed .venv from %s" % ", ".join(r.name for r in reqs))
    for env in sorted(root.glob(".env*")):
        target = wt / env.name
        ignored = subprocess.run(["git", "check-ignore", "-q", env.name], cwd=str(root)).returncode == 0
        if ignored and not target.exists():
            target.symlink_to(env.resolve())
            print("linked %s" % env.name)
    print("OK bootstrap %s" % wt)
    return 0


# --- evasion scan ----------------------------------------------------------

TEST_PATH = re.compile(r"(^|/)(test|tests|__tests__)/|\.(test|spec)\.[cm]?[jt]sx?$|(^|/)test_[^/]*\.py$|_test\.(py|go)$")
SKIP_PATHS = re.compile(r"(^|/)node_modules/|\.lock$|-lock\.(json|yaml)$|(^|/)go\.sum$")
PATTERNS = [
    ("todo_marker", re.compile(r"\b(TODO|FIXME|XXX|HACK)\b")),
    ("not_implemented", re.compile(r"not\s+(yet\s+)?implemented|NotImplementedError", re.I)),
    ("test_skip", re.compile(
        r"\.(skip|todo)\s*\(|\b(skip|todo)\s*:\s*(true|['\"`])|\bxfail\b|\bx(it|describe|test)\s*\("
        r"|@pytest\.mark\.skip|@unittest\.skip|\bt\.Skip\(")),
    ("test_only", re.compile(r"\.only\s*\(|\bonly\s*:\s*true")),
]
ASSERTISH = re.compile(r"\bassert\b|\bexpect\s*\(|^\s*(test|it|describe)\s*\(|^\s*def test_")
COMMENT = re.compile(r"^\s*(//|/\*|\*|#(?!!))")


def parse_diff(diff):
    files, cur = {}, None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.*) b/(.*)$", line)
            path = m.group(2) if m else line.split()[-1]
            cur = files.setdefault(path, {"added": [], "removed": [], "new": False, "deleted": False})
        elif cur is None or line.startswith("+++") or line.startswith("---"):
            continue
        elif line.startswith("new file mode"):
            cur["new"] = True
        elif line.startswith("deleted file mode"):
            cur["deleted"] = True
        elif line.startswith("+"):
            cur["added"].append(line[1:])
        elif line.startswith("-"):
            cur["removed"].append(line[1:])
    return files


def evasion_scan(diff, allowed_md=()):
    hits, allowed = [], set(allowed_md)
    comments = code = 0
    for path, f in parse_diff(diff).items():
        if SKIP_PATHS.search(path):
            continue
        is_test = bool(TEST_PATH.search(path))
        if f["deleted"] and is_test:
            hits.append(("test_deleted", path, ""))
            continue
        if f["new"] and path.lower().endswith(".md") and path not in allowed:
            hits.append(("new_md", path, ""))
        for ln in f["added"]:
            for kind, rx in PATTERNS:
                if rx.search(ln):
                    hits.append((kind, path, ln.strip()[:120]))
            if not ln.strip() or path.lower().endswith(".md"):
                continue
            if COMMENT.match(ln):
                comments += 1
            else:
                code += 1
        if is_test:
            added = set(l.strip() for l in f["added"])
            gone = [l for l in f["removed"] if ASSERTISH.search(l) and l.strip() not in added]
            if gone and len(gone) > sum(1 for l in f["added"] if ASSERTISH.search(l)):
                hits.append(("test_weakened", path, "%d assertion/test lines removed" % len(gone)))
    if comments > 10 and comments > code:
        hits.append(("comment_heavy", "*", "%d comment vs %d code lines added" % (comments, code)))
    return hits


# --- gate / tier -----------------------------------------------------------


def tripwire_hits(files):
    extra = context_escalation_paths()
    return [f for f in files if match_any(f, LOCKFILES + MANIFESTS + TRIPWIRE_GLOBS + extra)]


def opt(args, name, default=None, many=False):
    vals, rest, i = [], [], 0
    while i < len(args):
        if args[i] == name and i + 1 < len(args):
            vals.append(args[i + 1])
            i += 2
        else:
            rest.append(args[i])
            i += 1
    args[:] = rest
    return vals if many else (vals[-1] if vals else default)


def cmd_gate(args):
    base = opt(args, "--base", "main")
    allowed = opt(args, "--allow-md", many=True)
    as_json = "--json" in args
    args = [a for a in args if a != "--json"]
    if len(args) != 1:
        return usage()
    branch = args[0]
    files = changed_files(branch, base)
    trip = tripwire_hits(files)
    ev = evasion_scan(git("diff", "%s...%s" % (base, branch)), allowed)
    blocks = bool(trip or ev)
    if as_json:
        print(json.dumps({"tripwire": trip, "evasion": [list(h) for h in ev], "blocks_auto_land": blocks}))
    else:
        for f in trip:
            print("TRIPWIRE %s" % f)
        for kind, path, line in ev:
            print("EVASION %s %s %s" % (kind, path, line))
        print("BLOCKS auto-land" if blocks else "OK gate clean")
    return 3 if blocks else 0


def cmd_tier(args):
    base = opt(args, "--base", "main")
    if len(args) != 1:
        return usage()
    branch = args[0]
    files = changed_files(branch, base)
    lines = 0
    for row in git("diff", "--numstat", "%s...%s" % (base, branch)).splitlines():
        a, d, _ = row.split("\t", 2)
        lines += (int(a) if a.isdigit() else 0) + (int(d) if d.isdigit() else 0)
    reasons = []
    if len(files) > 5 or lines > 100:
        reasons.append("diff %d files / %d lines (max 5 / 100)" % (len(files), lines))
    trip = tripwire_hits(files)
    if trip:
        reasons.append("tripwire: " + ", ".join(trip))
    cfg = [f for f in files if match_any(f, TEST_CONFIG) or f == "package.json"]
    if cfg:
        reasons.append("test config/scripts: " + ", ".join(cfg))
    print("low" if not reasons else "normal: " + "; ".join(reasons))
    return 0


# --- landed (item 4): read-only list of anchor merges not yet reviewed -------

REVIEW_MARK = "docs/reports/.last-review"


def cmd_landed(args):
    """Anchor merge commits on main since the sha in docs/reports/.last-review
    (absent: the last 20). Read-only: prints the command that advances the mark."""
    mark_file = Path(opt(args, "--mark", REVIEW_MARK))
    since = mark_file.read_text().strip() if mark_file.exists() else ""
    if since and subprocess.run(["git", "cat-file", "-e", since + "^{commit}"],
                                capture_output=True).returncode != 0:
        print("WARN %s names unknown commit %s; listing the last 20" % (mark_file, since))
        since = ""
    rng = ["%s..main" % since] if since else ["-n", "20", "main"]
    log = git("log", "--first-parent", "--merges", "--format=%H%x09%cs%x09%s", *rng)
    rows = []
    for line in log.splitlines():
        sha, date, subject = line.split("\t", 2)
        m = re.search(r"anchor/(\S+?)['\"]?(?:\s|:|$)", subject)
        if not m:
            continue
        stat = git("diff", "--shortstat", sha + "^1", sha).strip()
        rows.append((sha[:9], date, m.group(1), stat))
    if not rows:
        print("Nothing landed since last review%s." % ((" (" + since[:9] + ")") if since else ""))
    for sha, date, branch, stat in rows:
        print("%s  %s  %s  %s" % (sha, date, branch, stat))
    head = git("rev-parse", "main").strip()
    print("Mark reviewed: mkdir -p %s && git rev-parse main > %s   (main = %s)"
          % (mark_file.parent, mark_file, head[:9]))
    return 0


def usage():
    sys.stderr.write(__doc__)
    return 2


def main(argv):
    cmds = {"main-clean": cmd_main_clean, "bootstrap": cmd_bootstrap, "gate": cmd_gate, "tier": cmd_tier,
            "landed": cmd_landed}
    if not argv or argv[0] not in cmds:
        return usage()
    return cmds[argv[0]](argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
