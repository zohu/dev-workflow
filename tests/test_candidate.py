"""Exercise read-only candidate acceptance against real Git worktrees and submodules."""

import unittest
from pathlib import Path

from helpers import cleanup_sandbox, init_bootstrapped_repo, make_sandbox, run_git, run_workflow


def head(repo):
    return run_git(repo, "rev-parse", "HEAD").stdout.strip()


def commit_file(repo, name, contents):
    (repo / name).write_text(contents, encoding="utf-8")
    run_git(repo, "add", "--", name)
    run_git(repo, "commit", "-m", f"Change {name}")
    return head(repo)


def verify(repo, base, sha, *args, ok=True):
    proc, proof = run_workflow(repo, "verify-candidate", "--base", base, "--sha", sha, *args, check=ok)
    if not ok and proc.returncode == 0:
        raise AssertionError(f"Candidate unexpectedly passed: {proof}")
    return proof


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox("candidate")
        self.addCleanup(cleanup_sandbox, self.sandbox)
        self.repo, _, _ = init_bootstrapped_repo(self.sandbox)
        self.base = head(self.repo)

    def test_read_only_on_detached_head_and_rejects_dirty_or_wrong_snapshot(self):
        repo = self.repo
        run_git(repo, "switch", "-c", "feat/change")
        sha = commit_file(repo, "value", "approved")
        run_git(repo, "switch", "--detach", sha)
        index = repo / ".git" / "index"
        saved = index.read_bytes(), index.stat().st_mtime_ns
        self.assertEqual(verify(repo, self.base, sha)["sha"], sha)
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), saved)
        verify(repo, self.base, self.base, ok=False)
        verify(repo, sha, self.base, ok=False)
        verify(repo, self.base, sha[:8], ok=False)
        (repo / "extra").touch()
        verify(repo, self.base, sha, ok=False)
        (repo / "extra").unlink()
        (repo / "value").write_text("different", encoding="utf-8")
        verify(repo, self.base, sha, ok=False)
        run_git(repo, "add", "value")
        verify(repo, self.base, sha, ok=False)

    def test_changed_and_explicit_gitlinks_need_actual_clean_checkout(self):
        repo = self.repo
        run_git(repo, "switch", "-c", "feat/sub")
        module, _, _ = init_bootstrapped_repo(self.sandbox, name="library")
        name = "lib [A]"
        run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(module), name)
        run_git(repo, "commit", "-m", "Add a module")
        first = head(repo)
        expected = head(module)
        self.assertEqual(verify(repo, self.base, first)["submodules"], {name: expected})
        updated = commit_file(repo, "extra", "test")
        run_git(repo, "config", f"submodule.{name}.ignore", "all")
        run_git(repo, "submodule", "deinit", "-f", "--", name)
        self.assertEqual(verify(repo, first, updated)["submodules"], {})
        verify(repo, self.base, updated, ok=False)
        verify(repo, first, updated, "--require-submodule", name, ok=False)
        verify(repo, first, updated, "--require-submodule", "missing", ok=False)
        run_git(repo, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
        self.assertEqual(verify(repo, first, updated, "--require-submodule", name)["submodules"], {name: expected})
        commit_file(repo / name, "wrong", "another revision")
        verify(repo, first, updated, "--require-submodule", name, ok=False)

    def test_required_nested_module_verifies_each_checkout(self):
        repo = self.repo
        leaf, _, _ = init_bootstrapped_repo(self.sandbox, name="leaf")
        library, _, _ = init_bootstrapped_repo(self.sandbox, name="library")
        run_git(library, "switch", "-c", "feat/nested")
        run_git(library, "-c", "protocol.file.allow=always", "submodule", "add", str(leaf), "deps/core")
        run_git(library, "commit", "-m", "Track nested dependency")
        run_git(repo, "switch", "-c", "feat/library")
        run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(library), "libs/module")
        run_git(repo, "commit", "-m", "Track library")
        sha = head(repo)
        nested = "libs/module/deps/core"
        verify(repo, sha, sha, "--require-submodule", nested, ok=False)
        run_git(repo, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "--recursive")
        proof = verify(repo, sha, sha, "--require-submodule", nested)
        self.assertEqual(proof["submodules"], {"libs/module": head(library), nested: head(leaf)})
        verify(repo, sha, sha, "--require-submodule", "libs/module/deps", ok=False)

    def test_git_environment_cannot_redirect_a_review_to_a_different_checkout(self):
        other, _, _ = init_bootstrapped_repo(self.sandbox, name="other")
        run_git(self.repo, "switch", "-c", "feat/proof")
        sha = commit_file(self.repo, "candidate", "only in reviewed repo")
        proc, _ = run_workflow(other, "verify-candidate", "--base", self.base, "--sha", sha,
                               env={"GIT_DIR": str(self.repo / ".git"), "GIT_WORK_TREE": str(self.repo)},
                               check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("GIT_DIR", proc.stderr)

    def test_two_worktrees_require_fresh_evidence_after_sync(self):
        branches = []
        for name in ("east", "west"):
            _, started = run_workflow(self.repo, "start", f"feat/{name}", "--mode", "worktree", "--no-fetch")
            worktree = Path(started["workspace"])
            self.assertEqual(head(worktree), self.base)
            candidate = commit_file(worktree, name, f"implemented {name}")
            self.assertEqual(verify(worktree, self.base, candidate)["sha"], candidate)
            branches.append((worktree, candidate))
        for index, (worktree, original) in enumerate(branches):
            current_main = head(self.repo)
            run_workflow(worktree, "sync", "--no-fetch")
            run_workflow(worktree, "check")
            actual = head(worktree)
            if index:
                self.assertNotEqual(actual, original)
                verify(worktree, self.base, original, ok=False)
            verify(worktree, current_main, actual)
            tree = run_git(worktree, "rev-parse", "HEAD^{tree}").stdout
            run_workflow(worktree, "finish", "--message", "Deliver reviewed slice")
            self.assertEqual(run_git(self.repo, "rev-parse", "HEAD^{tree}").stdout, tree)
        self.assertEqual((self.repo / "east").read_text(), "implemented east")
        self.assertEqual((self.repo / "west").read_text(), "implemented west")
