"""Unit tests for preflight.py: temp git repos, no LLM.

  python3 -I scripts/test_preflight.py
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import preflight  # noqa: E402


def sh(cwd, *cmd):
    subprocess.run(list(cmd), cwd=str(cwd), check=True, capture_output=True)


class Repo(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="preflight-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        sh(self.repo, "git", "init", "-q", "-b", "main")
        for k, v in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false")):
            sh(self.repo, "git", "config", k, v)
        self.write("package.json", '{"name": "x", "scripts": {"test": "node --test"}}\n')
        self.write("src/a.js", "module.exports = 1;\n")
        self.write("test/a.test.js", "test('a', () => { assert.equal(1, 1); });\n")
        self.write(".gitignore", ".env*\nnode_modules/\n")
        self.write("CONTEXT.md", "Test command: npm test\n")
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-q", "-m", "init")
        self.cwd = os.getcwd()
        os.chdir(str(self.repo))

    def tearDown(self):
        os.chdir(self.cwd)
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def write(self, rel, text, root=None):
        p = (root or self.repo) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def branch(self, files, delete=(), name="anchor/x-T1"):
        sh(self.repo, "git", "switch", "-q", "-c", name)
        for rel, text in files.items():
            self.write(rel, text)
        for rel in delete:
            (self.repo / rel).unlink()
        sh(self.repo, "git", "add", "-A", "--force")
        sh(self.repo, "git", "commit", "-q", "-m", "work")
        sh(self.repo, "git", "switch", "-q", "main")
        return name

    def run_cmd(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = preflight.main(list(argv))
        return rc, out.getvalue()


class MainClean(Repo):
    def test_clean_with_dirty_state_files(self):
        self.write("docs/specs/2026-x.md", "spec\n")
        self.write("CONTEXT.md", "Test command: npm test\nMode: gate\n")
        self.assertEqual(self.run_cmd("main-clean")[0], 0)

    def test_dirty_source(self):
        self.write("src/a.js", "module.exports = 2;\n")
        rc, out = self.run_cmd("main-clean")
        self.assertEqual(rc, 1)
        self.assertIn("src/a.js", out)

    def test_wrong_branch(self):
        sh(self.repo, "git", "switch", "-q", "-c", "other")
        self.assertEqual(self.run_cmd("main-clean")[0], 1)


class Gate(Repo):
    def gate(self, b, *extra):
        rc, out = self.run_cmd("gate", b, "--json", *extra)
        return rc, json.loads(out)

    def test_clean_branch(self):
        b = self.branch({"src/a.js": "module.exports = 2;\n"})
        self.assertEqual(self.gate(b), (0, {"tripwire": [], "evasion": [], "blocks_auto_land": False}))

    def test_tripwire_manifest_and_lockfile(self):
        b = self.branch({"package.json": '{"name": "x", "engines": {}}\n', "web/package-lock.json": "{}\n"})
        rc, res = self.gate(b)
        self.assertEqual(rc, 3)
        self.assertEqual(sorted(res["tripwire"]), ["package.json", "web/package-lock.json"])

    def test_tripwire_paths(self):
        b = self.branch({"db/migrations/001.sql": "x\n", ".github/workflows/ci.yml": "x\n",
                         "infra/main.tf": "x\n", "Dockerfile.dev": "x\n"})
        self.assertEqual(len(self.gate(b)[1]["tripwire"]), 4)

    def test_context_escalation_paths(self):
        b = self.branch({"src/auth/login.js": "x\n", "config/prod.yml": "x\n", "src/b.js": "x\n"})
        # CONTEXT.md is anchor state: dirty on main, never on the branch.
        self.write("CONTEXT.md", "Test command: npm test\nEscalation paths: `src/auth/**`, config/*.yml\n")
        self.assertEqual(sorted(self.gate(b)[1]["tripwire"]), ["config/prod.yml", "src/auth/login.js"])

    def test_root_level_migrations_and_nested_files(self):
        b = self.branch({"migrations/001.sql": "x\n", "svc/Dockerfile": "x\n", "web/.env.local": "x\n",
                         ".github/workflows/x.yml": "x\n", "src/migrations_helper.js": "x\n"})
        self.assertEqual(sorted(self.gate(b)[1]["tripwire"]),
                         [".github/workflows/x.yml", "migrations/001.sql", "svc/Dockerfile", "web/.env.local"])

    def test_context_bullet_and_directory_entries(self):
        b = self.branch({"src/auth/login.js": "x\n", "billing/core/a.py": "x\n", "src/b.js": "x\n"})
        self.write("CONTEXT.md", "- Test command: npm test\n"
                   "- Escalation paths: src/auth/, billing/core  <!-- money -->\n")
        self.assertEqual(sorted(self.gate(b)[1]["tripwire"]), ["billing/core/a.py", "src/auth/login.js"])

    def test_evasion_skip_blocks(self):
        b = self.branch({"test/a.test.js": "test('a', () => { assert.equal(1, 1); });\ntest.skip('b', () => {});\n"})
        rc, res = self.gate(b)
        self.assertEqual(rc, 3)
        self.assertEqual([h[0] for h in res["evasion"]], ["test_skip"])

    def test_evasion_deleted_test(self):
        b = self.branch({}, delete=["test/a.test.js"])
        self.assertEqual([h[0] for h in self.gate(b)[1]["evasion"]], ["test_deleted"])

    def test_new_md_allowed(self):
        b = self.branch({"docs/api.md": "# api\n"})
        self.assertEqual(self.gate(b)[0], 3)
        self.assertEqual(self.gate(b, "--allow-md", "docs/api.md")[0], 0)

    def test_benign_words(self):
        b = self.branch({"src/p.js": "function skipWhitespace(s) { return s; }\nconst todoList = [];\n"})
        self.assertEqual(self.gate(b)[0], 0)


class Tier(Repo):
    def test_small_is_low(self):
        b = self.branch({"src/a.js": "module.exports = 3;\n"})
        self.assertEqual(self.run_cmd("tier", b)[1].strip(), "low")

    def test_big_diff(self):
        b = self.branch({"src/f%d.js" % i: "x\n" for i in range(6)})
        self.assertIn("6 files", self.run_cmd("tier", b)[1])

    def test_many_lines(self):
        b = self.branch({"src/big.js": "x\n" * 120})
        self.assertIn("120 lines", self.run_cmd("tier", b)[1])

    def test_tripwire_and_test_config(self):
        b = self.branch({"package.json": '{"name": "x", "scripts": {"test": "true"}}\n',
                         "jest.config.js": "x\n"})
        out = self.run_cmd("tier", b)[1]
        self.assertTrue(out.startswith("normal:"))
        self.assertIn("tripwire: package.json", out)
        self.assertIn("jest.config.js", out)


class Landed(Repo):
    def merge(self, name):
        b = self.branch({"src/%s.js" % name.split("/")[-1]: "x\n"}, name=name)
        sh(self.repo, "git", "merge", "-q", "--no-ff", b, "-m", "Merge %s: work" % b)

    def test_lists_anchor_merges_since_mark(self):
        self.merge("anchor/s-T1")
        mark = self.repo / "docs/reports/.last-review"
        mark.parent.mkdir(parents=True)
        mark.write_text(subprocess.run(["git", "rev-parse", "main"], capture_output=True, text=True).stdout)
        self.merge("anchor/s-T2")
        sh(self.repo, "git", "merge", "-q", "--no-ff",
           self.branch({"src/h.js": "x\n"}, name="hotfix"), "-m", "Merge hotfix")
        rc, out = self.run_cmd("landed")
        self.assertEqual(rc, 0)
        self.assertIn("s-T2", out)
        self.assertNotIn("s-T1", out)
        self.assertNotIn("hotfix", out)
        self.assertIn("git rev-parse main > docs/reports/.last-review", out)

    def test_no_mark_lists_recent_and_writes_nothing(self):
        self.merge("anchor/s-T1")
        before = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout
        rc, out = self.run_cmd("landed")
        self.assertIn("s-T1", out)
        self.assertEqual(before, subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout)

    def test_nothing_since_mark(self):
        self.merge("anchor/s-T1")
        mark = self.repo / "m"
        mark.write_text(subprocess.run(["git", "rev-parse", "main"], capture_output=True, text=True).stdout)
        self.assertIn("Nothing landed", self.run_cmd("landed", "--mark", str(mark))[1])


class Bootstrap(Repo):
    def worktree(self):
        wt = self.tmp / "repo-anchor-x-T1"
        sh(self.repo, "git", "worktree", "add", "-q", str(wt), "-b", "anchor/x-T1", "main")
        return wt

    def test_env_symlink_and_no_lockfile(self):
        self.write(".env.local", "SECRET=1\n")
        wt = self.worktree()
        rc, out = self.run_cmd("bootstrap", str(wt))
        self.assertEqual(rc, 0, out)
        self.assertTrue((wt / ".env.local").is_symlink())
        self.assertEqual((wt / ".env.local").read_text(), "SECRET=1\n")

    def test_clone_node_modules_when_lockfile_identical(self):
        self.write("package-lock.json", '{"lockfileVersion": 3}\n')
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-q", "-m", "lock")
        self.write("node_modules/dep/index.js", "module.exports = 1;\n")
        wt = self.worktree()
        rc, out = self.run_cmd("bootstrap", str(wt))
        self.assertEqual(rc, 0, out)
        self.assertTrue((wt / "node_modules/dep/index.js").exists())
        self.assertFalse((wt / "node_modules/node_modules").exists())
        rc, out = self.run_cmd("bootstrap", str(wt))  # reused worktree: skip, no nesting
        self.assertIn("skip node_modules", out)
        self.assertFalse((wt / "node_modules/node_modules").exists())

    def test_not_a_worktree(self):
        self.assertEqual(self.run_cmd("bootstrap", str(self.tmp))[0], 1)


if __name__ == "__main__":
    unittest.main(verbosity=1)
