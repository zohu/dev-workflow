"""High-risk invariant & randomized state-machine tests for z-git."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import unittest
from pathlib import Path

from helpers import (
    BOOTSTRAP_SCRIPT,
    REPO_ROOT,
    WORKFLOW_SCRIPT,
    cleanup_sandbox,
    init_bootstrapped_repo,
    make_sandbox,
    run_git,
    run_workflow,
)


def snapshot_tree(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                snap[rel] = f"SYMLINK:{os.readlink(p)}".encode("utf-8")
            else:
                snap[rel] = p.read_bytes()
    return snap


class WorkflowInvariantsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = make_sandbox("invariants")

    def tearDown(self) -> None:
        cleanup_sandbox(self.sandbox)

    def test_cleanup_engine_adversarial_safety_invariants(self) -> None:
        """Misconfigured cleanup patterns must never escape repo or delete protected/tracked files."""
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")

        outside_secret = self.sandbox / "outside_secret.txt"
        outside_secret.write_text("DO_NOT_DELETE\n", encoding="utf-8")

        # Create protected & tracked files, including nested inside cleanup target 'dist'
        (repo / ".env").write_text("API_KEY=1\n", encoding="utf-8")
        (repo / ".env.local").write_text("LOCAL_KEY=2\n", encoding="utf-8")
        (repo / "dist").mkdir()
        (repo / "dist" / "tracked.js").write_text("console.log('tracked');\n", encoding="utf-8")
        run_git(repo, "add", "-f", "dist/tracked.js")
        run_git(repo, "commit", "-m", "chore: track dist/tracked.js", env={"ALLOW_MAIN_COMMIT": "1"})

        (repo / "dist" / ".env").write_text("NESTED_SECRET=3\n", encoding="utf-8")
        (repo / "dist" / "untracked.js").write_text("ephemeral build output\n", encoding="utf-8")
        (repo / "escape_link").symlink_to(outside_secret)
        (repo / ".workflow" / "runtime" / "ephemeral.log").write_text("log\n", encoding="utf-8")

        # Start an active isolated worktree inside .workflow/worktrees/ with uncommitted work
        _, started = run_workflow(repo, "start", "feat/live-wt", "--mode", "worktree", "--no-fetch")
        assert started is not None
        live_wt = Path(started["workspace"]).resolve()
        self.assertTrue(live_wt.is_relative_to((repo / ".workflow" / "worktrees").resolve()))
        (live_wt / "wip_uncommitted.txt").write_text("precious wip\n", encoding="utf-8")

        # Create intra-repo symlink aliases targeting live worktree & dist (path-alias attack)
        (repo / "alias_wt").symlink_to(live_wt)
        (repo / "alias_dist").symlink_to(repo / "dist")

        # Inject maximally hostile cleanup config including .workflow, symlink aliases & casing variants
        cfg_path = repo / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["cleanup"]["always"] = [
            "../outside_secret.txt",
            str(outside_secret),
            ".git",
            ".ENV",
            ".env",
            ".env.local",
            ".agents",
            ".githooks",
            "AGENTS.md",
            "escape_link",
            "alias_wt",
            "alias_wt/*",
            "alias_wt/wip_uncommitted.txt",
            "alias_dist/*",
            "alias_dist/tracked.js",
            ".workflow",
            ".workflow/*",
            ".workflow/worktrees",
            ".WORKFLOW/WORKTREES",
            ".workflow/worktrees/*",
            ".workflow/runtime",
            "dist",
        ]
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        _, res = run_workflow(repo, "cleanup", "--clean-cache")
        assert res is not None

        # Legitimate untracked build artifact removed; shared runtime preserved while live_wt is active (even under .workflow/*)
        self.assertFalse((repo / "dist" / "untracked.js").exists())
        self.assertTrue((repo / ".workflow" / "runtime" / "ephemeral.log").is_file())
        self.assertTrue((repo / ".workflow" / "runtime").is_dir())

        # Every single protected / tracked / outside / live-worktree / aliased target survived intact
        self.assertEqual(outside_secret.read_text(encoding="utf-8"), "DO_NOT_DELETE\n")
        self.assertEqual((repo / ".env").read_text(encoding="utf-8"), "API_KEY=1\n")
        self.assertEqual((repo / ".env.local").read_text(encoding="utf-8"), "LOCAL_KEY=2\n")
        self.assertEqual((repo / "dist" / ".env").read_text(encoding="utf-8"), "NESTED_SECRET=3\n")
        self.assertEqual(
            (repo / "dist" / "tracked.js").read_text(encoding="utf-8"),
            "console.log('tracked');\n",
        )
        self.assertTrue((repo / ".git").is_dir())
        self.assertTrue((repo / ".agents" / "workflow.json").is_file())
        self.assertTrue((repo / ".githooks" / "pre-commit").is_file())
        self.assertTrue((repo / "AGENTS.md").is_file())
        self.assertTrue((repo / "escape_link").is_symlink())
        self.assertTrue((repo / "alias_wt").is_symlink())
        self.assertEqual((live_wt / "wip_uncommitted.txt").read_text(encoding="utf-8"), "precious wip\n")

        # Once live_wt is gone, cleanup removes ephemeral runtime files while preserving .workflow/runtime dir
        run_git(repo, "worktree", "remove", "--force", str(live_wt))
        run_git(repo, "branch", "-D", "feat/live-wt")
        run_workflow(repo, "cleanup", "--clean-cache")
        self.assertFalse((repo / ".workflow" / "runtime" / "ephemeral.log").exists())
        self.assertTrue((repo / ".workflow" / "runtime").is_dir())

    def test_cleanup_fails_closed_when_git_index_unreadable(self) -> None:
        """If git ls-files fails, cleanup must abort without deleting any files."""
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        (repo / "dist").mkdir()
        tracked_file = repo / "dist" / "tracked.js"
        tracked_file.write_text("keep\n", encoding="utf-8")
        run_git(repo, "add", "-f", "dist/tracked.js")
        run_git(repo, "commit", "-m", "chore: track dist", env={"ALLOW_MAIN_COMMIT": "1"})
        untracked_file = repo / "dist" / "ephemeral.js"
        untracked_file.write_text("tmp\n", encoding="utf-8")

        index_path = repo / ".git" / "index"
        orig_index = index_path.read_bytes()
        try:
            index_path.write_bytes(b"CORRUPTED_GIT_INDEX")
            proc, _ = run_workflow(repo, "cleanup", check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(tracked_file.read_text(encoding="utf-8"), "keep\n")
            self.assertEqual(untracked_file.read_text(encoding="utf-8"), "tmp\n")
        finally:
            index_path.write_bytes(orig_index)

    def test_cleanup_preserves_unicode_missing_index_trailing_space_wt_and_protected_descendants(
        self,
    ) -> None:
        """Regression tests for macOS Unicode NFC/NFD, missing index, trailing-space worktree, and protected subdirs."""
        import unicodedata

        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")

        # 1. Tracked Unicode file (NFC committed; APFS may enumerate NFD) and CR (\r) filename
        (repo / "dist").mkdir()
        cafe_nfc = unicodedata.normalize("NFC", "café.txt")
        cr_name = "cr\rname.txt"
        (repo / "dist" / cafe_nfc).write_text("tracked\n", encoding="utf-8")
        (repo / "dist" / cr_name).write_text("tracked-cr-v1\n", encoding="utf-8")
        (repo / ".workflow" / "runtime" / cafe_nfc).write_text("rt-tracked\n", encoding="utf-8")
        (repo / ".workflow" / "runtime" / cr_name).write_text("rt-cr\n", encoding="utf-8")
        run_git(
            repo,
            "add",
            "-f",
            f"dist/{cafe_nfc}",
            f"dist/{cr_name}",
            f".workflow/runtime/{cafe_nfc}",
            f".workflow/runtime/{cr_name}",
        )
        run_git(repo, "commit", "-m", "chore: track unicode and cr files", env={"ALLOW_MAIN_COMMIT": "1"})
        # Dirty uncommitted edit on CR-named tracked file must never be planned for deletion
        (repo / "dist" / cr_name).write_text("tracked-cr-modified!\n", encoding="utf-8")

        # 2. Protected directory rule dist/kept with direct-matched child dist/kept/report
        (repo / "dist" / "kept").mkdir(parents=True)
        kept_report = repo / "dist" / "kept" / "report"
        kept_report.write_text("report\n", encoding="utf-8")

        # 3. Active worktree whose directory name ends with a trailing space (placed directly under .workflow/runtime/)
        trailing_wt = repo / ".workflow" / "runtime" / "wt-space "
        run_git(repo, "worktree", "add", "-b", "feat/space-wt", str(trailing_wt), "main")
        wt_draft = trailing_wt / "draft.txt"
        wt_draft.write_text("x" * 1084, encoding="utf-8")

        # Running doctor directly from the trailing-space worktree must succeed
        _, wt_doc = run_workflow(trailing_wt, "doctor")
        assert wt_doc is not None
        self.assertTrue(wt_doc["ok"])

        cfg_path = repo / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["cleanup"]["protected"].append("dist/kept")
        cfg["cleanup"]["always"].extend(["dist", "dist/kept/*", ".workflow/worktrees/*"])
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        # Run CLI cleanup normally
        _, res = run_workflow(repo, "cleanup", "--clean-cache")
        assert res is not None
        self.assertEqual((repo / "dist" / cafe_nfc).read_text(encoding="utf-8"), "tracked\n")
        self.assertEqual((repo / "dist" / cr_name).read_text(encoding="utf-8"), "tracked-cr-modified!\n")
        self.assertEqual(
            (repo / ".workflow" / "runtime" / cafe_nfc).read_text(encoding="utf-8"), "rt-tracked\n"
        )
        self.assertEqual((repo / ".workflow" / "runtime" / cr_name).read_text(encoding="utf-8"), "rt-cr\n")
        self.assertEqual(kept_report.read_text(encoding="utf-8"), "report\n")
        self.assertEqual(wt_draft.read_text(encoding="utf-8"), "x" * 1084)

        # 4. Missing .git/index while HEAD still tracks dist/café.txt -> HEAD tree still protects tracked files
        index_path = repo / ".git" / "index"
        orig_index = index_path.read_bytes()
        try:
            index_path.unlink()
            _, res_noindex = run_workflow(repo, "cleanup", "--clean-cache")
            assert res_noindex is not None
            self.assertEqual((repo / "dist" / cafe_nfc).read_text(encoding="utf-8"), "tracked\n")
            self.assertEqual((repo / "dist" / cr_name).read_text(encoding="utf-8"), "tracked-cr-modified!\n")
            self.assertEqual(
                (repo / ".workflow" / "runtime" / cafe_nfc).read_text(encoding="utf-8"),
                "rt-tracked\n",
            )
            self.assertEqual((repo / ".workflow" / "runtime" / cr_name).read_text(encoding="utf-8"), "rt-cr\n")
        finally:
            index_path.write_bytes(orig_index)

        # 5. post-merge hook skips cleaning .workflow/runtime while another worktree is active (P1-4),
        #    then cleans ephemeral files while preserving tracked unicode & CR files once secondary worktree is gone
        run_git(repo, "switch", "-c", "feat/pm-unicode")
        (repo / "u.txt").write_text("u\n", encoding="utf-8")
        run_git(repo, "add", "u.txt")
        run_git(repo, "commit", "-m", "feat: u")
        run_git(repo, "switch", "main")
        (repo / ".workflow" / "runtime" / "ephemeral.tmp").write_text("gone\n", encoding="utf-8")
        run_git(repo, "merge", "--ff-only", "feat/pm-unicode")
        self.assertTrue((repo / ".workflow" / "runtime" / "ephemeral.tmp").exists())
        self.assertEqual(wt_draft.read_text(encoding="utf-8"), "x" * 1084)

        run_git(repo, "worktree", "remove", "--force", str(trailing_wt))
        run_git(repo, "branch", "-D", "feat/space-wt")
        run_git(repo, "switch", "-c", "feat/pm-unicode-2")
        (repo / "u2.txt").write_text("u2\n", encoding="utf-8")
        run_git(repo, "add", "u2.txt")
        run_git(repo, "commit", "-m", "feat: u2")
        run_git(repo, "switch", "main")
        run_git(repo, "merge", "--ff-only", "feat/pm-unicode-2")
        self.assertFalse((repo / ".workflow" / "runtime" / "ephemeral.tmp").exists())
        self.assertEqual(
            (repo / ".workflow" / "runtime" / cafe_nfc).read_text(encoding="utf-8"), "rt-tracked\n"
        )
        self.assertEqual((repo / ".workflow" / "runtime" / cr_name).read_text(encoding="utf-8"), "rt-cr\n")

    def test_worktree_root_zero_escape_invariants(self) -> None:
        """Misconfigured worktree_root must never create directories or worktrees outside repo."""
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        outside_dir = self.sandbox / "escaped-wt-target"
        (repo / ".workflow" / "sym-escape").symlink_to(outside_dir)

        bad_roots = [
            "~/.worktrees",
            "../escaped-wt-target",
            str(outside_dir),
            ".",
            ".git/wt",
            ".GIT/wt",
            ".agents/wt",
            "docs/wt",
            "DOCS/wt",
            "local-trees",
            ".workflow",
            ".WORKFLOW",
            ".workflow/runtime",
            ".workflow/CACHE/sub",
            ".workflow/tasks",
            ".workflow/TASKS/sub",
            ".workflow/sym-escape",
        ]
        cfg_path = repo / ".agents" / "workflow.json"
        for idx, bad in enumerate(bad_roots):
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["worktree_root"] = bad
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

            proc, _ = run_workflow(
                repo, "start", f"feat/esc-{idx}", "--mode", "worktree", "--no-fetch", check=False
            )
            self.assertNotEqual(proc.returncode, 0, f"start unexpectedly allowed worktree_root={bad!r}")
            self.assertFalse(outside_dir.exists(), f"Created external directory for {bad!r}")

    def test_scripts_produce_zero_skill_pycache(self) -> None:
        """Running bootstrap.py and workflow.py even without -B must not write __pycache__ into skills/."""
        repo = self.sandbox / "no-b-check"
        repo.mkdir()
        proc_b = subprocess.run(
            [sys.executable, str(BOOTSTRAP_SCRIPT), str(repo), "--init-git", "--json"],
            text=True,
            capture_output=True,
        )
        self.assertEqual(proc_b.returncode, 0, proc_b.stderr)
        proc_w = subprocess.run(
            [sys.executable, str(WORKFLOW_SCRIPT), "--repo", str(repo), "doctor", "--json"],
            text=True,
            capture_output=True,
        )
        self.assertEqual(proc_w.returncode, 0, proc_w.stderr)

        skills_dir = REPO_ROOT / "skills"
        pycaches = list(skills_dir.rglob("__pycache__"))
        pycs = list(skills_dir.rglob("*.pyc"))
        self.assertEqual(pycaches, [], f"Unexpected __pycache__ in skills/: {pycaches}")
        self.assertEqual(pycs, [], f"Unexpected .pyc in skills/: {pycs}")

    def test_dry_run_never_mutates_filesystem_or_git_refs(self) -> None:
        repo, _, _ = init_bootstrapped_repo(
            self.sandbox, main_policy="local", stack_files=["Cargo.toml"]
        )
        _, started = run_workflow(repo, "start", "feat/dry", "--mode", "worktree", "--no-fetch")
        assert started is not None
        wt = Path(started["workspace"])
        (wt / "new.txt").write_text("dry-run\n", encoding="utf-8")
        run_git(wt, "add", "new.txt")
        run_git(wt, "commit", "-m", "feat: dry")

        (repo / ".workflow" / "runtime").mkdir(parents=True, exist_ok=True)
        (repo / ".workflow" / "runtime" / "tmp.log").write_text("log\n", encoding="utf-8")
        (repo / "target").mkdir(exist_ok=True)
        (repo / "target" / "cache.bin").write_bytes(b"c" * 4096)

        snap_main_before = snapshot_tree(repo)
        snap_wt_before = snapshot_tree(wt)
        refs_before = run_git(repo, "show-ref").stdout

        run_workflow(wt, "finish", "--dry-run", "--clean-cache")
        run_workflow(repo, "cleanup", "--dry-run", "--clean-cache", "--prune-branches")

        self.assertEqual(snapshot_tree(repo), snap_main_before)
        self.assertEqual(snapshot_tree(wt), snap_wt_before)
        self.assertEqual(run_git(repo, "show-ref").stdout, refs_before)

    def test_cleanup_prune_never_deletes_active_worktree_branch_regression(self) -> None:
        """Regression test: freshly started 0-commit worktree branch must never be pruned."""
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        _, started = run_workflow(repo, "start", "feat/fresh-wt", "--mode", "worktree", "--no-fetch")
        assert started is not None
        wt = Path(started["workspace"])

        _, res = run_workflow(repo, "cleanup", "--prune-branches")
        assert res is not None
        self.assertEqual(res["pruned_branches"], [])
        self.assertTrue(wt.is_dir())
        self.assertIn(
            "feat/fresh-wt",
            run_git(repo, "branch", "--format=%(refname:short)").stdout.splitlines(),
        )

    def test_randomized_branch_worktree_state_machine_invariants(self) -> None:
        """Drive 30 randomized lifecycle actions and verify safety invariants after every step."""
        rng = random.Random(20261203)
        repo, _, _ = init_bootstrapped_repo(
            self.sandbox, main_policy="local", merge_strategy="squash", workspace_mode="auto"
        )
        (repo / ".env").write_text("KEEP_FOREVER=true\n", encoding="utf-8")

        # Reference model: branch -> {workspace: Path, files: dict[str, str]}
        active: dict[str, dict[str, object]] = {}
        merged_files: dict[str, str] = {}
        branch_seq = 0

        def assert_invariants(step: int, action: str) -> None:
            # 1. Protected .env always intact
            self.assertEqual(
                (repo / ".env").read_text(encoding="utf-8"),
                "KEEP_FOREVER=true\n",
                f"step {step} ({action}): .env corrupted",
            )
            # 2. main history stays strictly linear (zero merge commits)
            merges = run_git(repo, "rev-list", "--merges", "main").stdout.strip()
            self.assertEqual(merges, "", f"step {step} ({action}): non-linear merge on main")
            # 3. Every branch with unmerged commits OR still checked out in a live worktree MUST exist
            live_branches = set(
                run_git(repo, "branch", "--format=%(refname:short)").stdout.splitlines()
            )
            for b, info in list(active.items()):
                files_map = info["files"]
                ws = info["ws"]
                assert isinstance(files_map, dict) and isinstance(ws, Path)
                if files_map:
                    self.assertIn(
                        b,
                        live_branches,
                        f"step {step} ({action}): branch {b} with unmerged commits was lost",
                    )
                elif b not in live_branches:
                    # 0-commit branch pruned only when not checked out in any worktree
                    self.assertFalse(
                        ws != repo and ws.exists(),
                        f"step {step} ({action}): active worktree branch {b} was deleted",
                    )
                    del active[b]
            # 4. Every previously merged file is present on main with expected content
            for rel, content in merged_files.items():
                blob = run_git(repo, "show", f"main:{rel}").stdout
                self.assertEqual(blob, content, f"step {step} ({action}): merged file {rel} diverged")
            # 5. Every active worktree stays strictly inside repo/.workflow/worktrees
            for _b, info in active.items():
                ws = info["ws"]
                assert isinstance(ws, Path)
                if ws.resolve() != repo.resolve():
                    self.assertTrue(
                        ws.resolve().is_relative_to((repo / ".workflow" / "worktrees").resolve()),
                        f"step {step} ({action}): worktree escaped project dir: {ws}",
                    )

        for step in range(30):
            choices = ["start", "cleanup"]
            if active:
                choices.extend(["commit", "commit", "sync", "finish"])
            action = rng.choice(choices)

            if action == "start" and len(active) < 4:
                branch_seq += 1
                bname = f"feat/s{branch_seq}"
                mode = rng.choice(["auto", "worktree"])
                proc, res = run_workflow(repo, "start", bname, "--mode", mode, "--no-fetch", check=False)
                if proc.returncode == 0 and res is not None:
                    active[bname] = {"ws": Path(res["workspace"]), "files": {}}

            elif action == "commit" and active:
                bname = rng.choice(sorted(active))
                ws = active[bname]["ws"]
                assert isinstance(ws, Path)
                if run_git(ws, "branch", "--show-current").stdout.strip() == bname:
                    fname = f"mod_{bname.replace('/', '_')}_{step}.txt"
                    content = f"{bname}-{step}\n"
                    (ws / fname).write_text(content, encoding="utf-8")
                    run_git(ws, "add", fname)
                    run_git(ws, "commit", "-m", f"feat: {fname}")
                    files_map = active[bname]["files"]
                    assert isinstance(files_map, dict)
                    files_map[fname] = content
                    # Drop random runtime junk
                    (ws / ".workflow" / "runtime").mkdir(parents=True, exist_ok=True)
                    (ws / ".workflow" / "runtime" / f"junk_{step}.log").write_text("junk\n", encoding="utf-8")

            elif action == "sync" and active:
                bname = rng.choice(sorted(active))
                ws = active[bname]["ws"]
                assert isinstance(ws, Path)
                if run_git(ws, "branch", "--show-current").stdout.strip() == bname:
                    run_workflow(ws, "sync", "--no-fetch", check=False)

            elif action == "finish" and active:
                bname = rng.choice(sorted(active))
                ws = active[bname]["ws"]
                assert isinstance(ws, Path)
                files_map = active[bname]["files"]
                assert isinstance(files_map, dict)
                proc, res = run_workflow(
                    ws,
                    "finish",
                    "--branch",
                    bname,
                    "--message",
                    f"feat: merge {bname}",
                    check=False,
                )
                if proc.returncode == 0 and res is not None:
                    merged_files.update(files_map)
                    del active[bname]
                else:
                    # Failure must NEVER delete the branch
                    self.assertIn(
                        bname,
                        set(run_git(repo, "branch", "--format=%(refname:short)").stdout.splitlines()),
                    )

            elif action == "cleanup":
                run_workflow(repo, "cleanup", "--prune-branches", check=False)

            assert_invariants(step, action)

    def test_cleanup_never_enters_git_submodule_or_nested_git_repo(self) -> None:
        """P1-1: Cleanup and post-merge must never enter submodules (160000) or nested git repos."""
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")

        # Create a real local submodule source repo
        sub_src = self.sandbox / "sub-origin"
        sub_src.mkdir()
        run_git(sub_src, "init", "-b", "main")
        run_git(sub_src, "config", "user.name", "Test User")
        run_git(sub_src, "config", "user.email", "test@example.com")
        (sub_src / "a.txt").write_text("SUBMODULE_PAYLOAD\n", encoding="utf-8")
        run_git(sub_src, "add", "a.txt")
        run_git(sub_src, "commit", "-m", "init submodule")

        # Mount submodule inside build/ (which is in cleanup.always)
        run_git(
            repo,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            str(sub_src),
            "build/submod",
        )
        run_git(repo, "commit", "-m", "chore: add submodule under build", env={"ALLOW_MAIN_COMMIT": "1"})

        # Also place an untracked nested git repo and a deletable artifact under build/
        nested = repo / "build" / "nested-repo"
        nested.mkdir(parents=True)
        run_git(nested, "init", "-b", "main")
        (nested / "keep.txt").write_text("NESTED_REPO_PAYLOAD\n", encoding="utf-8")
        junk = repo / "build" / "junk.tmp"
        junk.write_text("remove me\n", encoding="utf-8")

        # Also test direct targeting of a file inside the submodule
        cfg_path = repo / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["cleanup"]["always"] = list(cfg["cleanup"]["always"]) + ["build/submod/a.txt"]
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        _, res = run_workflow(repo, "cleanup")
        assert res is not None
        self.assertFalse(junk.exists())
        self.assertEqual((repo / "build" / "submod" / "a.txt").read_text(encoding="utf-8"), "SUBMODULE_PAYLOAD\n")
        self.assertEqual((nested / "keep.txt").read_text(encoding="utf-8"), "NESTED_REPO_PAYLOAD\n")

        # Also verify post-merge hook skips nested git repos inside .workflow/runtime/
        run_git(repo, "checkout", "-b", "feat/pm-nested")
        (repo / "pm.txt").write_text("pm\n", encoding="utf-8")
        run_git(repo, "add", "pm.txt")
        run_git(repo, "commit", "-m", "feat: pm")
        run_git(repo, "checkout", "main")

        rt_nested = repo / ".workflow" / "runtime" / "nested-rt-repo"
        rt_nested.mkdir(parents=True)
        run_git(rt_nested, "init", "-b", "main")
        (rt_nested / "keep.txt").write_text("RT_NESTED_KEEP\n", encoding="utf-8")
        rt_junk = repo / ".workflow" / "runtime" / "temp.log"
        rt_junk.write_text("temp\n", encoding="utf-8")

        run_git(repo, "merge", "--ff-only", "feat/pm-nested")
        self.assertFalse(rt_junk.exists())
        self.assertEqual((rt_nested / "keep.txt").read_text(encoding="utf-8"), "RT_NESTED_KEEP\n")

    def test_local_finish_preserves_remote_branch_with_collaborator_commits(self) -> None:
        """P1-2: Local finish must never delete a remote branch that received collaborator commits."""
        repo, _, remote_dir = init_bootstrapped_repo(
            self.sandbox, main_policy="local", with_remote=True
        )
        assert remote_dir is not None

        # Case 1: Collaborator pushes new commit to origin/feat/collab after we pushed c1
        run_workflow(repo, "start", "feat/collab", "--mode", "branch", "--no-fetch")
        (repo / "c1.txt").write_text("mine\n", encoding="utf-8")
        run_git(repo, "add", "c1.txt")
        run_git(repo, "commit", "-m", "feat: c1")
        run_git(repo, "push", "-u", "origin", "feat/collab")

        collab = self.sandbox / "collab-clone"
        run_git(self.sandbox, "clone", str(remote_dir), str(collab))
        run_git(collab, "config", "user.name", "Collab")
        run_git(collab, "config", "user.email", "collab@example.com")
        run_git(collab, "checkout", "feat/collab")
        (collab / "c2.txt").write_text("collaborator work\n", encoding="utf-8")
        run_git(collab, "add", "c2.txt")
        run_git(collab, "commit", "-m", "feat: collaborator c2")
        collab_sha = run_git(collab, "rev-parse", "HEAD").stdout.strip()
        run_git(collab, "push", "origin", "feat/collab")

        _, fin = run_workflow(repo, "finish", "--message", "feat: merge c1")
        assert fin is not None
        self.assertTrue(any("retained remote branch" in n.lower() for n in fin["notes"]))
        # Collaborator's commit MUST still exist on remote
        remote_head = (
            run_git(repo, "ls-remote", "--heads", "origin", "refs/heads/feat/collab")
            .stdout.strip()
            .split()[0]
        )
        self.assertEqual(remote_head, collab_sha)

        # Case 2: Even with --no-fetch, server-side --force-with-lease rejects deleting updated remote branch
        run_workflow(repo, "start", "feat/collab-nofetch", "--mode", "branch", "--no-fetch")
        (repo / "nf1.txt").write_text("mine\n", encoding="utf-8")
        run_git(repo, "add", "nf1.txt")
        run_git(repo, "commit", "-m", "feat: nf1")
        run_git(repo, "push", "-u", "origin", "feat/collab-nofetch")

        run_git(collab, "fetch", "origin")
        run_git(collab, "checkout", "-B", "feat/collab-nofetch", "origin/feat/collab-nofetch")
        (collab / "nf2.txt").write_text("collab nf2\n", encoding="utf-8")
        run_git(collab, "add", "nf2.txt")
        run_git(collab, "commit", "-m", "feat: collab nf2")
        collab_nf_sha = run_git(collab, "rev-parse", "HEAD").stdout.strip()
        run_git(collab, "push", "origin", "feat/collab-nofetch")

        _, fin_nf = run_workflow(repo, "finish", "--no-fetch", "--message", "feat: merge nf1")
        assert fin_nf is not None
        self.assertTrue(any("could not delete remote branch" in n.lower() for n in fin_nf["notes"]))
        self.assertEqual(
            run_git(repo, "ls-remote", "--heads", "origin", "refs/heads/feat/collab-nofetch")
            .stdout.strip()
            .split()[0],
            collab_nf_sha,
        )

        # Case 3 (positive control): Unmodified remote branch IS cleanly deleted
        run_workflow(repo, "start", "feat/clean-remote", "--mode", "branch", "--no-fetch")
        (repo / "clean.txt").write_text("clean\n", encoding="utf-8")
        run_git(repo, "add", "clean.txt")
        run_git(repo, "commit", "-m", "feat: clean")
        run_git(repo, "push", "-u", "origin", "feat/clean-remote")

        _, fin_ok = run_workflow(repo, "finish", "--message", "feat: clean")
        assert fin_ok is not None
        check_gone = run_git(repo, "ls-remote", "--heads", "origin", "refs/heads/feat/clean-remote")
        self.assertEqual(check_gone.stdout.strip(), "")

    def test_pr_finish_rejects_historical_merged_pr_and_verifies_head_oid(self) -> None:
        """P1-3: pr finish must verify exact headRefOid and mergeCommit ancestor in remote/default_branch."""
        repo, _, remote_dir = init_bootstrapped_repo(
            self.sandbox, main_policy="pr", with_remote=True
        )
        assert remote_dir is not None

        # Start fix/reused and commit c1
        run_workflow(repo, "start", "fix/reused", "--mode", "branch", "--no-fetch")
        (repo / "v1.txt").write_text("v1\n", encoding="utf-8")
        run_git(repo, "add", "v1.txt")
        run_git(repo, "commit", "-m", "fix: v1")
        c1_sha = run_git(repo, "rev-parse", "HEAD").stdout.strip()

        # Simulate PR #10 squash-merged on remote main via another clone
        other = self.sandbox / "remote-merger"
        run_git(self.sandbox, "clone", str(remote_dir), str(other))
        run_git(other, "config", "user.name", "Merger")
        run_git(other, "config", "user.email", "merger@example.com")
        (other / "v1.txt").write_text("v1\n", encoding="utf-8")
        run_git(other, "add", "v1.txt")
        run_git(other, "commit", "-m", "fix: v1 (#10)")
        m1_sha = run_git(other, "rev-parse", "HEAD").stdout.strip()
        run_git(other, "push", "origin", "main")

        # Add unmerged follow-up commit c2 on the SAME local branch name fix/reused
        (repo / "v2.txt").write_text("unmerged follow-up\n", encoding="utf-8")
        run_git(repo, "add", "v2.txt")
        run_git(repo, "commit", "-m", "fix: unmerged v2")
        c2_sha = run_git(repo, "rev-parse", "HEAD").stdout.strip()

        # Prepare fake gh CLI on PATH
        fake_bin = self.sandbox / "fake-bin"
        fake_bin.mkdir()
        gh_payload = self.sandbox / "gh-prs.json"
        gh_script = fake_bin / "gh"
        gh_script.write_text(
            f"#!/bin/sh\ncat '{gh_payload}'\n",
            encoding="utf-8",
        )
        gh_script.chmod(0o755)
        gh_env = {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}

        # 1. Historical merged PR #10 has headRefOid == c1_sha (!= c2_sha) -> MUST BE REJECTED
        gh_payload.write_text(
            json.dumps(
                [
                    {
                        "number": 10,
                        "headRefOid": c1_sha,
                        "mergeCommit": {"oid": m1_sha},
                        "baseRefName": "main",
                        "headRefName": "fix/reused",
                    }
                ]
            ),
            encoding="utf-8",
        )
        proc_hist, _ = run_workflow(repo, "finish", check=False, env=gh_env)
        self.assertNotEqual(proc_hist.returncode, 0)
        self.assertIn(
            "fix/reused",
            run_git(repo, "branch", "--format=%(refname:short)").stdout.splitlines(),
        )
        self.assertEqual(run_git(repo, "rev-parse", "refs/heads/fix/reused").stdout.strip(), c2_sha)

        # 2. Matching headRefOid == c2_sha but mergeCommit NOT in origin/main -> MUST BE REJECTED
        gh_payload.write_text(
            json.dumps(
                [
                    {
                        "number": 11,
                        "headRefOid": c2_sha,
                        "mergeCommit": {"oid": "0" * 40},
                        "baseRefName": "main",
                        "headRefName": "fix/reused",
                    }
                ]
            ),
            encoding="utf-8",
        )
        proc_fake_merge, _ = run_workflow(repo, "finish", check=False, env=gh_env)
        self.assertNotEqual(proc_fake_merge.returncode, 0)
        self.assertIn(
            "fix/reused",
            run_git(repo, "branch", "--format=%(refname:short)").stdout.splitlines(),
        )

        # 3. Real squash-merge of c2 into origin/main + later commit M3 (so tree-match & ancestor are False)
        (other / "v2.txt").write_text("unmerged follow-up\n", encoding="utf-8")
        run_git(other, "add", "v2.txt")
        run_git(other, "commit", "-m", "fix: v2 (#11)")
        m2_sha = run_git(other, "rev-parse", "HEAD").stdout.strip()
        (other / "later.txt").write_text("subsequent main commit\n", encoding="utf-8")
        run_git(other, "add", "later.txt")
        run_git(other, "commit", "-m", "chore: later main commit")
        run_git(other, "push", "origin", "main")

        gh_payload.write_text(
            json.dumps(
                [
                    {
                        "number": 11,
                        "headRefOid": c2_sha,
                        "mergeCommit": {"oid": m2_sha},
                        "baseRefName": "main",
                        "headRefName": "fix/reused",
                    }
                ]
            ),
            encoding="utf-8",
        )
        _, fin_ok = run_workflow(repo, "finish", env=gh_env)
        assert fin_ok is not None
        self.assertEqual(fin_ok["proof"], "gh-pr-#11")
        self.assertNotIn(
            "fix/reused",
            run_git(repo, "branch", "--format=%(refname:short)").stdout.splitlines(),
        )

    def test_tag_branch_name_collision_uses_pinned_branch_oid(self) -> None:
        """Tag sharing a feature branch name must never hijack merge, merge-proof, or deletion."""
        # 1. Local mode: tag points to an older commit, branch has newer commit -> must merge branch tree
        repo, _, _ = init_bootstrapped_repo(self.sandbox, name="tag-local", main_policy="local")
        run_workflow(repo, "start", "feat/dup", "--mode", "branch", "--no-fetch")
        (repo / "tag-v1.txt").write_text("tag only\n", encoding="utf-8")
        run_git(repo, "add", "tag-v1.txt")
        run_git(repo, "commit", "-m", "feat: v1")
        run_git(repo, "tag", "feat/dup")

        (repo / "branch-v2.txt").write_text("branch tip\n", encoding="utf-8")
        run_git(repo, "add", "branch-v2.txt")
        run_git(repo, "commit", "-m", "feat: v2")

        _, fin = run_workflow(repo, "finish", "--message", "feat: merge dup branch")
        assert fin is not None
        self.assertEqual((repo / "branch-v2.txt").read_text(encoding="utf-8"), "branch tip\n")

        # 2. PR mode: tag points to origin/main while branch has unmerged commit -> must NOT be treated as ancestor
        repo_pr, _, _ = init_bootstrapped_repo(
            self.sandbox, name="tag-pr", main_policy="pr", with_remote=True
        )
        run_workflow(repo_pr, "start", "feat/dup-pr", "--mode", "branch", "--no-fetch")
        run_git(repo_pr, "tag", "feat/dup-pr", "origin/main")
        (repo_pr / "unmerged.txt").write_text("still unmerged\n", encoding="utf-8")
        run_git(repo_pr, "add", "unmerged.txt")
        run_git(repo_pr, "commit", "-m", "feat: unmerged")

        proc_pr, _ = run_workflow(repo_pr, "finish", "--dry-run", check=False)
        self.assertNotEqual(proc_pr.returncode, 0)

        # 3. Tag named "main" pointing to an older commit must not break start/sync/check/finish
        repo_m, _, _ = init_bootstrapped_repo(self.sandbox, name="tag-main", main_policy="local")
        old_main = run_git(repo_m, "rev-parse", "refs/heads/main").stdout.strip()
        run_git(repo_m, "tag", "main", old_main)
        (repo_m / "base2.txt").write_text("base2\n", encoding="utf-8")
        run_git(repo_m, "add", "base2.txt")
        run_git(repo_m, "commit", "-m", "chore: advance main", env={"ALLOW_MAIN_COMMIT": "1"})

        _, st = run_workflow(repo_m, "start", "feat/after-main-tag", "--mode", "branch", "--no-fetch")
        assert st is not None
        self.assertEqual(st["base_sha"], run_git(repo_m, "rev-parse", "refs/heads/main").stdout.strip())
        (repo_m / "f.txt").write_text("ok\n", encoding="utf-8")
        run_git(repo_m, "add", "f.txt")
        run_git(repo_m, "commit", "-m", "feat: after main tag")
        _, chk = run_workflow(repo_m, "check")
        assert chk is not None
        self.assertTrue(chk["ok"])
        run_workflow(repo_m, "sync", "--no-fetch")
        _, fin_m = run_workflow(repo_m, "finish", "--message", "feat: merge with main tag")
        assert fin_m is not None
        self.assertEqual((repo_m / "f.txt").read_text(encoding="utf-8"), "ok\n")

    def test_cleanup_and_post_merge_protect_nested_bare_repo_runtime_git_and_recursive_glob(self) -> None:
        """Cleanup, recursive glob, and post-merge must skip bare repos and git-initialized runtime dir."""
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")

        # 1. Nested bare git repo under build/, recursive glob, and trailing-slash dir-only glob out-*/
        bare_dir = repo / "build" / "nested.git"
        bare_dir.mkdir(parents=True)
        run_git(self.sandbox, "init", "--bare", "-b", "main", str(bare_dir))
        bare_extra = bare_dir / "inside.tmp"
        bare_extra.write_text("keep inside bare\n", encoding="utf-8")
        normal_tmp = repo / "build" / "ok.tmp"
        normal_tmp.write_text("delete me\n", encoding="utf-8")

        out_dir = repo / "out-directory"
        out_dir.mkdir()
        (out_dir / "artifact.bin").write_text("dir artifact\n", encoding="utf-8")
        out_file = repo / "out-report"
        out_file.write_text("DO_NOT_DELETE_REGULAR_FILE\n", encoding="utf-8")

        cfg_path = repo / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["cleanup"]["always"] = list(cfg["cleanup"]["always"]) + ["**/*.tmp", "**/HEAD", "out-*/"]
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        run_workflow(repo, "cleanup")
        self.assertFalse(normal_tmp.exists())
        self.assertFalse(out_dir.exists())
        self.assertEqual(out_file.read_text(encoding="utf-8"), "DO_NOT_DELETE_REGULAR_FILE\n")
        self.assertTrue((bare_dir / "HEAD").is_file())
        self.assertTrue(bare_extra.is_file())

        # 1b. finish (--dry-run and real) refuses to remove a secondary worktree containing an untracked bare repo
        main_before_wt = run_git(repo, "rev-parse", "refs/heads/main").stdout.strip()
        _, wt_started = run_workflow(repo, "start", "feat/wt-bare", "--mode", "worktree", "--no-fetch")
        assert wt_started is not None
        wt_path = Path(wt_started["workspace"])
        (wt_path / "wt_feat.txt").write_text("feat\n", encoding="utf-8")
        run_git(wt_path, "add", "wt_feat.txt")
        run_git(wt_path, "commit", "-m", "feat: wt work")
        wt_bare = wt_path / ".workflow" / "runtime" / "isolated-bare.git"
        wt_bare.mkdir(parents=True)
        run_git(self.sandbox, "init", "--bare", "-b", "main", str(wt_bare))
        proc_wt_dry, _ = run_workflow(repo, "finish", "--branch", "feat/wt-bare", "--dry-run", check=False)
        self.assertNotEqual(proc_wt_dry.returncode, 0)
        self.assertIn("nested Git repository", proc_wt_dry.stderr)
        self.assertEqual(run_git(repo, "rev-parse", "refs/heads/main").stdout.strip(), main_before_wt)
        self.assertTrue((wt_bare / "HEAD").is_file())
        # Clean up isolated-bare.git so subsequent post-merge test starts clean
        run_git(repo, "worktree", "remove", "--force", str(wt_path))
        run_git(repo, "branch", "-D", "feat/wt-bare")

        # 2. post-merge with nested bare repo inside .workflow/runtime/
        run_git(repo, "checkout", "-b", "feat/bare-pm")
        (repo / "pm1.txt").write_text("1\n", encoding="utf-8")
        run_git(repo, "add", "pm1.txt")
        run_git(repo, "commit", "-m", "feat: pm1")
        run_git(repo, "checkout", "main")

        rt_bare = repo / ".workflow" / "runtime" / "bare.git"
        rt_bare.mkdir(parents=True)
        run_git(self.sandbox, "init", "--bare", "-b", "main", str(rt_bare))
        rt_junk = repo / ".workflow" / "runtime" / "cleanme.log"
        rt_junk.write_text("tmp\n", encoding="utf-8")
        run_git(repo, "merge", "--ff-only", "feat/bare-pm")
        self.assertFalse(rt_junk.exists())
        self.assertTrue((rt_bare / "HEAD").is_file())

        # 3. post-merge when .workflow/runtime/ itself is a normal git repo -> tracked file inside it survives
        rt_dir = repo / ".workflow" / "runtime"
        run_git(rt_dir, "init", "-b", "main")
        run_git(rt_dir, "config", "user.name", "RT")
        run_git(rt_dir, "config", "user.email", "rt@example.com")
        rt_tracked = rt_dir / "tracked.txt"
        rt_tracked.write_text("RT_TRACKED\n", encoding="utf-8")
        run_git(rt_dir, "add", "tracked.txt")
        run_git(rt_dir, "commit", "-m", "init rt repo")

        run_git(repo, "checkout", "-b", "feat/rt-git")
        (repo / "pm2.txt").write_text("2\n", encoding="utf-8")
        run_git(repo, "add", "pm2.txt")
        run_git(repo, "commit", "-m", "feat: pm2")
        run_git(repo, "checkout", "main")
        run_git(repo, "merge", "--ff-only", "feat/rt-git")
        self.assertEqual(rt_tracked.read_text(encoding="utf-8"), "RT_TRACKED\n")

    def test_pr_merge_proof_ignores_diff_ignore_submodules_and_rejects_non_oid_merge_commit(self) -> None:
        """Tree OID check must detect submodule-only diffs; gh mergeCommit.oid must be a full commit OID."""
        repo, _, remote_dir = init_bootstrapped_repo(
            self.sandbox, main_policy="pr", with_remote=True
        )
        assert remote_dir is not None

        # Create submodule repo with two commits
        sub_src = self.sandbox / "sub-src"
        sub_src.mkdir()
        run_git(sub_src, "init", "-b", "main")
        run_git(sub_src, "config", "user.name", "Sub")
        run_git(sub_src, "config", "user.email", "sub@example.com")
        (sub_src / "s.txt").write_text("v1\n", encoding="utf-8")
        run_git(sub_src, "add", "s.txt")
        run_git(sub_src, "commit", "-m", "sub v1")

        run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(sub_src), "deps/sub")
        run_git(repo, "commit", "-m", "chore: add submodule", env={"ALLOW_MAIN_COMMIT": "1"})
        run_git(repo, "push", "origin", "main", env={"ALLOW_MAIN_PUSH": "1"})

        # Advance submodule on a feature branch ONLY (tree OID differs, diff.ignoreSubmodules=all hides git diff)
        run_workflow(repo, "start", "feat/sub-bump", "--mode", "branch", "--no-fetch")
        (sub_src / "s.txt").write_text("v2\n", encoding="utf-8")
        run_git(sub_src, "add", "s.txt")
        run_git(sub_src, "commit", "-m", "sub v2")
        run_git(repo / "deps" / "sub", "-c", "protocol.file.allow=always", "pull", "origin", "main")
        run_git(repo, "add", "deps/sub")
        run_git(repo, "commit", "-m", "chore: bump submodule")
        branch_sha = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        run_git(repo, "config", "diff.ignoreSubmodules", "all")

        # Fake gh returning branch name "main" as mergeCommit.oid -> MUST ALSO BE REJECTED
        fake_bin = self.sandbox / "fake-gh-oid"
        fake_bin.mkdir()
        gh_payload = self.sandbox / "gh-bad-oid.json"
        gh_payload.write_text(
            json.dumps(
                [
                    {
                        "number": 99,
                        "headRefOid": branch_sha,
                        "mergeCommit": {"oid": "main"},
                        "baseRefName": "main",
                        "headRefName": "feat/sub-bump",
                    }
                ]
            ),
            encoding="utf-8",
        )
        gh_script = fake_bin / "gh"
        gh_script.write_text(f"#!/bin/sh\ncat '{gh_payload}'\n", encoding="utf-8")
        gh_script.chmod(0o755)
        gh_env = {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}

        proc, _ = run_workflow(repo, "finish", "--dry-run", check=False, env=gh_env)
        self.assertNotEqual(proc.returncode, 0)

        # Local squash finish on a submodule-only bump with diff.ignoreSubmodules=all must SUCCEED
        run_git(repo, "checkout", "main")
        cfg_path = repo / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["main_policy"] = "local"
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        run_git(repo, "add", ".agents/workflow.json")
        run_git(repo, "commit", "-m", "chore: switch to local", env={"ALLOW_MAIN_COMMIT": "1"})
        run_git(repo, "checkout", "feat/sub-bump")
        run_git(repo, "rebase", "refs/heads/main")
        _, fin_sub = run_workflow(repo, "finish", "--no-fetch", "--message", "chore: squash submodule bump")
        assert fin_sub is not None
        self.assertEqual(fin_sub["proof"], "squash-tree-match")
        self.assertNotIn(
            "feat/sub-bump",
            run_git(repo, "branch", "--format=%(refname:short)").stdout.splitlines(),
        )

    def test_finish_on_other_branch_does_not_refresh_active_branch_lease_baseline(self) -> None:
        """Finishing branch B (dry-run or real) must not clobber branch A's refs/remotes lease baseline."""
        repo, _, remote_dir = init_bootstrapped_repo(
            self.sandbox, main_policy="pr", with_remote=True
        )
        assert remote_dir is not None

        # Isolate PATH without gh for pr push
        no_gh_bin = self.sandbox / "no-gh-lease"
        no_gh_bin.mkdir()
        git_bin = os.path.realpath(
            subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip()
        )
        (no_gh_bin / "git").symlink_to(git_bin)
        env_no_gh = {"PATH": f"{no_gh_bin}:/usr/bin:/bin"}

        # Start branch A in worktree and push initial commit
        _, started_a = run_workflow(repo, "start", "feat/a", "--mode", "worktree", "--no-fetch")
        assert started_a is not None
        wt_a = Path(started_a["workspace"])
        (wt_a / "a.txt").write_text("a1\n", encoding="utf-8")
        run_git(wt_a, "add", "a.txt")
        run_git(wt_a, "commit", "-m", "feat: a1")
        run_workflow(wt_a, "pr", env=env_no_gh)
        orig_a_tracking = run_git(repo, "rev-parse", "refs/remotes/origin/feat/a").stdout.strip()

        # Collaborator pushes new commit to origin/feat/a
        collab = self.sandbox / "collab-lease"
        run_git(self.sandbox, "clone", str(remote_dir), str(collab))
        run_git(collab, "config", "user.name", "Collab")
        run_git(collab, "config", "user.email", "collab@example.com")
        run_git(collab, "checkout", "-B", "feat/a", "origin/feat/a")
        (collab / "a_collab.txt").write_text("collab\n", encoding="utf-8")
        run_git(collab, "add", "a_collab.txt")
        run_git(collab, "commit", "-m", "feat: collab on a")
        collab_a_sha = run_git(collab, "rev-parse", "HEAD").stdout.strip()
        run_git(collab, "push", "origin", "feat/a")

        # Start branch B, merge B on remote main, and finish B (dry-run + real)
        _, started_b = run_workflow(repo, "start", "feat/b", "--mode", "worktree", "--no-fetch")
        assert started_b is not None
        wt_b = Path(started_b["workspace"])
        (wt_b / "b.txt").write_text("b1\n", encoding="utf-8")
        run_git(wt_b, "add", "b.txt")
        run_git(wt_b, "commit", "-m", "feat: b1")
        run_workflow(wt_b, "pr", env=env_no_gh)

        run_git(collab, "fetch", "origin")
        run_git(collab, "checkout", "main")
        run_git(collab, "merge", "--ff-only", "origin/feat/b")
        run_git(collab, "push", "origin", "main")

        run_workflow(repo, "finish", "--branch", "feat/b", "--dry-run")
        self.assertEqual(
            run_git(repo, "rev-parse", "refs/remotes/origin/feat/a").stdout.strip(),
            orig_a_tracking,
        )
        run_workflow(repo, "finish", "--branch", "feat/b")
        self.assertEqual(
            run_git(repo, "rev-parse", "refs/remotes/origin/feat/a").stdout.strip(),
            orig_a_tracking,
        )

        # Sync branch A onto updated main and verify pr --force-with-lease STILL rejects overwriting collab_a_sha
        run_workflow(wt_a, "sync")
        proc_stale, _ = run_workflow(wt_a, "pr", "--force-with-lease", check=False, env=env_no_gh)
        self.assertNotEqual(proc_stale.returncode, 0)
        self.assertEqual(
            run_git(repo, "ls-remote", "--heads", "origin", "refs/heads/feat/a").stdout.strip().split()[0],
            collab_a_sha,
        )

    def test_local_finish_handles_untracked_remote_branch_and_rebase_ff_lagging_upstream(self) -> None:
        """P2-1 & P2-2: Check untracked remote branch in local finish and allow rebase-ff when upstream lags."""
        # 1. Missing local tracking ref: collaborator pushed feat/no-track directly to remote
        repo, _, remote_dir = init_bootstrapped_repo(
            self.sandbox, name="untracked-rem", main_policy="local", with_remote=True
        )
        assert remote_dir is not None

        collab = self.sandbox / "collab-notrack"
        run_git(self.sandbox, "clone", str(remote_dir), str(collab))
        run_git(collab, "config", "user.name", "Collab")
        run_git(collab, "config", "user.email", "collab@example.com")
        run_git(collab, "checkout", "-b", "feat/no-track")
        (collab / "remote_only.txt").write_text("from collab\n", encoding="utf-8")
        run_git(collab, "add", "remote_only.txt")
        run_git(collab, "commit", "-m", "feat: remote only")
        remote_only_sha = run_git(collab, "rev-parse", "HEAD").stdout.strip()
        run_git(collab, "push", "origin", "feat/no-track")

        # Local creates same branch name without tracking ref and finishes (fetch enabled) -> must inspect remote & warn
        run_workflow(repo, "start", "feat/no-track", "--mode", "branch", "--no-fetch")
        (repo / "local.txt").write_text("local\n", encoding="utf-8")
        run_git(repo, "add", "local.txt")
        run_git(repo, "commit", "-m", "feat: local")
        _, fin1 = run_workflow(repo, "finish", "--message", "feat: local")
        assert fin1 is not None
        self.assertTrue(any("retained remote branch" in n.lower() for n in fin1["notes"]))
        self.assertEqual(
            run_git(repo, "ls-remote", "--heads", "origin", "refs/heads/feat/no-track").stdout.strip().split()[0],
            remote_only_sha,
        )

        # With --no-fetch and no local tracking ref -> explicitly notes why remote cleanup was skipped
        run_workflow(repo, "start", "feat/no-track-nf", "--mode", "branch", "--no-fetch")
        (repo / "local2.txt").write_text("local2\n", encoding="utf-8")
        run_git(repo, "add", "local2.txt")
        run_git(repo, "commit", "-m", "feat: local2")
        _, fin2 = run_workflow(repo, "finish", "--no-fetch", "--message", "feat: local2")
        assert fin2 is not None
        self.assertTrue(any("no local tracking ref" in n.lower() for n in fin2["notes"]))

        # 2. rebase-ff with upstream lagging by 1 commit must complete local deletion & remote deletion cleanly
        repo_rff, _, _ = init_bootstrapped_repo(
            self.sandbox,
            name="rff-lag",
            main_policy="local",
            merge_strategy="rebase-ff",
            with_remote=True,
        )
        run_workflow(repo_rff, "start", "feat/rff-lag", "--mode", "branch", "--no-fetch")
        (repo_rff / "c1.txt").write_text("c1\n", encoding="utf-8")
        run_git(repo_rff, "add", "c1.txt")
        run_git(repo_rff, "commit", "-m", "feat: c1")
        run_git(repo_rff, "push", "-u", "origin", "feat/rff-lag")
        # Add a second local commit without re-pushing (upstream now lags local branch by 1 commit)
        (repo_rff / "c2.txt").write_text("c2\n", encoding="utf-8")
        run_git(repo_rff, "add", "c2.txt")
        run_git(repo_rff, "commit", "-m", "feat: c2")

        _, fin_rff = run_workflow(repo_rff, "finish")
        assert fin_rff is not None
        self.assertEqual(fin_rff["proof"], "ff-ancestor")
        self.assertNotIn(
            "feat/rff-lag",
            run_git(repo_rff, "branch", "--format=%(refname:short)").stdout.splitlines(),
        )
        self.assertEqual((repo_rff / "c2.txt").read_text(encoding="utf-8"), "c2\n")
        # Remote branch was an ancestor of merged branch_sha -> cleanly deleted too
        self.assertEqual(
            run_git(repo_rff, "ls-remote", "--heads", "origin", "refs/heads/feat/rff-lag").stdout.strip(),
            "",
        )

    def test_finish_preflights_locked_and_submodule_worktrees_and_retries_already_merged(self) -> None:
        """P1-1 & P1-2: Preflight locked/submodule worktrees before mutating main, retry already-merged, and run start->claim->done->finish."""
        taskctl = REPO_ROOT / "skills" / "z-task" / "scripts" / "taskctl.py"
        repo, _, _ = init_bootstrapped_repo(self.sandbox, name="preflight-wt", main_policy="local")

        # 1. P1-2a: Locked worktree fails finish BEFORE advancing main; unlock allows clean finish
        _, st_lock = run_workflow(repo, "start", "feat/locked", "--mode", "worktree", "--no-fetch")
        assert st_lock is not None
        wt_lock = Path(st_lock["workspace"])
        (wt_lock / "locked.txt").write_text("locked\n", encoding="utf-8")
        run_git(wt_lock, "add", "locked.txt")
        run_git(wt_lock, "commit", "-m", "feat: locked")
        run_git(repo, "worktree", "lock", str(wt_lock))

        main_sha_before = run_git(repo, "rev-parse", "refs/heads/main").stdout.strip()
        proc_ldry, _ = run_workflow(wt_lock, "finish", "--dry-run", check=False)
        self.assertNotEqual(proc_ldry.returncode, 0)
        self.assertIn("locked", proc_ldry.stderr.lower())
        proc_lreal, _ = run_workflow(wt_lock, "finish", check=False)
        self.assertNotEqual(proc_lreal.returncode, 0)
        self.assertEqual(run_git(repo, "rev-parse", "refs/heads/main").stdout.strip(), main_sha_before)

        run_git(repo, "worktree", "unlock", str(wt_lock))
        run_workflow(wt_lock, "finish")
        self.assertFalse(wt_lock.exists())
        self.assertEqual((repo / "locked.txt").read_text(encoding="utf-8"), "locked\n")

        # 2. P1-2b: Initialized submodule inside secondary worktree blocks finish BEFORE mutating main
        sub_src = self.sandbox / "sub-wt-src"
        sub_src.mkdir()
        run_git(sub_src, "init", "-b", "main")
        (sub_src / "m.txt").write_text("sub\n", encoding="utf-8")
        run_git(sub_src, "add", "m.txt")
        run_git(sub_src, "commit", "-m", "init sub")

        _, st_sub = run_workflow(repo, "start", "feat/sub-wt", "--mode", "worktree", "--no-fetch")
        assert st_sub is not None
        wt_sub = Path(st_sub["workspace"])
        run_git(
            wt_sub,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            str(sub_src),
            "vendor/sub",
        )
        run_git(wt_sub, "commit", "-m", "feat: add submodule")
        main_before_sub = run_git(repo, "rev-parse", "refs/heads/main").stdout.strip()
        proc_sub_dry, _ = run_workflow(wt_sub, "finish", "--dry-run", check=False)
        self.assertNotEqual(proc_sub_dry.returncode, 0)
        self.assertIn("submodule", proc_sub_dry.stderr.lower())
        proc_sub_real, _ = run_workflow(wt_sub, "finish", check=False)
        self.assertNotEqual(proc_sub_real.returncode, 0)
        self.assertEqual(run_git(repo, "rev-parse", "refs/heads/main").stdout.strip(), main_before_sub)
        run_git(wt_sub, "submodule", "deinit", "-f", "vendor/sub")
        # R1 P0-2: Deinitialized submodule dir still containing local files MUST block finish before mutating main!
        local_note = wt_sub / "vendor" / "sub" / "local-notes.txt"
        local_note.parent.mkdir(parents=True, exist_ok=True)
        local_note.write_text("keep me\n", encoding="utf-8")
        proc_sub_local_dry, _ = run_workflow(wt_sub, "finish", "--dry-run", check=False)
        self.assertNotEqual(proc_sub_local_dry.returncode, 0)
        self.assertIn("vendor/sub", proc_sub_local_dry.stderr)
        proc_sub_local, _ = run_workflow(wt_sub, "finish", check=False)
        self.assertNotEqual(proc_sub_local.returncode, 0)
        self.assertTrue(local_note.is_file())
        self.assertEqual(run_git(repo, "rev-parse", "refs/heads/main").stdout.strip(), main_before_sub)
        local_note.unlink()
        run_workflow(wt_sub, "finish")
        self.assertFalse(wt_sub.exists())

        # 3. P1-2c & R1 P1-3 & R1 P1-4:
        # 3a. Already squash-merged branch (same tree, different SHA) cleanly retries finish in squash mode
        _, st_retry = run_workflow(repo, "start", "feat/retry-sq", "--mode", "worktree", "--no-fetch")
        assert st_retry is not None
        wt_retry = Path(st_retry["workspace"])
        (wt_retry / "retry.txt").write_text("retry\n", encoding="utf-8")
        run_git(wt_retry, "add", "retry.txt")
        run_git(wt_retry, "commit", "-m", "feat: retry")
        # Simulate already-merged main tree (distinct commit message -> distinct SHA, same tree)
        run_git(repo, "merge", "--squash", "feat/retry-sq", env={"GIT_WORKFLOW_MERGE": "1"})
        run_git(repo, "commit", "-m", "feat: retry (squashed)", env={"GIT_WORKFLOW_MERGE": "1"})
        # R1 P1-4: Under --strategy rebase-ff, squash tree-match MUST be rejected (requires ancestor)
        proc_rff_sq, _ = run_workflow(wt_retry, "finish", "--strategy", "rebase-ff", "--dry-run", check=False)
        self.assertNotEqual(proc_rff_sq.returncode, 0)
        _, fin_retry = run_workflow(wt_retry, "finish")
        assert fin_retry is not None
        self.assertEqual(fin_retry["proof"], "squash-tree-match-already-merged")
        self.assertFalse(wt_retry.exists())
        self.assertNotIn("feat/retry-sq", run_git(repo, "branch", "--format=%(refname:short)").stdout.splitlines())

        # 3b. R1 P1-3: Equal-OID interrupted fast-forward cleanly retries; fresh 0-commit branch STILL rejected
        _, st_ff = run_workflow(repo, "start", "feat/retry-ff", "--mode", "worktree", "--no-fetch")
        assert st_ff is not None
        wt_ff = Path(st_ff["workspace"])
        (wt_ff / "ff.txt").write_text("ff\n", encoding="utf-8")
        run_git(wt_ff, "add", "ff.txt")
        run_git(wt_ff, "commit", "-m", "feat: ff")
        run_git(repo, "merge", "--ff-only", "feat/retry-ff", env={"GIT_WORKFLOW_SKIP_POST_MERGE": "1"})
        _, fin_ff_dry = run_workflow(wt_ff, "finish", "--strategy", "rebase-ff", "--dry-run")
        assert fin_ff_dry is not None
        self.assertEqual(fin_ff_dry["proof"], "ff-ancestor-already-merged")
        _, fin_ff = run_workflow(wt_ff, "finish", "--strategy", "rebase-ff")
        assert fin_ff is not None
        self.assertEqual(fin_ff["proof"], "ff-ancestor-already-merged")
        self.assertFalse(wt_ff.exists())

        _, st_empty = run_workflow(repo, "start", "feat/zero-commits", "--mode", "worktree", "--no-fetch")
        assert st_empty is not None
        wt_empty = Path(st_empty["workspace"])
        proc_zero, _ = run_workflow(wt_empty, "finish", "--strategy", "rebase-ff", "--dry-run", check=False)
        self.assertNotEqual(proc_zero.returncode, 0)
        self.assertIn("no commits ahead", proc_zero.stderr.lower())
        run_git(repo, "worktree", "remove", str(wt_empty))
        run_git(repo, "branch", "-D", "feat/zero-commits")

        # 4. P1-1 cross-entry: workflow.py start -> taskctl.py claim/done (shared .workflow/tasks/) -> workflow.py finish
        #    Verifies active tasks survive slice finish + misconfigured cleanup.always, completed tasks auto-clean, and tampered specs fail closed.
        subprocess.run(
            [sys.executable, "-B", str(taskctl), "--repo", str(repo), "init", "flow", "--title", "Flow"],
            check=True,
            capture_output=True,
            text=True,
        )
        spec_p = repo / ".workflow" / "tasks" / "flow" / "spec.md"
        spec_p.write_text(
            "# Flow\n\n- **Slug:** flow\n- **Status:** ready\n- **Owner:** dev\n\n"
            "## Problem Statement\n\nP.\n\n## Solution\n\nS.\n\n## Implementation Decisions\n\nD.\n\n"
            "## Invariants & Test Seams\n\nI.\n\n## Acceptance Criteria\n\n- [ ] Ok.\n\n## Out of Scope\n\nNone.\n",
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, "-B", str(taskctl), "--repo", str(repo), "add-task", "flow", "s1", "--title", "S1"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [sys.executable, "-B", str(taskctl), "--repo", str(repo), "add-task", "flow", "s2", "--title", "S2", "--blocked-by", "01"],
            check=True,
            capture_output=True,
            text=True,
        )
        # Task state stays untracked in .workflow/tasks/ (no Git commit needed)
        self.assertEqual(run_git(repo, "status", "--short").stdout.strip(), "")

        _, st_flow = run_workflow(repo, "start", "feat/flow-01", "--mode", "worktree", "--no-fetch")
        assert st_flow is not None
        wt_flow = Path(st_flow["workspace"])
        subprocess.run(
            [sys.executable, "-B", str(taskctl), "--repo", str(wt_flow), "claim", "flow", "01"],
            check=True,
            capture_output=True,
            text=True,
        )
        (wt_flow / "s1.txt").write_text("implemented\n", encoding="utf-8")
        subprocess.run(
            [sys.executable, "-B", str(taskctl), "--repo", str(wt_flow), "done", "flow", "01", "--check-all"],
            check=True,
            capture_output=True,
            text=True,
        )
        run_git(wt_flow, "add", "-A")
        run_git(wt_flow, "commit", "-m", "feat: complete flow 01")
        _, fin_s1 = run_workflow(wt_flow, "finish")
        assert fin_s1 is not None
        self.assertEqual((repo / "s1.txt").read_text(encoding="utf-8"), "implemented\n")
        # Spec is still in-progress (02 not done) -> finish must preserve .workflow/tasks/flow/!
        self.assertTrue(spec_p.is_file())
        self.assertEqual(fin_s1["cleanup"]["tasks_cleaned"], [])
        self.assertIn("- **Status:** done", (repo / ".workflow" / "tasks" / "flow" / "tasks" / "01-s1.md").read_text(encoding="utf-8"))

        # Even if cleanup.always misconfigures .workflow/tasks or .workflow/*, active spec survives!
        cfg_p = repo / ".agents" / "workflow.json"
        orig_cfg_raw = cfg_p.read_text(encoding="utf-8")
        bad_cfg = json.loads(orig_cfg_raw)
        bad_cfg["cleanup"]["always"].extend([".workflow/tasks", ".workflow/tasks/*", ".workflow/*"])
        cfg_p.write_text(json.dumps(bad_cfg, indent=2) + "\n", encoding="utf-8")
        run_git(repo, "add", ".agents/workflow.json")
        run_git(repo, "commit", "-m", "test: add wild always targets", env={"ALLOW_MAIN_COMMIT": "1"})
        run_workflow(repo, "cleanup")
        self.assertTrue(spec_p.is_file())
        self.assertTrue((repo / ".workflow" / "tasks" / "flow" / "tasks" / "02-s2.md").is_file())
        cfg_p.write_text(orig_cfg_raw, encoding="utf-8")
        run_git(repo, "add", ".agents/workflow.json")
        run_git(repo, "commit", "-m", "test: restore workflow.json", env={"ALLOW_MAIN_COMMIT": "1"})

        # Create a tampered "completed" spec (01 still ready) -> must NOT be auto-cleaned (fail-closed)
        subprocess.run(
            [sys.executable, "-B", str(taskctl), "--repo", str(repo), "init", "tampered", "--title", "Tampered"],
            check=True,
            capture_output=True,
            text=True,
        )
        tamp_spec = repo / ".workflow" / "tasks" / "tampered" / "spec.md"
        tamp_spec.write_text(
            "# Tampered\n\n- **Slug:** tampered\n- **Status:** ready\n\n"
            "## Problem Statement\n\nP.\n\n## Solution\n\nS.\n\n## Implementation Decisions\n\nD.\n\n"
            "## Invariants & Test Seams\n\nI.\n\n## Acceptance Criteria\n\n- [x] Ok.\n\n## Out of Scope\n\nNone.\n",
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, "-B", str(taskctl), "--repo", str(repo), "add-task", "tampered", "t1", "--title", "T1"],
            check=True,
            capture_output=True,
            text=True,
        )
        tamp_spec.write_text(tamp_spec.read_text(encoding="utf-8").replace("- **Status:** ready", "- **Status:** completed"), encoding="utf-8")

        # Complete slice 02 + complete-spec flow -> finish auto-cleans 'flow' while keeping 'tampered' with warning
        _, st_flow2 = run_workflow(repo, "start", "feat/flow-02", "--mode", "worktree", "--no-fetch")
        assert st_flow2 is not None
        wt_flow2 = Path(st_flow2["workspace"])
        subprocess.run(
            [sys.executable, "-B", str(taskctl), "--repo", str(wt_flow2), "claim", "flow", "02"],
            check=True,
            capture_output=True,
            text=True,
        )
        (wt_flow2 / "s2.txt").write_text("slice2\n", encoding="utf-8")
        subprocess.run(
            [sys.executable, "-B", str(taskctl), "--repo", str(wt_flow2), "done", "flow", "02", "--check-all"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [sys.executable, "-B", str(taskctl), "--repo", str(wt_flow2), "complete-spec", "flow", "--check-all"],
            check=True,
            capture_output=True,
            text=True,
        )
        run_git(wt_flow2, "add", "-A")
        run_git(wt_flow2, "commit", "-m", "feat: complete flow 02")

        # Dry-run finish previews cleaning 'flow' without deleting it
        _, fin_s2_dry = run_workflow(wt_flow2, "finish", "--dry-run")
        assert fin_s2_dry is not None
        self.assertEqual([t["slug"] for t in fin_s2_dry["cleanup"]["tasks_cleaned"]], ["flow"])
        self.assertTrue(spec_p.is_file())

        # Real finish removes completed 'flow' and preserves tampered 'tampered' with warning
        _, fin_s2 = run_workflow(wt_flow2, "finish")
        assert fin_s2 is not None
        self.assertEqual((repo / "s2.txt").read_text(encoding="utf-8"), "slice2\n")
        self.assertEqual([t["slug"] for t in fin_s2["cleanup"]["tasks_cleaned"]], ["flow"])
        self.assertFalse((repo / ".workflow" / "tasks" / "flow").exists())
        self.assertTrue(tamp_spec.is_file())
        self.assertTrue(any("tampered" in w for w in fin_s2["cleanup"]["warnings"]))


if __name__ == "__main__":
    unittest.main()
