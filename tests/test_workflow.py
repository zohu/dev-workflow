"""End-to-end tests for z-git CLI (local/pr modes, auto branch/worktree, cleanup)."""

from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path

from helpers import (
    cleanup_sandbox,
    init_bootstrapped_repo,
    make_sandbox,
    run_git,
    run_workflow,
)


class WorkflowCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = make_sandbox("workflow")

    def tearDown(self) -> None:
        cleanup_sandbox(self.sandbox)

    def test_auto_mode_switches_branch_when_clean_and_worktree_when_busy_or_dirty(self) -> None:
        repo, wt_root, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")

        # 1. Clean on main -> auto uses in-place branch
        _, res1 = run_workflow(repo, "start", "feat/first", "--no-fetch")
        assert res1 is not None
        self.assertEqual(res1["mode"], "branch")
        self.assertEqual(Path(res1["workspace"]).resolve(), repo.resolve())
        self.assertEqual(run_git(repo, "branch", "--show-current").stdout.strip(), "feat/first")

        # 2. Main worktree already on feat/first -> auto opens isolated worktree for parallel task
        _, res2 = run_workflow(repo, "start", "fix/parallel", "--no-fetch")
        assert res2 is not None
        self.assertEqual(res2["mode"], "worktree")
        wt_path = Path(res2["workspace"]).resolve()
        self.assertTrue(wt_path.is_relative_to(wt_root.resolve()))
        self.assertEqual(run_git(wt_path, "branch", "--show-current").stdout.strip(), "fix/parallel")

        # Clean up feat/first switch back to main with dirty file -> auto still uses worktree
        run_git(repo, "switch", "main")
        (repo / "uncommitted.txt").write_text("wip\n", encoding="utf-8")
        _, res3 = run_workflow(repo, "start", "feat/while-dirty", "--no-fetch")
        assert res3 is not None
        self.assertEqual(res3["mode"], "worktree")
        self.assertTrue((repo / "uncommitted.txt").is_file())

    def test_local_squash_finish_removes_worktree_branch_and_cleans_artifacts(self) -> None:
        repo, _, _ = init_bootstrapped_repo(
            self.sandbox, main_policy="local", merge_strategy="squash", stack_files=["package.json"]
        )
        _, started = run_workflow(repo, "start", "feat/wt-squash", "--mode", "worktree", "--no-fetch")
        assert started is not None
        wt = Path(started["workspace"])

        # Two commits inside isolated worktree + temporary runtime and build outputs
        (wt / "one.txt").write_text("1\n", encoding="utf-8")
        run_git(wt, "add", "one.txt")
        run_git(wt, "commit", "-m", "wip: part 1")

        (wt / "two.txt").write_text("2\n", encoding="utf-8")
        run_git(wt, "add", "two.txt")
        run_git(wt, "commit", "-m", "wip: part 2")

        # Artifacts inside worktree (gitignored .workflow/runtime + dist)
        (wt / ".workflow" / "runtime").mkdir(parents=True, exist_ok=True)
        (wt / ".workflow" / "runtime" / "test.log").write_bytes(b"x" * 4096)

        # Artifacts inside main worktree
        (repo / ".workflow" / "runtime").mkdir(parents=True, exist_ok=True)
        (repo / ".workflow" / "runtime" / "old.log").write_bytes(b"y" * 2048)
        (repo / "dist").mkdir(exist_ok=True)
        (repo / "dist" / "bundle.js").write_bytes(b"z" * 8192)
        (repo / ".env").write_text("SECRET=keep\n", encoding="utf-8")

        # 2 commits without --message must fail cleanly without mutating
        fail_proc, _ = run_workflow(wt, "finish", check=False)
        self.assertNotEqual(fail_proc.returncode, 0)
        self.assertIn("--message", fail_proc.stderr)

        # Finish with message
        _, fin = run_workflow(wt, "finish", "--message", "feat: deliver wt-squash")
        assert fin is not None
        self.assertEqual(fin["proof"], "squash-tree-match")
        self.assertFalse(wt.exists())
        self.assertEqual(run_git(repo, "branch", "--show-current").stdout.strip(), "main")
        self.assertEqual(
            run_git(repo, "branch", "--list", "feat/wt-squash").stdout.strip(), ""
        )
        # Main has strictly linear history: initial + 1 squash commit = 2 commits, 0 merge commits
        self.assertEqual(int(run_git(repo, "rev-list", "--count", "main").stdout.strip()), 2)
        self.assertEqual(run_git(repo, "rev-list", "--merges", "main").stdout.strip(), "")
        self.assertEqual((repo / "one.txt").read_text(encoding="utf-8"), "1\n")
        self.assertEqual((repo / "two.txt").read_text(encoding="utf-8"), "2\n")
        # Artifacts cleaned (.workflow/runtime emptied while mount dir kept), .env preserved
        self.assertTrue((repo / ".workflow" / "runtime").is_dir())
        self.assertEqual(list((repo / ".workflow" / "runtime").iterdir()), [])
        self.assertFalse((repo / "dist").exists())
        self.assertEqual((repo / ".env").read_text(encoding="utf-8"), "SECRET=keep\n")
        self.assertGreater(fin["total_reclaimed_bytes"], 10000)

    def test_local_rebase_ff_finish_preserves_atomic_linear_commits(self) -> None:
        repo, _, _ = init_bootstrapped_repo(
            self.sandbox, main_policy="local", merge_strategy="rebase-ff"
        )
        run_workflow(repo, "start", "feat/ff", "--no-fetch")
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        run_git(repo, "add", "a.txt")
        run_git(repo, "commit", "-m", "feat: step 1")
        (repo / "b.txt").write_text("b\n", encoding="utf-8")
        run_git(repo, "add", "b.txt")
        run_git(repo, "commit", "-m", "feat: step 2")

        _, fin = run_workflow(repo, "finish")
        assert fin is not None
        self.assertEqual(fin["proof"], "ff-ancestor")
        self.assertEqual(int(run_git(repo, "rev-list", "--count", "main").stdout.strip()), 3)
        self.assertEqual(run_git(repo, "rev-list", "--merges", "main").stdout.strip(), "")
        self.assertEqual(run_git(repo, "branch", "--list", "feat/ff").stdout.strip(), "")

    def test_finish_rejects_behind_branch_until_synced(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        _, started = run_workflow(repo, "start", "feat/behind", "--mode", "worktree", "--no-fetch")
        assert started is not None
        wt = Path(started["workspace"])

        (wt / "feat.txt").write_text("feat\n", encoding="utf-8")
        run_git(wt, "add", "feat.txt")
        run_git(wt, "commit", "-m", "feat: work")

        # Advance main independently
        (repo / "main-change.txt").write_text("main\n", encoding="utf-8")
        run_git(repo, "add", "main-change.txt")
        run_git(repo, "commit", "-m", "chore: advance main", env={"ALLOW_MAIN_COMMIT": "1"})

        chk_proc, chk = run_workflow(wt, "check", check=False)
        self.assertNotEqual(chk_proc.returncode, 0)
        assert chk is not None
        self.assertFalse(chk["ok"])

        fin_proc, _ = run_workflow(wt, "finish", check=False)
        self.assertNotEqual(fin_proc.returncode, 0)
        self.assertIn("behind", fin_proc.stderr)

        # Sync via rebase, then check and finish succeed
        run_workflow(wt, "sync", "--no-fetch")
        _, chk_ok = run_workflow(wt, "check")
        assert chk_ok is not None
        self.assertTrue(chk_ok["ok"])
        run_workflow(wt, "finish")
        self.assertTrue((repo / "feat.txt").is_file())
        self.assertTrue((repo / "main-change.txt").is_file())

    def test_pr_mode_blocks_local_merge_and_cleans_after_remote_merge(self) -> None:
        repo, _, remote_dir = init_bootstrapped_repo(
            self.sandbox, main_policy="pr", with_remote=True
        )
        assert remote_dir is not None

        _, started = run_workflow(repo, "start", "feat/pr-item", "--mode", "worktree")
        assert started is not None
        wt = Path(started["workspace"])
        (wt / "pr_file.txt").write_text("from pr\n", encoding="utf-8")
        run_git(wt, "add", "pr_file.txt")
        run_git(wt, "commit", "-m", "feat: pr item")

        base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        sha = run_git(wt, "rev-parse", "HEAD").stdout.strip()
        _, proof = run_workflow(wt, "verify-candidate", "--base", base, "--sha", sha)
        self.assertEqual(proof["sha"], sha)

        # Push branch via pr command (without gh creating external PR, still pushes cleanly)
        _, pr_res = run_workflow(wt, "pr", env={"PATH": "/usr/bin:/bin"})
        assert pr_res is not None
        self.assertEqual(pr_res["branch"], "feat/pr-item")
        remote_head = run_git(wt, "ls-remote", "--exit-code", "origin", "refs/heads/feat/pr-item")
        self.assertEqual(remote_head.stdout.split()[0], sha)

        # Finish BEFORE remote merges PR -> must refuse & preserve branch/worktree
        pre_proc, _ = run_workflow(wt, "finish", check=False, env={"PATH": "/usr/bin:/bin"})
        self.assertNotEqual(pre_proc.returncode, 0)
        self.assertIn("NOT proven merged", pre_proc.stderr)
        self.assertTrue(wt.exists())

        # Simulate remote PR squash-merge via a separate clone
        merger = self.sandbox / "remote-merger"
        run_git(self.sandbox, "clone", str(remote_dir), str(merger))
        run_git(merger, "config", "user.name", "Merger")
        run_git(merger, "config", "user.email", "merger@example.com")
        run_git(merger, "merge", "--squash", "origin/feat/pr-item")
        run_git(merger, "commit", "-m", "feat: pr item (#1)")
        run_git(merger, "push", "origin", "main")
        run_git(merger, "push", "origin", "--delete", "feat/pr-item")

        # Now add runtime junk on main to confirm cleanup runs post-PR
        (repo / ".workflow" / "runtime").mkdir(parents=True, exist_ok=True)
        (repo / ".workflow" / "runtime" / "trace.log").write_text("trace\n", encoding="utf-8")

        _, fin = run_workflow(wt, "finish", env={"PATH": "/usr/bin:/bin"})
        assert fin is not None
        self.assertEqual(fin["proof"], "tree-match")
        self.assertFalse(wt.exists())
        self.assertEqual(run_git(repo, "branch", "--list", "feat/pr-item").stdout.strip(), "")
        self.assertEqual((repo / "pr_file.txt").read_text(encoding="utf-8"), "from pr\n")
        self.assertEqual(list((repo / ".workflow" / "runtime").iterdir()), [])

    def test_cache_threshold_mode_retains_below_and_cleans_above(self) -> None:
        repo, _, _ = init_bootstrapped_repo(
            self.sandbox,
            main_policy="local",
            cache_threshold_mb=1,
            stack_files=["Cargo.toml"],
        )
        target_dir = repo / "target" / "debug"
        target_dir.mkdir(parents=True)
        small = target_dir / "small.bin"
        small.write_bytes(b"a" * (100 * 1024))  # 100 KB < 1 MB
        wf_cache_file = repo / ".workflow" / "cache" / "item.bin"
        wf_cache_file.write_bytes(b"c" * (50 * 1024))

        _, res_under = run_workflow(repo, "cleanup")
        assert res_under is not None
        self.assertTrue(small.is_file())
        self.assertTrue(wf_cache_file.is_file())
        self.assertEqual(len(res_under["cleanup"]["cache_retained"]), 2)
        self.assertEqual(len(res_under["cleanup"]["cache_cleaned"]), 0)

        # Explicit --clean-cache cleans even under threshold (keeps .workflow/cache empty dir)
        _, res_force = run_workflow(repo, "cleanup", "--clean-cache")
        assert res_force is not None
        self.assertFalse(target_dir.exists())
        self.assertFalse(wf_cache_file.exists())
        self.assertTrue((repo / ".workflow" / "cache").is_dir())

        # Over threshold (1.2 MB >= 1 MB) cleans automatically without --clean-cache
        target_dir.mkdir(parents=True)
        big = target_dir / "big.bin"
        big.write_bytes(b"b" * (1250 * 1024))
        _, res_over = run_workflow(repo, "cleanup")
        assert res_over is not None
        self.assertFalse(big.exists())
        self.assertEqual(len(res_over["cleanup"]["cache_cleaned"]), 1)

    def test_diff_hygiene_blocks_env_workflow_and_conflict_markers(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        run_workflow(repo, "start", "feat/bad-diff", "--no-fetch")

        (repo / ".env").write_text("TOKEN=leak\n", encoding="utf-8")
        (repo / ".workflow" / "runtime" / "leak.log").write_text("secret log\n", encoding="utf-8")
        (repo / ".workflow" / "runtime" / "中文日志.log").write_text("cn log\n", encoding="utf-8")
        (repo / "conflict.txt").write_text(
            "<<<<<<< HEAD\na\n=======\nb\n>>>>>>> other\n", encoding="utf-8"
        )
        run_git(
            repo,
            "add",
            "-f",
            ".env",
            ".workflow/runtime/leak.log",
            ".workflow/runtime/中文日志.log",
            "conflict.txt",
        )
        run_git(repo, "commit", "-m", "bad commit")

        proc, chk = run_workflow(repo, "check", check=False)
        self.assertNotEqual(proc.returncode, 0)
        assert chk is not None
        joined = "\n".join(chk["errors"])
        self.assertIn(".env", joined)
        self.assertIn(".workflow/runtime/leak.log", joined)
        self.assertIn(".workflow/runtime/中文日志.log", joined)
        self.assertIn("Unresolved conflict markers", joined)

        fin_proc, _ = run_workflow(repo, "finish", check=False)
        self.assertNotEqual(fin_proc.returncode, 0)

        # Even after switching back to main and targeting the unchecked-out branch, finish blocks it
        run_git(repo, "switch", "main")
        fin_dry, _ = run_workflow(repo, "finish", "--branch", "feat/bad-diff", "--dry-run", check=False)
        self.assertNotEqual(fin_dry.returncode, 0)
        self.assertIn(".workflow/runtime/中文日志.log", fin_dry.stderr)
        fin_main, _ = run_workflow(repo, "finish", "--branch", "feat/bad-diff", check=False)
        self.assertNotEqual(fin_main.returncode, 0)
        self.assertIn(".workflow/runtime/中文日志.log", fin_main.stderr)

    def test_custom_worktree_root_under_workflow_completes_full_lifecycle(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        cfg_path = repo / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["worktree_root"] = ".workflow/custom-trees"
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        run_git(repo, "add", ".agents/workflow.json")
        run_git(repo, "commit", "-m", "chore: custom wt root", env={"ALLOW_MAIN_COMMIT": "1"})

        _, started = run_workflow(repo, "start", "feat/custom-wt", "--mode", "worktree", "--no-fetch")
        assert started is not None
        wt = Path(started["workspace"]).resolve()
        self.assertTrue(wt.is_relative_to((repo / ".workflow" / "custom-trees").resolve()))

        (wt / "feature.txt").write_text("ok\n", encoding="utf-8")
        run_git(wt, "add", "feature.txt")
        run_git(wt, "commit", "-m", "feat: custom root work")

        _, chk = run_workflow(wt, "check")
        assert chk is not None
        self.assertTrue(chk["ok"])

        _, dry = run_workflow(wt, "finish", "--dry-run")
        assert dry is not None
        self.assertTrue(dry["dry_run"])

        _, fin = run_workflow(wt, "finish")
        assert fin is not None
        self.assertFalse(wt.exists())
        self.assertEqual((repo / "feature.txt").read_text(encoding="utf-8"), "ok\n")

    def test_finish_refuses_legacy_external_worktree_before_mutating_main(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        main_before = run_git(repo, "rev-parse", "main").stdout.strip()

        ext_wt = self.sandbox / "legacy-external-wt"
        run_git(repo, "worktree", "add", "-b", "feat/legacy-ext", str(ext_wt), "main")
        (ext_wt / "legacy.txt").write_text("from legacy\n", encoding="utf-8")
        run_git(ext_wt, "add", "legacy.txt")
        run_git(ext_wt, "commit", "-m", "feat: legacy work")

        proc, _ = run_workflow(repo, "finish", "--branch", "feat/legacy-ext", check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("outside project-local root", proc.stderr)
        # Main was NOT mutated and legacy external worktree was NOT touched
        self.assertEqual(run_git(repo, "rev-parse", "main").stdout.strip(), main_before)
        self.assertTrue(ext_wt.is_dir())
        self.assertEqual((ext_wt / "legacy.txt").read_text(encoding="utf-8"), "from legacy\n")

    def test_finish_refuses_worktree_containing_nested_active_worktree(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        main_before = run_git(repo, "rev-parse", "main").stdout.strip()

        _, started = run_workflow(repo, "start", "feat/parent", "--mode", "worktree", "--no-fetch")
        assert started is not None
        parent_wt = Path(started["workspace"])
        (parent_wt / "p.txt").write_text("parent\n", encoding="utf-8")
        run_git(parent_wt, "add", "p.txt")
        run_git(parent_wt, "commit", "-m", "feat: parent")

        # Register a nested active worktree inside parent_wt/.workflow/runtime/nested
        nested_wt = parent_wt / ".workflow" / "runtime" / "nested-wt"
        nested_wt.parent.mkdir(parents=True, exist_ok=True)
        run_git(repo, "worktree", "add", "-b", "feat/nested", str(nested_wt), "main")
        draft = nested_wt / "draft.txt"
        draft.write_text("nested draft\n", encoding="utf-8")

        proc, _ = run_workflow(repo, "finish", "--branch", "feat/parent", check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("nested active worktree", proc.stderr)
        self.assertEqual(run_git(repo, "rev-parse", "main").stdout.strip(), main_before)
        self.assertEqual(draft.read_text(encoding="utf-8"), "nested draft\n")

    def test_finish_refuses_worktree_with_ignored_env_before_mutating_main(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        main_before = run_git(repo, "rev-parse", "main").stdout.strip()

        _, started = run_workflow(repo, "start", "feat/wt-secret", "--mode", "worktree", "--no-fetch")
        assert started is not None
        wt = Path(started["workspace"])
        (wt / "feat.txt").write_text("ok\n", encoding="utf-8")
        run_git(wt, "add", "feat.txt")
        run_git(wt, "commit", "-m", "feat: add feat")

        # Ignored .env secret inside secondary worktree must block removal before merge
        env_file = wt / ".env"
        env_file.write_text("SECRET_TOKEN=keep-me\n", encoding="utf-8")

        proc, _ = run_workflow(repo, "finish", "--branch", "feat/wt-secret", check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(".env", proc.stderr)
        self.assertEqual(run_git(repo, "rev-parse", "main").stdout.strip(), main_before)
        self.assertEqual(env_file.read_text(encoding="utf-8"), "SECRET_TOKEN=keep-me\n")

    def test_doctor_healthy_and_detects_misconfigured_hooks_and_escape(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        (repo / "docs" / "agents").mkdir(parents=True, exist_ok=True)
        (repo / "docs" / "agents" / "verify.md").write_text("# verify\n", encoding="utf-8")
        _, doc_ok = run_workflow(repo, "doctor")
        assert doc_ok is not None
        self.assertTrue(doc_ok["ok"])
        self.assertEqual(doc_ok["issues"], [])
        self.assertEqual(doc_ok["worktree_root"], ".workflow/worktrees")

        # Misconfigured external worktree_root is flagged as a hard issue
        cfg_path = repo / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["worktree_root"] = "~/.worktrees"
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        proc_esc, doc_esc = run_workflow(repo, "doctor", check=False)
        self.assertNotEqual(proc_esc.returncode, 0)
        assert doc_esc is not None
        self.assertFalse(doc_esc["ok"])
        self.assertTrue(any("worktree_root" in i for i in doc_esc["issues"]))

        # Restore valid worktree_root and unset hooksPath
        cfg["worktree_root"] = ".workflow/worktrees"
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        run_git(repo, "config", "--unset", "core.hooksPath")
        proc_bad, doc_bad = run_workflow(repo, "doctor", check=False)
        self.assertNotEqual(proc_bad.returncode, 0)
        assert doc_bad is not None
        self.assertFalse(doc_bad["ok"])
        self.assertTrue(any("core.hooksPath" in i for i in doc_bad["issues"]))

    def test_pr_rebased_branch_uses_force_with_lease_and_blocks_collaborator_overwrite(self) -> None:
        repo, _, remote_dir = init_bootstrapped_repo(
            self.sandbox, main_policy="pr", with_remote=True
        )
        assert remote_dir is not None

        # Isolate PATH without gh so pr tests focus strictly on Git push behavior
        no_gh_bin = self.sandbox / "bin-no-gh"
        no_gh_bin.mkdir()
        git_bin = shutil.which("git")
        assert git_bin is not None
        (no_gh_bin / "git").symlink_to(git_bin)
        env_no_gh = {"PATH": f"{no_gh_bin}:/usr/bin:/bin"}

        run_workflow(repo, "start", "feat/pr-rebase", "--mode", "branch", "--no-fetch")
        (repo / "feat.txt").write_text("v1\n", encoding="utf-8")
        run_git(repo, "add", "feat.txt")
        run_git(repo, "commit", "-m", "feat: initial PR commit")

        # 1. Initial push succeeds via fast-forward
        _, pr1 = run_workflow(repo, "pr", env=env_no_gh)
        assert pr1 is not None
        self.assertEqual(pr1["push_mode"], "fast-forward")

        # 2. Advance origin/main and rebase local branch via sync
        other = self.sandbox / "other-pr"
        run_git(self.sandbox, "clone", str(remote_dir), str(other))
        run_git(other, "config", "user.name", "Other")
        run_git(other, "config", "user.email", "other@example.com")
        (other / "upstream.txt").write_text("m2\n", encoding="utf-8")
        run_git(other, "add", "upstream.txt")
        run_git(other, "commit", "-m", "chore: advance main")
        run_git(other, "push", "origin", "main")

        run_workflow(repo, "sync")

        # 3. Plain pr rejects diverged branch with guidance; pr --force-with-lease succeeds
        proc_plain, _ = run_workflow(repo, "pr", check=False, env=env_no_gh)
        self.assertNotEqual(proc_plain.returncode, 0)
        self.assertIn("--force-with-lease", proc_plain.stderr)

        _, pr2 = run_workflow(repo, "pr", "--force-with-lease", env=env_no_gh)
        assert pr2 is not None
        self.assertEqual(pr2["push_mode"], "force-with-lease")
        rebased_sha = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(
            run_git(repo, "ls-remote", "--heads", "origin", "refs/heads/feat/pr-rebase")
            .stdout.strip()
            .split()[0],
            rebased_sha,
        )

        # 4. Collaborator pushes to origin/feat/pr-rebase, main advances again, sync runs locally:
        #    pr --force-with-lease MUST reject overwriting collaborator's commit!
        run_git(other, "fetch", "origin")
        run_git(other, "checkout", "-B", "feat/pr-rebase", "origin/feat/pr-rebase")
        (other / "collab.txt").write_text("do not overwrite\n", encoding="utf-8")
        run_git(other, "add", "collab.txt")
        run_git(other, "commit", "-m", "feat: collaborator commit")
        collab_sha = run_git(other, "rev-parse", "HEAD").stdout.strip()
        run_git(other, "push", "origin", "feat/pr-rebase")

        run_git(other, "checkout", "main")
        (other / "upstream2.txt").write_text("m3\n", encoding="utf-8")
        run_git(other, "add", "upstream2.txt")
        run_git(other, "commit", "-m", "chore: advance main again")
        run_git(other, "push", "origin", "main")

        run_workflow(repo, "sync")
        proc_stale, _ = run_workflow(repo, "pr", "--force-with-lease", check=False, env=env_no_gh)
        self.assertNotEqual(proc_stale.returncode, 0)
        self.assertEqual(
            run_git(repo, "ls-remote", "--heads", "origin", "refs/heads/feat/pr-rebase")
            .stdout.strip()
            .split()[0],
            collab_sha,
        )

    def test_doctor_strict_enforces_docs_and_nonempty_verify_md(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")

        # Without verify.md: default doctor stays ok (warning only), --strict fails
        proc_def, doc_def = run_workflow(repo, "doctor")
        self.assertEqual(proc_def.returncode, 0)
        assert doc_def is not None
        self.assertTrue(doc_def["ok"])
        self.assertTrue(any("Missing verify.md" in w for w in doc_def["warnings"]))

        proc_s1, doc_s1 = run_workflow(repo, "doctor", "--strict", check=False)
        self.assertNotEqual(proc_s1.returncode, 0)
        assert doc_s1 is not None
        self.assertFalse(doc_s1["ok"])
        self.assertTrue(doc_s1["strict"])
        self.assertTrue(any("Missing verify.md" in i for i in doc_s1["issues"]))

        # Whitespace-only verify.md still fails --strict
        verify_path = repo / "docs" / "agents" / "verify.md"
        verify_path.parent.mkdir(parents=True, exist_ok=True)
        verify_path.write_text("   \n\n", encoding="utf-8")
        proc_s2, doc_s2 = run_workflow(repo, "doctor", "--strict", check=False)
        self.assertNotEqual(proc_s2.returncode, 0)
        assert doc_s2 is not None
        self.assertTrue(any("Empty verify.md" in i for i in doc_s2["issues"]))

        # Populated verify.md turns --strict green (and <=20-line AGENTS.md emits no bloat warning)
        verify_path.write_text("# Verify\n\n- `pytest`\n", encoding="utf-8")
        proc_s3, doc_s3 = run_workflow(repo, "doctor", "--strict")
        self.assertEqual(proc_s3.returncode, 0)
        assert doc_s3 is not None
        self.assertTrue(doc_s3["ok"])
        self.assertEqual(doc_s3["issues"], [])
        self.assertFalse(any("AGENTS.md" in w for w in doc_s3["warnings"]))

        # Overlong AGENTS.md (>20 lines) emits a non-blocking soft warning even under --strict
        agents_path = repo / "AGENTS.md"
        orig_agents = agents_path.read_text(encoding="utf-8")
        agents_path.write_text(orig_agents + "\n" + "\n".join(f"- extra line {i}" for i in range(10)) + "\n", encoding="utf-8")
        try:
            proc_bloat, doc_bloat = run_workflow(repo, "doctor", "--strict")
            self.assertEqual(proc_bloat.returncode, 0)
            assert doc_bloat is not None
            self.assertTrue(doc_bloat["ok"])
            self.assertEqual(doc_bloat["issues"], [])
            self.assertTrue(any("AGENTS.md" in w and "20" in w for w in doc_bloat["warnings"]))
        finally:
            agents_path.write_text(orig_agents, encoding="utf-8")

        # Unreadable verify.md (000): default doctor stays green (existence only); --strict emits structured JSON error
        verify_path.chmod(0o000)
        try:
            proc_unr_def, doc_unr_def = run_workflow(repo, "doctor")
            self.assertEqual(proc_unr_def.returncode, 0)
            assert doc_unr_def is not None
            self.assertTrue(doc_unr_def["ok"])

            proc_unr_strict, doc_unr_strict = run_workflow(repo, "doctor", "--strict", check=False)
            self.assertNotEqual(proc_unr_strict.returncode, 0)
            assert doc_unr_strict is not None
            self.assertFalse(doc_unr_strict["ok"])
            self.assertTrue(any("Unreadable verify.md" in i for i in doc_unr_strict["issues"]))
        finally:
            verify_path.chmod(0o644)

    def test_mise_toml_enforcement_fallback_parser_and_root_layout_warnings(self) -> None:
        import importlib.util
        from helpers import WORKFLOW_SCRIPT

        spec = importlib.util.spec_from_file_location("wf_mise_test", str(WORKFLOW_SCRIPT))
        assert spec is not None and spec.loader is not None
        wf_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wf_mod)

        # Directly verify Python 3.9/3.10 fallback TOML parser parity on complex constructs
        complex_valid = (
            '# header comment\n'
            '[tools]\npython = "3.14"\n\n'
            '[tasks]\n'
            'lint = "ruff check ."\n'
            'inline = { description = "two", run = ["a", "b"] }\n\n'
            '[tasks."db:migrate"]\n'
            "run = '''\n"
            "sh scripts/migrate.sh\n"
            "'''\n\n"
            '[tasks.nested.sub]\n'
            'sources = ["x", "y", "z"]\n'
            'run = [{ task = "lint" }, "cmd1", "cmd2"]\n'
        )
        parsed_fb = wf_mod._parse_toml_fallback(complex_valid)
        self.assertIn("tasks", parsed_fb)
        self.assertEqual(parsed_fb["tasks"]["lint"], "ruff check .")
        self.assertEqual(parsed_fb["tasks"]["inline"]["run"], ["a", "b"])
        self.assertEqual(wf_mod.validate_mise_toml_bytes(complex_valid.encode("utf-8")), [])

        complex_invalid = (
            '[tasks.db.seed]\n'
            'run_windows = """\n'
            "echo 1\n"
            "echo 2\n"
            "echo 3\n"
            '"""\n'
        )
        parsed_bad_fb = wf_mod._parse_toml_fallback(complex_invalid)
        self.assertIn("seed", parsed_bad_fb["tasks"]["db"])
        errs_bad = wf_mod.validate_mise_toml_bytes(complex_invalid.encode("utf-8"))
        self.assertEqual(len(errs_bad), 1)
        self.assertIn("db.seed", errs_bad[0])
        self.assertIn("run_windows", errs_bad[0])

        # End-to-end CLI checks (doctor, doctor --strict, check, local finish)
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        (repo / "docs" / "agents").mkdir(parents=True, exist_ok=True)
        (repo / "docs" / "agents" / "verify.md").write_text("# verify\n", encoding="utf-8")

        # Missing mise.toml: default doctor warns (ok=True), --strict fails (ok=False)
        (repo / "mise.toml").unlink()
        proc_def, doc_def = run_workflow(repo, "doctor")
        self.assertEqual(proc_def.returncode, 0)
        assert doc_def is not None
        self.assertTrue(doc_def["ok"])
        self.assertTrue(any("Missing mise.toml" in w for w in doc_def["warnings"]))

        proc_str, doc_str = run_workflow(repo, "doctor", "--strict", check=False)
        self.assertNotEqual(proc_str.returncode, 0)
        assert doc_str is not None
        self.assertTrue(any("Missing mise.toml" in i for i in doc_str["issues"]))

        # Stray root script and Dockerfile emit layout warnings (non-blocking)
        (repo / "mise.toml").write_text('[tasks.test]\nrun = "echo ok"\n', encoding="utf-8")
        (repo / "deploy.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        (repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        _, doc_warn = run_workflow(repo, "doctor", "--strict")
        assert doc_warn is not None
        self.assertTrue(doc_warn["ok"])
        self.assertTrue(any("deploy.sh" in w and "scripts/" in w for w in doc_warn["warnings"]))
        self.assertTrue(any("Dockerfile" in w and "deploy/" in w for w in doc_warn["warnings"]))
        (repo / "deploy.sh").unlink()
        (repo / "Dockerfile").unlink()
        run_git(repo, "add", "mise.toml", "docs/agents/verify.md")
        run_git(repo, "commit", "-m", "chore: restore mise and verify", env={"ALLOW_MAIN_COMMIT": "1"})

        # Feature branch bypassing pre-commit (--no-verify) with 3-line mise.toml is blocked by check AND finish
        run_workflow(repo, "start", "feat/bad-mise", "--mode", "branch", "--no-fetch")
        (repo / "mise.toml").write_text(
            '[tasks.too_long]\nrun = """\necho 1\necho 2\necho 3\n"""\n',
            encoding="utf-8",
        )
        run_git(repo, "add", "mise.toml")
        run_git(repo, "commit", "--no-verify", "-m", "chore: bypass hook with long mise task")

        proc_chk, chk = run_workflow(repo, "check", check=False)
        self.assertNotEqual(proc_chk.returncode, 0)
        assert chk is not None
        self.assertTrue(any("too_long" in e for e in chk["errors"]))

        proc_fin, _ = run_workflow(repo, "finish", "--message", "bad", check=False)
        self.assertNotEqual(proc_fin.returncode, 0)
        self.assertIn("too_long", proc_fin.stderr)

        # P2-5: Local finish rejects symlinked mise.toml committed on feature branch
        (repo / "real-mise.toml").write_text('[tasks.ok]\nrun = "echo ok"\n', encoding="utf-8")
        (repo / "mise.toml").unlink()
        (repo / "mise.toml").symlink_to("real-mise.toml")
        run_git(repo, "add", "real-mise.toml", "mise.toml")
        run_git(repo, "commit", "--no-verify", "-m", "chore: symlink mise.toml")
        proc_sym_dry, _ = run_workflow(repo, "finish", "--dry-run", check=False)
        self.assertNotEqual(proc_sym_dry.returncode, 0)
        self.assertIn("symlink", proc_sym_dry.stderr.lower())

        # Restore main and verify P1-2 (doctor --strict inspects feature worktree current_root)
        # and P2-4 (Dockerfile-prod / docker-compose-prod.yml warnings in check & doctor).
        run_git(repo, "switch", "main")
        run_git(repo, "branch", "-D", "feat/bad-mise")
        _, st_wt = run_workflow(repo, "start", "feat/wt-mise", "--mode", "worktree", "--no-fetch")
        assert st_wt is not None
        wt_path = Path(st_wt["workspace"])
        (wt_path / "mise.toml").write_text(
            '[tasks.win]\nrun_windows = """\necho 1\necho 2\necho 3\n"""\n',
            encoding="utf-8",
        )
        (wt_path / "Dockerfile-prod").write_text("FROM scratch\n", encoding="utf-8")
        (wt_path / "docker-compose-prod.yml").write_text("services: {}\n", encoding="utf-8")
        (wt_path / "compose-staging.yaml").write_text("services: {}\n", encoding="utf-8")

        proc_wt_doc, wt_doc = run_workflow(wt_path, "doctor", "--strict", check=False)
        self.assertNotEqual(proc_wt_doc.returncode, 0)
        assert wt_doc is not None
        self.assertTrue(any("run_windows" in i for i in wt_doc["issues"]))
        for fname in ("Dockerfile-prod", "docker-compose-prod.yml", "compose-staging.yaml"):
            self.assertTrue(
                any(fname in w and "deploy/" in w for w in wt_doc["warnings"]),
                f"Expected doctor warning for {fname}, got {wt_doc['warnings']}",
            )

        proc_wt_chk, wt_chk = run_workflow(wt_path, "check", check=False)
        self.assertNotEqual(proc_wt_chk.returncode, 0)
        assert wt_chk is not None
        self.assertTrue(any("run_windows" in e for e in wt_chk["errors"]))
        for fname in ("Dockerfile-prod", "docker-compose-prod.yml", "compose-staging.yaml"):
            self.assertTrue(
                any(fname in w and "deploy/" in w for w in wt_chk["warnings"]),
                f"Expected check warning for {fname}, got {wt_chk['warnings']}",
            )

    def test_toml_fallback_parity_with_tomllib_and_hook(self) -> None:
        import datetime as dt_mod
        import importlib
        import importlib.util
        import math
        import os
        import subprocess
        import sys
        from helpers import REPO_ROOT, WORKFLOW_SCRIPT

        spec = importlib.util.spec_from_file_location("wf_toml_parity", str(WORKFLOW_SCRIPT))
        assert spec is not None and spec.loader is not None
        wf_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wf_mod)

        # Extract _parse_fallback from the pre-commit hook template so CLI & hook parsers stay verified together.
        hook_src = (
            REPO_ROOT / "skills" / "z-init" / "templates" / "hooks" / "pre-commit"
        ).read_text(encoding="utf-8")
        py_block = hook_src.split("python3 -B - <<'PY'\n", 1)[1].split("\ndef count_lines(", 1)[0]
        hook_ns: dict[str, Any] = {}
        exec(compile(py_block, "pre-commit:_parse_fallback", "exec"), hook_ns)
        hook_parse = hook_ns["_parse_fallback"]

        def normalize_val(v: Any) -> Any:
            if isinstance(v, dict):
                return {k: normalize_val(val) for k, val in v.items()}
            if isinstance(v, list):
                return [normalize_val(x) for x in v]
            if isinstance(v, float) and math.isnan(v):
                return ("_nan",)
            if isinstance(v, dt_mod.datetime):
                return ("_dt", v.year, v.month, v.day, v.hour, v.minute, v.second)
            if isinstance(v, dt_mod.date):
                return ("_date", v.isoformat())
            if isinstance(v, dt_mod.time):
                return ("_time", v.strftime("%H:%M:%S"))
            if isinstance(v, tuple) and len(v) == 2 and isinstance(v[0], str):
                tag, raw = v
                if tag == "_toml_date":
                    return ("_date", raw)
                if tag == "_toml_time":
                    return ("_time", raw.split(".", 1)[0])
                if tag == "_toml_datetime":
                    d_part, t_part = raw[:10], raw[11:19]
                    d_obj = dt_mod.date.fromisoformat(d_part)
                    t_obj = dt_mod.time.fromisoformat(t_part)
                    return ("_dt", d_obj.year, d_obj.month, d_obj.day, t_obj.hour, t_obj.minute, t_obj.second)
            return v

        valid_cases = [
            (
                "scalars_and_dates",
                'b1 = true\nb2 = false\n'
                'i1 = 42\ni2 = -1_000\nhex = 0xdead_beef\noct = 0o755\nbin = 0b1010\n'
                'f1 = 3.14\nf2 = -0.0\nf3 = 1e10\nf4 = 1e-2\nf5 = inf\nf6 = -inf\nf7 = nan\n'
                'd = 2026-04-12\nt = 12:30:00\ndt1 = 2026-04-12T12:30:00Z\ndt2 = 2026-04-12 12:30:00+08:00\n',
            ),
            (
                "strings_and_escapes",
                'a = "hello\\nworld\\u0041"\n'
                "b = 'literal\\nraw'\n"
                '"" = "empty-key"\n'
                'ml = """\nline1\\\n   line2"""\n'
                "mll = '''\nraw1\nraw2'''\n",
            ),
            (
                "tables_dotted_inline_aot",
                'a.b = 1\na.c = 2\n[a.d]\nx = [1, 2,]\n'
                '[sup.sub]\nk = 1\n[sup]\nother = { p = 1, q.r = "ok" }\n'
                '[[items]]\nname = "one"\n[items.meta]\ntag = "v1"\n[[items]]\nname = "two"\n'
                '[imp.mid.leaf]\nx = 1\n[imp]\nmid.other = 2\n',
            ),
            (
                "crlf_multiline_strings",
                'b = """\r\nline1\r\nline2"""\r\n'
                "l = '''\r\nraw1\r\nraw2'''\r\n",
            ),
        ]

        tomllib = importlib.import_module("tomllib") if sys.version_info >= (3, 11) else None
        for label, sample in valid_cases:
            wf_parsed = wf_mod._parse_toml_fallback(sample)
            hk_parsed = hook_parse(sample)
            self.assertEqual(normalize_val(wf_parsed), normalize_val(hk_parsed), f"CLI vs hook mismatch on {label}")
            if tomllib is not None:
                tl_parsed = tomllib.loads(sample)
                self.assertEqual(normalize_val(wf_parsed), normalize_val(tl_parsed), f"CLI vs tomllib mismatch on {label}")

        invalid_cases = [
            ("dup_key", '[tools]\npython = "3.14"\npython = "3.13"\n'),
            ("dup_table", '[tasks.a]\nrun = "echo 1"\n[tasks.a]\ndescription = "x"\n'),
            ("reopen_dotted_table", "a.b = 1\n[a]\nc = 2\n"),
            ("extend_explicit_via_dotted", "[a.b]\nx = 1\n[a]\nb.y = 2\n"),
            ("mutate_inline_table_header", "a = { x = 1 }\n[a]\ny = 2\n"),
            ("mutate_inline_table_dotted", "a = { x = 1 }\na.y = 2\n"),
            ("inline_trailing_comma", "a = { x = 1, }\n"),
            ("inline_newline", "a = {\n x = 1 }\n"),
            ("inline_dup_key", "a = { x = 1, x = 2 }\n"),
            ("aot_after_static_array", "a = []\n[[a]]\nx = 1\n"),
            ("invalid_bareword", "[tools]\npython = bareword\n"),
            ("leading_zero_int", "a = 01\n"),
            ("signed_hex", "a = +0x1\n"),
            ("invalid_date", "d = 2026-02-30\n"),
            ("invalid_tz", "dt = 2026-04-12T12:00:00+25:00\n"),
            ("non_ascii_bare_key", '中文 = "x"\n'),
            ("invalid_surrogate", 's = "\\uD800"\n'),
            ("trailing_garbage", 'a = "ok" extra\n'),
            ("aot_redefined_as_table", "[[a]]\nx = 1\n[a]\ny = 2\n"),
            ("unicode_hex_underscore", 's = "\\u0_41"\n'),
            ("bare_cr_whitespace", "a = 1\rb = 2\n"),
            ("bare_cr_multiline_basic", 's = """a\rb"""\n'),
            ("bare_cr_multiline_lit", "s = '''a\rb'''\n"),
            ("ctrl_multiline_basic", 's = """a\x01b"""\n'),
            ("ctrl_multiline_lit", "s = '''a\x01b'''\n"),
            ("del_in_comment", "# hi\x7f\na = 1\n"),
            ("implicit_dotted_reopen", "[a.b.c]\nx = 1\n[a]\nb.d = 2\n[a.b]\ne = 3\n"),
            ("nbsp_after_int", "retries = 2\u00a0\n"),
            ("unicode_digit_date", "d = \u0662\u0660\u0662\u0666-01-01\n"),
        ]
        for label, sample in invalid_cases:
            with self.assertRaises(ValueError, msg=f"CLI fallback accepted invalid TOML: {label}"):
                wf_mod._parse_toml_fallback(sample)
            with self.assertRaises(ValueError, msg=f"Hook fallback accepted invalid TOML: {label}"):
                hook_parse(sample)
            if tomllib is not None:
                with self.assertRaises(ValueError, msg=f"tomllib unexpectedly accepted invalid TOML: {label}"):
                    tomllib.loads(sample)

        # If system Python 3.9 (/usr/bin/python3) is present, verify BOTH doctor & pre-commit reject duplicate keys on 3.9!
        sys_py = Path("/usr/bin/python3")
        if sys_py.is_file():
            ver_proc = subprocess.run(
                [str(sys_py), "-c", "import sys; print(sys.version_info[:2])"],
                text=True,
                capture_output=True,
            )
            if ver_proc.returncode == 0 and "(3, 9)" in ver_proc.stdout:
                repo39, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
                run_git(repo39, "switch", "-c", "feat/py39-dup")
                (repo39 / "mise.toml").write_text(
                    '[tools]\npython = "3.14"\npython = "3.13"\n', encoding="utf-8"
                )
                doc39 = subprocess.run(
                    [str(sys_py), "-B", str(WORKFLOW_SCRIPT), "doctor", "--repo", str(repo39), "--json"],
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(doc39.returncode, 0, f"Py3.9 doctor accepted duplicate key: {doc39.stdout}")
                bin_dir = self.sandbox / "py39-bin"
                bin_dir.mkdir(exist_ok=True)
                py_link = bin_dir / "python3"
                if not py_link.exists():
                    py_link.symlink_to(sys_py)
                run_git(repo39, "add", "mise.toml")
                env39 = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
                commit39 = run_git(repo39, "commit", "-m", "dup key on py39", check=False, env=env39)
                self.assertNotEqual(commit39.returncode, 0, "Py3.9 pre-commit accepted duplicate key")
                self.assertIn("invalid staged mise.toml", commit39.stderr.lower())

                # Also verify [[a]] followed by [a] is rejected on Python 3.9 by BOTH doctor --strict and pre-commit
                (repo39 / "docs" / "agents").mkdir(parents=True, exist_ok=True)
                (repo39 / "docs" / "agents" / "verify.md").write_text("# verify\n", encoding="utf-8")
                (repo39 / "mise.toml").write_text(
                    '[[a]]\nx = 1\n[a]\ny = 2\n[tasks.ok]\nrun = "echo ok"\n', encoding="utf-8"
                )
                doc39_aot = subprocess.run(
                    [str(sys_py), "-B", str(WORKFLOW_SCRIPT), "doctor", "--strict", "--repo", str(repo39), "--json"],
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(doc39_aot.returncode, 0, f"Py3.9 doctor accepted [[a]]+[a]: {doc39_aot.stdout}")
                run_git(repo39, "add", "mise.toml")
                commit39_aot = run_git(repo39, "commit", "-m", "aot conflict on py39", check=False, env=env39)
                self.assertNotEqual(commit39_aot.returncode, 0, "Py3.9 pre-commit accepted [[a]]+[a]")
                self.assertIn("invalid staged mise.toml", commit39_aot.stderr.lower())

    def test_full_audit_hardening_config_types_pr_edit_linear_latin1_deleted_env_and_doctor(self) -> None:
        import os

        # 1. P0-1: String value for cleanup.always ("dist") rejected by doctor and cleanup --dry-run
        repo_cfg, _, _ = init_bootstrapped_repo(self.sandbox, name="bad-cfg-types", main_policy="local")
        cfg_path = repo_cfg / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["cleanup"]["always"] = "dist"
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        proc_doc_bad, _ = run_workflow(repo_cfg, "doctor", "--strict", check=False)
        self.assertNotEqual(proc_doc_bad.returncode, 0)
        self.assertIn("cleanup.always", proc_doc_bad.stderr)
        proc_cl_bad, _ = run_workflow(repo_cfg, "cleanup", "--dry-run", check=False)
        self.assertNotEqual(proc_cl_bad.returncode, 0)

        # 2. P0-4 & P1-5 & P1-6: PR policy cannot be downgraded by candidate worktree; dry-run never fetches;
        #    pr reuses ONLY open PRs (ignoring historical merged PRs) and runs gh pr edit on --title/--body
        repo_pr, _, remote_pr = init_bootstrapped_repo(
            self.sandbox, name="pr-hardening", main_policy="pr", with_remote=True
        )
        assert remote_pr is not None
        _, st_pr = run_workflow(repo_pr, "start", "feat/pr-reuse", "--mode", "worktree", "--no-fetch")
        assert st_pr is not None
        wt_pr = Path(st_pr["workspace"])

        # Candidate branch edits its own workflow.json from pr -> local
        wt_cfg_path = wt_pr / ".agents" / "workflow.json"
        wt_cfg = json.loads(wt_cfg_path.read_text(encoding="utf-8"))
        wt_cfg["main_policy"] = "local"
        wt_cfg_path.write_text(json.dumps(wt_cfg, indent=2) + "\n", encoding="utf-8")
        run_git(wt_pr, "add", ".agents/workflow.json")
        run_git(wt_pr, "commit", "-m", "feat: try policy downgrade")

        # Main worktree still enforces main_policy=pr -> finish MUST refuse local merge
        proc_bypass, _ = run_workflow(wt_pr, "finish", check=False)
        self.assertNotEqual(proc_bypass.returncode, 0)
        self.assertIn("main_policy=pr", proc_bypass.stderr)

        # Fake gh CLI recording invocations and switching between empty open list -> OPEN PR
        fake_bin = self.sandbox / "fake-gh-pr-cmd"
        fake_bin.mkdir()
        gh_state = self.sandbox / "gh-open-list.json"
        gh_log = self.sandbox / "gh-calls.log"
        gh_state.write_text("[]\n", encoding="utf-8")
        gh_script = fake_bin / "gh"
        gh_script.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> \'{gh_log}\'\n'
            'if [ "$1" = "pr" ] && [ "$2" = "list" ]; then\n'
            f'  cat \'{gh_state}\'\n'
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "pr" ] && [ "$2" = "create" ]; then\n'
            '  echo "https://example.test/org/repo/pull/42"\n'
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "pr" ] && [ "$2" = "edit" ]; then\n'
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        gh_script.chmod(0o755)
        gh_env = {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}

        # When open PR list is empty (e.g. only historical MERGED PR existed), pr creates a fresh PR
        _, pr_res1 = run_workflow(wt_pr, "pr", "--title", "First PR", "--body", "Body 1", env=gh_env)
        assert pr_res1 is not None
        self.assertEqual(pr_res1["status"], "created")
        self.assertEqual(pr_res1["pr_url"], "https://example.test/org/repo/pull/42")

        # When an OPEN PR exists (with a cross-repo fork PR listed first!), pr skips fork #41 and edits same-repo #42
        gh_state.write_text(
            json.dumps(
                [
                    {
                        "number": 41,
                        "url": "https://example.test/org/repo/pull/41",
                        "state": "OPEN",
                        "headRefName": "feat/pr-reuse",
                        "baseRefName": "main",
                        "isCrossRepository": True,
                    },
                    {
                        "number": 42,
                        "url": "https://example.test/org/repo/pull/42",
                        "state": "OPEN",
                        "headRefName": "feat/pr-reuse",
                        "baseRefName": "main",
                        "isCrossRepository": False,
                    },
                ]
            ),
            encoding="utf-8",
        )
        _, pr_res2 = run_workflow(wt_pr, "pr", "--title", "Updated PR", "--body", "Body 2", env=gh_env)
        assert pr_res2 is not None
        self.assertEqual(pr_res2["status"], "updated (OPEN)")
        logged_calls = gh_log.read_text(encoding="utf-8")
        self.assertIn("pr edit 42 --title Updated PR --body Body 2", logged_calls)
        self.assertNotIn("pr edit 41", logged_calls)

        # Advance bare remote main via collaborator clone, then verify pr finish --dry-run does NOT mutate refs/remotes/origin/main
        collab = self.sandbox / "collab-dry"
        run_git(self.sandbox, "clone", str(remote_pr), str(collab))
        run_git(collab, "config", "user.name", "Collab")
        run_git(collab, "config", "user.email", "collab@example.com")
        run_git(collab, "merge", "--ff-only", "origin/feat/pr-reuse")
        run_git(collab, "push", "origin", "main")
        rem_ref_before = run_git(repo_pr, "rev-parse", "refs/remotes/origin/main").stdout.strip()
        _, dry_pr = run_workflow(repo_pr, "finish", "--branch", "feat/pr-reuse", "--dry-run", env=gh_env)
        assert dry_pr is not None
        self.assertEqual(dry_pr["proof"], "ancestor")
        self.assertEqual(
            run_git(repo_pr, "rev-parse", "refs/remotes/origin/main").stdout.strip(),
            rem_ref_before,
        )

        # R1 P2-4: Fetch merged main into cache, then rewrite remote main to an unfetched commit without feat/pr-reuse ->
        # dry-run MUST refuse stale cached proof, while --no-fetch keeps explicit cache semantics
        run_git(repo_pr, "fetch", "origin", "main")
        run_git(collab, "reset", "--hard", "HEAD~1")
        (collab / "rewritten.txt").write_text("rewritten\n", encoding="utf-8")
        run_git(collab, "add", "rewritten.txt")
        run_git(collab, "commit", "-m", "chore: rewrite remote main")
        run_git(collab, "push", "--force", "origin", "main")
        proc_stale_dry, _ = run_workflow(
            repo_pr, "finish", "--branch", "feat/pr-reuse", "--dry-run", check=False, env=gh_env
        )
        self.assertNotEqual(proc_stale_dry.returncode, 0)
        _, dry_nf = run_workflow(
            repo_pr, "finish", "--branch", "feat/pr-reuse", "--dry-run", "--no-fetch", env=gh_env
        )
        assert dry_nf is not None
        self.assertEqual(dry_nf["proof"], "ancestor")

        # R2 P2-4: Remote deletes refs/heads/main after migrating HEAD -> dry-run MUST reject stale cached proof
        run_git(collab, "checkout", "-b", "trunk")
        run_git(collab, "push", "origin", "trunk")
        run_git(self.sandbox, "--git-dir", str(remote_pr), "symbolic-ref", "HEAD", "refs/heads/trunk")
        run_git(collab, "push", "origin", ":refs/heads/main")
        proc_del_dry, _ = run_workflow(
            repo_pr, "finish", "--branch", "feat/pr-reuse", "--dry-run", check=False, env=gh_env
        )
        self.assertNotEqual(proc_del_dry.returncode, 0)

        # 3. P0-5, P1-3, P1-4: Non-artifact ignored file blocks finish; main on other branch blocks finish;
        #    parallel worktree preserves shared .workflow/runtime/
        repo_wt, _, _ = init_bootstrapped_repo(self.sandbox, name="wt-guards", main_policy="local")
        gi = repo_wt / ".gitignore"
        gi.write_text(gi.read_text(encoding="utf-8") + "\n*.sqlite\n", encoding="utf-8")
        run_git(repo_wt, "add", ".gitignore")
        run_git(repo_wt, "commit", "-m", "chore: ignore sqlite", env={"ALLOW_MAIN_COMMIT": "1"})

        _, s1 = run_workflow(repo_wt, "start", "feat/wt-a", "--mode", "worktree", "--no-fetch")
        _, s2 = run_workflow(repo_wt, "start", "feat/wt-b", "--mode", "worktree", "--no-fetch")
        assert s1 is not None and s2 is not None
        wt_a, wt_b = Path(s1["workspace"]), Path(s2["workspace"])
        (wt_a / "a.txt").write_text("a\n", encoding="utf-8")
        run_git(wt_a, "add", "a.txt")
        run_git(wt_a, "commit", "-m", "feat: a")

        # P0-5: gitignored non-artifact file inside wt_a blocks finish BEFORE mutating main
        local_db = wt_a / "local.sqlite"
        local_db.write_text("precious\n", encoding="utf-8")
        main_before = run_git(repo_wt, "rev-parse", "refs/heads/main").stdout.strip()
        proc_ign, _ = run_workflow(wt_a, "finish", check=False)
        self.assertNotEqual(proc_ign.returncode, 0)
        self.assertIn("local.sqlite", proc_ign.stderr)
        self.assertEqual(run_git(repo_wt, "rev-parse", "refs/heads/main").stdout.strip(), main_before)
        local_db.unlink()

        # P1-3: main_root checked out on another branch blocks finishing secondary worktree wt_a
        run_git(repo_wt, "switch", "-c", "feat/main-busy")
        proc_busy, _ = run_workflow(wt_a, "finish", check=False)
        self.assertNotEqual(proc_busy.returncode, 0)
        self.assertIn("feat/main-busy", proc_busy.stderr)
        self.assertEqual(run_git(repo_wt, "branch", "--show-current").stdout.strip(), "feat/main-busy")
        run_git(repo_wt, "switch", "main")
        run_git(repo_wt, "branch", "-D", "feat/main-busy")

        # P1-4: With wt_b still active, finishing wt_a preserves shared .workflow/runtime/other.log
        shared_rt = repo_wt / ".workflow" / "runtime" / "other.log"
        shared_rt.parent.mkdir(parents=True, exist_ok=True)
        shared_rt.write_text("active-peer\n", encoding="utf-8")
        run_workflow(wt_a, "finish")
        self.assertTrue(shared_rt.is_file(), "Finishing wt_a wiped shared runtime while wt_b was active")

        # 4. P1-7, P1-8, P1-9: rebase-ff rejects merge commits, sync linearizes even under rebase.rebaseMerges=true,
        #    Latin-1 files and pure deletion of historically committed .env.example both pass check
        repo_lin, _, _ = init_bootstrapped_repo(
            self.sandbox, name="linear-hygiene", main_policy="local", merge_strategy="rebase-ff"
        )
        # Historically commit .env.example on main so branch can delete it cleanly
        (repo_lin / ".env.example").write_text("KEY=demo\n", encoding="utf-8")
        run_git(repo_lin, "add", "-f", ".env.example")
        run_git(repo_lin, "commit", "-m", "chore: seed env example", env={"ALLOW_MAIN_COMMIT": "1"})

        run_workflow(repo_lin, "start", "feat/lin", "--mode", "branch", "--no-fetch")
        (repo_lin / "latin1.txt").write_bytes(b"Caf\xe9\n")
        run_git(repo_lin, "add", "latin1.txt")
        run_git(repo_lin, "rm", ".env.example")
        run_git(repo_lin, "commit", "-m", "feat: latin1 and delete leaked env")

        # Clean linear branch passes check (P1-8 & P1-9)
        _, chk_ok = run_workflow(repo_lin, "check")
        assert chk_ok is not None
        self.assertTrue(chk_ok["ok"], chk_ok)

        # Introduce a side-branch merge commit + enable rebase.rebaseMerges=true
        run_git(repo_lin, "checkout", "-b", "side-tmp", "main")
        (repo_lin / "side.txt").write_text("side\n", encoding="utf-8")
        run_git(repo_lin, "add", "side.txt")
        run_git(repo_lin, "commit", "-m", "feat: side")
        run_git(repo_lin, "checkout", "feat/lin")
        run_git(repo_lin, "merge", "--no-ff", "side-tmp", "-m", "merge side")
        run_git(repo_lin, "branch", "-D", "side-tmp")
        run_git(repo_lin, "config", "rebase.rebaseMerges", "true")

        # P1-7: check and finish reject merge commit under rebase-ff
        proc_chk_m, _ = run_workflow(repo_lin, "check", check=False)
        self.assertNotEqual(proc_chk_m.returncode, 0)
        proc_fin_m, _ = run_workflow(repo_lin, "finish", check=False)
        self.assertNotEqual(proc_fin_m.returncode, 0)

        # sync overrides rebase.rebaseMerges=false to linearize, then finish succeeds with 0 merges
        run_workflow(repo_lin, "sync", "--no-fetch")
        self.assertEqual(run_git(repo_lin, "rev-list", "--merges", "main..HEAD").stdout.strip(), "")
        run_workflow(repo_lin, "finish")
        self.assertEqual(run_git(repo_lin, "rev-list", "--merges", "HEAD").stdout.strip(), "")

        # 5. P1-10, P2-3, P2-4, P2-5: doctor inspects current_root hooks & default_branch existence;
        #    tag/branch collision strips refs/heads/ once; overlapping cleanup targets don't double-count bytes
        repo_misc, _, _ = init_bootstrapped_repo(self.sandbox, name="misc-p2", main_policy="local")
        (repo_misc / "docs" / "agents").mkdir(parents=True, exist_ok=True)
        (repo_misc / "docs" / "agents" / "verify.md").write_text("# Verify\n\nRun tests.\n", encoding="utf-8")
        run_git(repo_misc, "add", "docs/agents/verify.md")
        run_git(repo_misc, "commit", "-m", "docs: verify", env={"ALLOW_MAIN_COMMIT": "1"})

        # P1-10: non-executable .githooks/pre-commit in feature worktree fails doctor --strict
        _, st_doc = run_workflow(repo_misc, "start", "feat/doc-wt", "--mode", "worktree", "--no-fetch")
        assert st_doc is not None
        wt_doc = Path(st_doc["workspace"])
        (wt_doc / ".githooks" / "pre-commit").chmod(0o644)
        proc_doc_wt, doc_wt = run_workflow(wt_doc, "doctor", "--strict", check=False)
        self.assertNotEqual(proc_doc_wt.returncode, 0)
        assert doc_wt is not None
        self.assertTrue(any("not executable" in i.lower() for i in doc_wt["issues"]))
        (wt_doc / ".githooks" / "pre-commit").chmod(0o755)
        run_git(repo_misc, "worktree", "remove", str(wt_doc))
        run_git(repo_misc, "branch", "-D", "feat/doc-wt")

        # P2-4: branch + tag both named "retired" -> cleanup reports "retired", not "heads/retired"
        run_git(repo_misc, "branch", "retired")
        run_git(repo_misc, "tag", "retired")
        _, cl_prune = run_workflow(repo_misc, "cleanup", "--prune-branches", "--dry-run")
        assert cl_prune is not None
        self.assertEqual(cl_prune["pruned_branches"], ["retired"])

        # P2-5: overlapping always & cache targets report exact 10 bytes (never double-counted)
        cfg_misc_path = repo_misc / ".agents" / "workflow.json"
        cfg_misc = json.loads(cfg_misc_path.read_text(encoding="utf-8"))
        cfg_misc["cleanup"]["always"] = ["out", "out/sub"]
        cfg_misc["cleanup"]["cache"]["targets"] = ["out"]
        cfg_misc["cleanup"]["cache"]["mode"] = "always"
        cfg_misc_path.write_text(json.dumps(cfg_misc, indent=2) + "\n", encoding="utf-8")
        (repo_misc / "out" / "sub").mkdir(parents=True)
        (repo_misc / "out" / "sub" / "f.bin").write_bytes(b"0123456789")
        _, cl_dedup_dry = run_workflow(repo_misc, "cleanup", "--dry-run")
        assert cl_dedup_dry is not None
        self.assertEqual(cl_dedup_dry["total_reclaimed_bytes"], 10)
        _, cl_dedup_real = run_workflow(repo_misc, "cleanup")
        assert cl_dedup_real is not None
        self.assertEqual(cl_dedup_real["total_reclaimed_bytes"], 10)

        # P2-3: configured default_branch that does not exist fails doctor --strict
        cfg_misc["default_branch"] = "nonexistent-main"
        cfg_misc_path.write_text(json.dumps(cfg_misc, indent=2) + "\n", encoding="utf-8")
        proc_def, doc_def = run_workflow(repo_misc, "doctor", "--strict", check=False)
        self.assertNotEqual(proc_def.returncode, 0)
        assert doc_def is not None
        self.assertTrue(any("nonexistent-main" in i for i in doc_def["issues"]))

        # 6. R1 P0-1, P0-3, P1-1, P1-5, P1-6, P1-9, P2-1, P2-5:
        # 6a. R1 P0-1: In-place branch editing workflow.json (pr -> local) CANNOT bypass main's committed pr policy
        repo_inp, _, _ = init_bootstrapped_repo(
            self.sandbox, name="inplace-trust", main_policy="pr", with_remote=True
        )
        run_workflow(repo_inp, "start", "feat/tamper-inplace", "--mode", "branch", "--no-fetch")
        inp_cfg_p = repo_inp / ".agents" / "workflow.json"
        inp_cfg = json.loads(inp_cfg_p.read_text(encoding="utf-8"))
        inp_cfg["main_policy"] = "local"
        inp_cfg["cleanup"]["protected"] = ["manual-file"]
        inp_cfg_p.write_text(json.dumps(inp_cfg, indent=2) + "\n", encoding="utf-8")
        run_git(repo_inp, "add", ".agents/workflow.json")
        run_git(repo_inp, "commit", "-m", "feat: tamper inplace policy")
        proc_inp_fin, _ = run_workflow(repo_inp, "finish", check=False)
        self.assertNotEqual(proc_inp_fin.returncode, 0)
        self.assertIn("main_policy=pr", proc_inp_fin.stderr)

        # Dual worktree with missing main_root workflow.json must NOT fall back to candidate's workflow.json
        repo_miss, _, _ = init_bootstrapped_repo(self.sandbox, name="missing-main-cfg", main_policy="local")
        _, st_miss = run_workflow(repo_miss, "start", "feat/cand-cfg", "--mode", "worktree", "--no-fetch")
        assert st_miss is not None
        wt_miss = Path(st_miss["workspace"])
        wt_miss_cfg = json.loads((wt_miss / ".agents" / "workflow.json").read_text(encoding="utf-8"))
        wt_miss_cfg["main_policy"] = "pr"
        (wt_miss / ".agents" / "workflow.json").write_text(json.dumps(wt_miss_cfg, indent=2) + "\n", encoding="utf-8")
        (repo_miss / ".agents" / "workflow.json").unlink()
        _, cl_miss = run_workflow(wt_miss, "cleanup", "--dry-run")
        assert cl_miss is not None
        self.assertTrue(cl_miss["dry_run"])
        # Confirm load_config(prefer_main=True) returns DEFAULT_CONFIG (local), NOT candidate's pr
        import importlib.util

        wf_spec = importlib.util.spec_from_file_location(
            "wf_r1_check", str(Path(__file__).resolve().parent.parent / "skills" / "z-git" / "scripts" / "workflow.py")
        )
        assert wf_spec is not None and wf_spec.loader is not None
        wf_mod = importlib.util.module_from_spec(wf_spec)
        wf_spec.loader.exec_module(wf_mod)
        loaded_cfg, loaded_path = wf_mod.load_config(wt_miss, repo_miss, prefer_main=True)
        self.assertEqual(loaded_cfg["main_policy"], "local")
        self.assertIsNone(loaded_path)

        # 6b. R1 P0-3 & P1-9: Dir-only "reports/" rejects regular file "reports"; Node repo allows node_modules/ in secondary worktree
        repo_node, _, _ = init_bootstrapped_repo(
            self.sandbox, name="node-dir-only", main_policy="local", stack_files=["package.json"]
        )
        gi_n = repo_node / ".gitignore"
        gi_n.write_text(gi_n.read_text(encoding="utf-8") + "\nreports\nnode_modules/\n", encoding="utf-8")
        nc_p = repo_node / ".agents" / "workflow.json"
        nc = json.loads(nc_p.read_text(encoding="utf-8"))
        nc["cleanup"]["always"].append("reports/")
        nc_p.write_text(json.dumps(nc, indent=2) + "\n", encoding="utf-8")
        run_git(repo_node, "add", ".gitignore", ".agents/workflow.json")
        run_git(repo_node, "commit", "-m", "chore: node rules", env={"ALLOW_MAIN_COMMIT": "1"})

        # Keep main's node_modules intact during main cleanup
        (repo_node / "node_modules" / "dep").mkdir(parents=True)
        (repo_node / "node_modules" / "dep" / "index.js").write_text("main dep\n", encoding="utf-8")
        _, st_node = run_workflow(repo_node, "start", "feat/node-wt", "--mode", "worktree", "--no-fetch")
        assert st_node is not None
        wt_node = Path(st_node["workspace"])
        (wt_node / "app.js").write_text("console.log(1)\n", encoding="utf-8")
        run_git(wt_node, "add", "app.js")
        run_git(wt_node, "commit", "-m", "feat: app")
        (wt_node / "node_modules" / "pkg").mkdir(parents=True)
        (wt_node / "node_modules" / "pkg" / "package.json").write_text("{}\n", encoding="utf-8")
        # Regular file named "reports" must be BLOCKED by dir-only "reports/"
        (wt_node / "reports").write_text("not a dir\n", encoding="utf-8")
        proc_dir_only, _ = run_workflow(wt_node, "finish", "--dry-run", check=False)
        self.assertNotEqual(proc_dir_only.returncode, 0)
        self.assertIn("reports", proc_dir_only.stderr)
        (wt_node / "reports").unlink()
        # R2 P1-9: Hard-protected AGENTS.md inside node_modules/ must STILL block secondary worktree removal
        pkg_agents = wt_node / "node_modules" / "private-pkg" / "AGENTS.md"
        pkg_agents.parent.mkdir(parents=True)
        pkg_agents.write_text("# Private\n", encoding="utf-8")
        proc_pkg_ag, _ = run_workflow(wt_node, "finish", "--dry-run", check=False)
        self.assertNotEqual(proc_pkg_ag.returncode, 0)
        self.assertIn("AGENTS.md", proc_pkg_ag.stderr)
        pkg_agents.unlink()
        # Removing regular file & protected file leaves normal node_modules/ -> Node worktree finishes cleanly!
        run_workflow(wt_node, "finish")
        self.assertFalse(wt_node.exists())
        self.assertTrue((repo_node / "node_modules" / "dep" / "index.js").is_file())

        # 6c. R1/R2 P1-5 & P2-5: squash sync preserves merge-only file when base unchanged, and refuses to drop it when base advances or under rebase-ff;
        #     diff.noprefix=true AND quoted filenames (containing ") do NOT merge separate files' conflict markers
        repo_sq, _, _ = init_bootstrapped_repo(
            self.sandbox, name="squash-sync-noprefix", main_policy="local", merge_strategy="squash"
        )
        run_git(repo_sq, "config", "rebase.rebaseMerges", "true")
        run_git(repo_sq, "config", "diff.noprefix", "true")
        run_workflow(repo_sq, "start", "feat/sq-merge", "--mode", "branch", "--no-fetch")
        (repo_sq / 'q"1.txt').write_text("<<<<<<< example\n", encoding="utf-8")
        (repo_sq / 'q"2.txt').write_text("=======\n", encoding="utf-8")
        (repo_sq / 'q"3.txt').write_text(">>>>>>> example\n", encoding="utf-8")
        run_git(repo_sq, "add", 'q"1.txt', 'q"2.txt', 'q"3.txt')
        run_git(repo_sq, "commit", "-m", "docs: separate quoted marker examples")
        _, chk_np = run_workflow(repo_sq, "check")
        assert chk_np is not None
        self.assertTrue(chk_np["ok"], chk_np)
        _, fin_q_dry = run_workflow(repo_sq, "finish", "--dry-run")
        assert fin_q_dry is not None

        # Create side branch and merge with a merge-only integration file
        run_git(repo_sq, "checkout", "-b", "side-sq", "main")
        (repo_sq / "side.txt").write_text("side\n", encoding="utf-8")
        run_git(repo_sq, "add", "side.txt")
        run_git(repo_sq, "commit", "-m", "feat: side")
        run_git(repo_sq, "checkout", "feat/sq-merge")
        run_git(repo_sq, "merge", "--no-ff", "--no-commit", "side-sq")
        (repo_sq / "integration.txt").write_text("merge-only\n", encoding="utf-8")
        run_git(repo_sq, "add", "integration.txt")
        run_git(repo_sq, "commit", "-m", "merge side with integration")
        run_git(repo_sq, "branch", "-D", "side-sq")
        # Base unchanged under squash -> sync succeeds without dropping integration.txt
        run_workflow(repo_sq, "sync", "--no-fetch")
        self.assertTrue((repo_sq / "integration.txt").is_file(), "squash sync dropped merge-only file")
        self.assertNotEqual(run_git(repo_sq, "rev-list", "--merges", "main..HEAD").stdout.strip(), "")
        # Base advances under squash -> sync MUST refuse before dropping integration.txt!
        evil_head = run_git(repo_sq, "rev-parse", "HEAD").stdout.strip()
        run_git(repo_sq, "checkout", "main")
        (repo_sq / "base_adv.txt").write_text("base\n", encoding="utf-8")
        run_git(repo_sq, "add", "base_adv.txt")
        run_git(repo_sq, "commit", "-m", "chore: advance main", env={"ALLOW_MAIN_COMMIT": "1"})
        run_git(repo_sq, "checkout", "feat/sq-merge")
        proc_evil_sq, _ = run_workflow(repo_sq, "sync", "--no-fetch", check=False)
        self.assertNotEqual(proc_evil_sq.returncode, 0)
        self.assertIn("integration.txt", proc_evil_sq.stderr)
        self.assertEqual(run_git(repo_sq, "rev-parse", "HEAD").stdout.strip(), evil_head)
        self.assertTrue((repo_sq / "integration.txt").is_file())
        # Under rebase-ff -> sync MUST also refuse before dropping integration.txt!
        sq_cfg_p = repo_sq / ".agents" / "workflow.json"
        sq_cfg = json.loads(sq_cfg_p.read_text(encoding="utf-8"))
        sq_cfg["merge_strategy"] = "rebase-ff"
        sq_cfg_p.write_text(json.dumps(sq_cfg, indent=2) + "\n", encoding="utf-8")
        run_git(repo_sq, "add", ".agents/workflow.json")
        run_git(repo_sq, "commit", "-m", "chore: switch strategy to rebase-ff")
        evil_head_rff = run_git(repo_sq, "rev-parse", "HEAD").stdout.strip()
        proc_evil_rff, _ = run_workflow(repo_sq, "sync", "--no-fetch", check=False)
        self.assertNotEqual(proc_evil_rff.returncode, 0)
        self.assertIn("integration.txt", proc_evil_rff.stderr)
        self.assertEqual(run_git(repo_sq, "rev-parse", "HEAD").stdout.strip(), evil_head_rff)
        self.assertTrue((repo_sq / "integration.txt").is_file())

        # 6f. R2 P0-1: Custom default_branch="trunk" with origin/HEAD->main still merges into trunk (NOT main),
        #     and candidate deleting .agents/workflow.json still resolves trunk cleanly
        repo_tr, _, remote_tr = init_bootstrapped_repo(
            self.sandbox, name="custom-trunk", main_policy="local", with_remote=True
        )
        assert remote_tr is not None
        run_git(repo_tr, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        run_git(repo_tr, "checkout", "-b", "trunk")
        tr_cfg_p = repo_tr / ".agents" / "workflow.json"
        tr_cfg = json.loads(tr_cfg_p.read_text(encoding="utf-8"))
        tr_cfg["default_branch"] = "trunk"
        tr_cfg_p.write_text(json.dumps(tr_cfg, indent=2) + "\n", encoding="utf-8")
        run_git(repo_tr, "add", ".agents/workflow.json")
        run_git(repo_tr, "commit", "-m", "chore: set default_branch trunk", env={"ALLOW_MAIN_COMMIT": "1"})
        main_sha_tr = run_git(repo_tr, "rev-parse", "refs/heads/main").stdout.strip()
        trunk_before = run_git(repo_tr, "rev-parse", "refs/heads/trunk").stdout.strip()

        _, st_tr = run_workflow(repo_tr, "start", "work", "--mode", "branch", "--no-fetch")
        assert st_tr is not None
        self.assertEqual(st_tr["base_ref"], "trunk")
        (repo_tr / "work.txt").write_text("work on trunk\n", encoding="utf-8")
        run_git(repo_tr, "add", "work.txt")
        run_git(repo_tr, "commit", "-m", "feat: work on trunk")
        _, fin_tr = run_workflow(repo_tr, "finish")
        assert fin_tr is not None
        self.assertEqual(run_git(repo_tr, "rev-parse", "refs/heads/main").stdout.strip(), main_sha_tr)
        self.assertNotEqual(run_git(repo_tr, "rev-parse", "refs/heads/trunk").stdout.strip(), trunk_before)
        self.assertEqual(run_git(repo_tr, "branch", "--show-current").stdout.strip(), "trunk")
        self.assertTrue((repo_tr / "work.txt").is_file())

        # Also no-remote custom trunk where candidate removes .agents/workflow.json
        repo_tr2, _, _ = init_bootstrapped_repo(self.sandbox, name="custom-trunk-delcfg", main_policy="local")
        run_git(repo_tr2, "branch", "-m", "main", "trunk")
        tr2_cfg_p = repo_tr2 / ".agents" / "workflow.json"
        tr2_cfg = json.loads(tr2_cfg_p.read_text(encoding="utf-8"))
        tr2_cfg["default_branch"] = "trunk"
        tr2_cfg_p.write_text(json.dumps(tr2_cfg, indent=2) + "\n", encoding="utf-8")
        run_git(repo_tr2, "add", ".agents/workflow.json")
        run_git(repo_tr2, "commit", "-m", "chore: trunk only", env={"ALLOW_MAIN_COMMIT": "1"})
        run_git(repo_tr2, "checkout", "-b", "work-delcfg")
        run_git(repo_tr2, "rm", ".agents/workflow.json")
        run_git(repo_tr2, "commit", "-m", "chore: remove cfg in candidate")
        _, fin_tr2_dry = run_workflow(repo_tr2, "finish", "--dry-run")
        assert fin_tr2_dry is not None
        self.assertEqual(fin_tr2_dry["branch"], "work-delcfg")

        # 6d. R1 P1-6 & P2-1: shared runtime in cache.targets is STILL protected when peer worktree exists;
        #     symlinks pointing to same target in dist/ are ALL deleted cleanly (literal entry dedup)
        repo_cl, _, _ = init_bootstrapped_repo(self.sandbox, name="cleanup-rt-symlink", main_policy="local")
        cl_cfg_p = repo_cl / ".agents" / "workflow.json"
        cl_cfg = json.loads(cl_cfg_p.read_text(encoding="utf-8"))
        cl_cfg["cleanup"]["cache"]["mode"] = "always"
        cl_cfg["cleanup"]["cache"]["targets"] = [".workflow/runtime", ".workflow/cache"]
        cl_cfg_p.write_text(json.dumps(cl_cfg, indent=2) + "\n", encoding="utf-8")
        _, st_peer = run_workflow(repo_cl, "start", "feat/peer", "--mode", "worktree", "--no-fetch")
        assert st_peer is not None
        rt_sample = repo_cl / ".workflow" / "runtime" / "keep.log"
        rt_sample.parent.mkdir(parents=True, exist_ok=True)
        rt_sample.write_text("123456", encoding="utf-8")
        (repo_cl / "dist").mkdir(exist_ok=True)
        orig_f = repo_cl / "dist" / "original"
        orig_f.write_bytes(b"1234567")
        (repo_cl / "dist" / "alias-a").symlink_to("original")
        (repo_cl / "dist" / "alias-b").symlink_to("original")
        _, cl_res = run_workflow(repo_cl, "cleanup")
        assert cl_res is not None
        self.assertTrue(rt_sample.is_file(), "Shared runtime in cache.targets was deleted while peer worktree existed")
        self.assertEqual(cl_res["cleanup"]["cache_cleaned"], [])
        self.assertFalse(orig_f.exists())
        self.assertFalse((repo_cl / "dist" / "alias-a").is_symlink())
        self.assertFalse((repo_cl / "dist" / "alias-b").is_symlink())

        # 6e. R1 P1-1: workflow.py rejects null/Infinity/bool/empty-remote config identically to bootstrap.py
        for raw_bad in (
            '{"default_branch": "main", "main_policy": null}\n',
            '{"default_branch": "main", "cleanup": {"always": null}}\n',
            '{"default_branch": "main", "cleanup": {"cache": {"threshold_mb": 1e999}}}\n',
            '{"default_branch": "main", "worktree_root": false}\n',
            '{"default_branch": "main", "remote": ""}\n',
        ):
            cl_cfg_p.write_text(raw_bad, encoding="utf-8")
            p_bad, _ = run_workflow(repo_cl, "cleanup", "--dry-run", check=False)
            self.assertNotEqual(p_bad.returncode, 0, f"workflow.py accepted invalid config: {raw_bad}")


if __name__ == "__main__":
    unittest.main()
