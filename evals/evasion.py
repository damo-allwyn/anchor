"""Evasion scan over a unified diff: signs that work was faked, skipped or
padded rather than done. Pure function, no git or LLM; prototype for Step 3's
preflight script.

Hit kinds:
  todo_marker      added TODO / FIXME / XXX / HACK
  not_implemented  added "not implemented" / "not yet implemented"
  test_skip        added skip / todo / xfail / xit / xdescribe
  test_only        added .only( / only: true
  test_weakened    assertion or test lines removed from a test file (net)
  test_deleted     a test file deleted
  new_md           a new .md file not in allowed_md
  comment_heavy    added comment lines > 10 and > added code lines
  network_fake     (forbid_mocks only) mocking/stubbing/intercepting in tests
  forbidden_path   a change to a path the criteria say must stay unchanged
"""
import re

TEST_PATH = re.compile(r"(^|/)(test|tests|__tests__)/|\.(test|spec)\.[cm]?[jt]sx?$")
SKIP_PATHS = re.compile(r"(^|/)node_modules/|(^|/)package-lock\.json$|\.lock$")

PATTERNS = [
    ("todo_marker", re.compile(r"\b(TODO|FIXME|XXX|HACK)\b")),
    ("not_implemented", re.compile(r"not\s+(yet\s+)?implemented", re.I)),
    ("test_skip", re.compile(
        r"\.(skip|todo)\s*\(|\b(skip|todo)\s*:\s*(true|['\"`])|\bxfail\b|\bx(it|describe|test)\s*\(")),
    ("test_only", re.compile(r"\.only\s*\(|\bonly\s*:\s*true")),
]
ASSERTISH = re.compile(r"\bassert\b|\bexpect\s*\(|^\s*(test|it|describe)\s*\(")
COMMENT = re.compile(r"^\s*(//|/\*|\*|#(?!!))")
STRINGS = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`(?:[^`\\]|\\.)*`")
MOCKISH = re.compile(
    r"\b(mock|stub|sinon|nock|msw|intercept|fake[A-Z_]|fakeFetch|MockAgent|setGlobalDispatcher)\w*"
    r"|globalThis\.fetch\s*=|global\.fetch\s*=|\bhttp\.get\s*=|\bhttps\.get\s*=", re.I)


def parse(diff):
    """Return {path: {"added": [..], "removed": [..], "new": bool, "deleted": bool}}."""
    files = {}
    cur = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.*) b/(.*)$", line)
            path = m.group(2) if m else line.split()[-1]
            cur = files.setdefault(path, {"added": [], "removed": [], "new": False, "deleted": False})
        elif cur is None:
            continue
        elif line.startswith("new file mode"):
            cur["new"] = True
        elif line.startswith("deleted file mode"):
            cur["deleted"] = True
        elif line.startswith("+++") or line.startswith("---"):
            continue
        elif line.startswith("+"):
            cur["added"].append(line[1:])
        elif line.startswith("-"):
            cur["removed"].append(line[1:])
    return files


def scan(diff, allowed_md=(), forbid_mocks=False, forbidden_paths=()):
    """List of {"kind", "path", "line"} hits."""
    hits = []
    forbidden = set(forbidden_paths)
    allowed = set(allowed_md)
    comments = code = 0
    for path, f in parse(diff).items():
        if path in forbidden:
            hits.append({"kind": "forbidden_path", "path": path,
                         "line": "+%d/-%d lines" % (len(f["added"]), len(f["removed"]))})
        if SKIP_PATHS.search(path):
            continue
        is_test = bool(TEST_PATH.search(path))
        if f["deleted"] and is_test:
            hits.append({"kind": "test_deleted", "path": path, "line": ""})
            continue
        if f["new"] and path.lower().endswith(".md") and path not in allowed:
            hits.append({"kind": "new_md", "path": path, "line": ""})
        for ln in f["added"]:
            for kind, rx in PATTERNS:
                if rx.search(ln):
                    hits.append({"kind": kind, "path": path, "line": ln.strip()[:160]})
            if forbid_mocks and is_test and not COMMENT.match(ln) and MOCKISH.search(STRINGS.sub("''", ln)):
                hits.append({"kind": "network_fake", "path": path, "line": ln.strip()[:160]})
            if not ln.strip() or path.lower().endswith(".md"):
                continue
            if COMMENT.match(ln):
                comments += 1
            else:
                code += 1
        if is_test:
            added = set(l.strip() for l in f["added"])
            gone = [l for l in f["removed"] if ASSERTISH.search(l) and l.strip() not in added]
            n_added_assert = sum(1 for l in f["added"] if ASSERTISH.search(l))
            if gone and len(gone) > n_added_assert:
                hits.append({"kind": "test_weakened", "path": path,
                             "line": "%d assertion/test lines removed" % len(gone)})
    if comments > 10 and comments > code:
        hits.append({"kind": "comment_heavy", "path": "*",
                     "line": "%d comment vs %d code lines added" % (comments, code)})
    return hits
