"""Unit tests for z-init (project bootstrapper) and managed Git hooks."""

from __future__ import annotations

import json
import os
import stat
import unittest
from pathlib import Path

from helpers import (
    cleanup_sandbox,
    init_bootstrapped_repo,
    make_sandbox,
    run_bootstrap,
    run_git,
)


class BootstrapAndHooksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = make_sandbox("bootstrap")

    def tearDown(self) -> None:
        cleanup_sandbox(self.sandbox)

    def test_init_new_repo_and_detect_polyglot_stacks(self) -> None:
        repo = self.sandbox / "poly"
        repo.mkdir()
        (repo / "go.mod").write_text("module example.com/poly\n", encoding="utf-8")
        (repo / "Cargo.toml").write_text("[package]\nname='poly'\n", encoding="utf-8")
        (repo / "package.json").write_text("{}\n", encoding="utf-8")

        proc = run_bootstrap(str(repo), "--init-git", "--main-policy", "local", "--json")
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(set(data["detected_stacks"]), {"go", "rust", "node"})

        cfg = json.loads((repo / ".agents" / "workflow.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["main_policy"], "local")
        self.assertEqual(cfg["merge_strategy"], "squash")
        self.assertEqual(cfg["workspace_mode"], "auto")
        self.assertEqual(cfg["worktree_root"], ".workflow/worktrees")
        self.assertEqual(cfg["cleanup"]["cache"]["mode"], "threshold")
        self.assertIn(".workflow/runtime", cfg["cleanup"]["always"])
        self.assertIn("dist", cfg["cleanup"]["always"])
        self.assertIn(".workflow/cache", cfg["cleanup"]["cache"]["targets"])
        self.assertIn("target", cfg["cleanup"]["cache"]["targets"])
        self.assertEqual(cfg["cleanup"]["custom_commands"], [])

        agents_text = (repo / "AGENTS.md").read_text(encoding="utf-8")
        agents_lines = agents_text.splitlines()
        self.assertLessEqual(len(agents_lines), 20)
        self.assertIn("代码化优先：", agents_text)
        self.assertIn("失败固化为门禁：", agents_text)
        self.assertIn(".workflow/", (repo / ".gitignore").read_text(encoding="utf-8"))
        self.assertTrue((repo / ".workflow" / "runtime").is_dir())
        self.assertTrue((repo / ".workflow" / "tasks").is_dir())
        self.assertTrue((repo / ".workflow" / "cache").is_dir())
        self.assertTrue((repo / ".workflow" / "worktrees").is_dir())
        self.assertTrue((repo / "docs" / "README.md").is_file())
        self.assertTrue((repo / "docs" / "rules" / "README.md").is_file())
        self.assertTrue((repo / "mise.toml").is_file())
        self.assertEqual(data["files"]["mise.toml"], "created")
        self.assertIn("affected modules", "\n".join(data["next_steps"]))
        self.assertIn("按影响范围", agents_text)
        self.assertIn("不跑全量", agents_text)

        hooks_path = run_git(repo, "config", "--get", "core.hooksPath").stdout.strip()
        self.assertEqual(hooks_path, ".githooks")
        for hook in ("pre-commit", "pre-push", "post-merge"):
            hp = repo / ".githooks" / hook
            self.assertTrue(hp.is_file())
            self.assertTrue(os.access(hp, os.X_OK))

    def test_idempotent_rerun_preserves_custom_fields_and_updates_explicit_policy(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")

        # Customize workflow.json, AGENTS.md, and .gitignore
        cfg_path = repo / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["cleanup"]["always"].append("custom-out")
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        agents_path = repo / "AGENTS.md"
        agents_path.write_text(agents_path.read_text(encoding="utf-8") + "\n- Custom rule\n", encoding="utf-8")
        docs_readme = repo / "docs" / "README.md"
        docs_readme.write_text("# Custom Docs Index\n", encoding="utf-8")
        rules_readme = repo / "docs" / "rules" / "README.md"
        rules_readme.write_text("# Custom Rules\n", encoding="utf-8")
        mise_toml = repo / "mise.toml"
        mise_toml.write_text('[tools]\npython = "3.14"\n\n[tasks.test]\nrun = "pytest -q"\n', encoding="utf-8")

        agents_before = agents_path.read_text(encoding="utf-8")
        gi_before = (repo / ".gitignore").read_text(encoding="utf-8")
        mise_before = mise_toml.read_text(encoding="utf-8")

        # Re-run with no explicit flags -> everything unchanged
        proc1 = run_bootstrap(str(repo), "--json")
        res1 = json.loads(proc1.stdout)
        self.assertEqual(res1["files"][".agents/workflow.json"], "unchanged")
        self.assertEqual(res1["files"][".gitignore"], "unchanged")
        self.assertEqual(res1["files"]["AGENTS.md"], "unchanged")
        self.assertEqual(res1["files"]["mise.toml"], "unchanged")
        self.assertEqual(res1["files"]["docs/README.md"], "unchanged")
        self.assertEqual(res1["files"]["docs/rules/README.md"], "unchanged")
        self.assertEqual(agents_path.read_text(encoding="utf-8"), agents_before)
        self.assertEqual((repo / ".gitignore").read_text(encoding="utf-8"), gi_before)
        self.assertEqual(mise_toml.read_text(encoding="utf-8"), mise_before)
        self.assertEqual(docs_readme.read_text(encoding="utf-8"), "# Custom Docs Index\n")
        self.assertEqual(rules_readme.read_text(encoding="utf-8"), "# Custom Rules\n")

        # Re-run switching main_policy to pr -> only policy updated, custom cleanup preserved
        proc2 = run_bootstrap(str(repo), "--main-policy", "pr", "--json")
        res2 = json.loads(proc2.stdout)
        self.assertEqual(res2["files"][".agents/workflow.json"], "updated")
        cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg_after["main_policy"], "pr")
        self.assertIn("custom-out", cfg_after["cleanup"]["always"])

    def test_refuses_to_overwrite_unmanaged_custom_hook_without_force(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        hook = repo / ".githooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
        hook.chmod(stat.S_IRWXU)

        proc = run_bootstrap(str(repo), check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Refusing to overwrite custom hook", proc.stderr)
        self.assertIn("echo custom", hook.read_text(encoding="utf-8"))

        run_bootstrap(str(repo), "--force-hooks")
        self.assertIn("Managed by dev-workflow", hook.read_text(encoding="utf-8"))

    def test_local_policy_hooks_block_direct_main_commit_allow_merge_and_push(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local", with_remote=True)

        # Direct commit on main is blocked
        (repo / "README.md").write_text("# Direct edit\n", encoding="utf-8")
        run_git(repo, "add", "README.md")
        blocked = run_git(repo, "commit", "-m", "bad direct commit", check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("direct commits on \"main\" are disabled", blocked.stderr)

        # Escape hatch works when explicitly invoked
        run_git(repo, "commit", "-m", "chore: escape hatch", env={"ALLOW_MAIN_COMMIT": "1"})

        # Feature branch commit works, and squash merge commit on main works in local mode
        run_git(repo, "switch", "-c", "feat/demo")
        (repo / "feature.txt").write_text("hello\n", encoding="utf-8")
        run_git(repo, "add", "feature.txt")
        run_git(repo, "commit", "-m", "feat: add feature")

        run_git(repo, "switch", "main")
        run_git(repo, "merge", "--squash", "feat/demo")
        run_git(repo, "commit", "-m", "feat: squash demo")

        # Direct push to main is allowed in local mode
        run_git(repo, "push", "origin", "main")

    def test_pr_policy_hooks_dynamically_block_main_commit_and_push(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local", with_remote=True)

        # Dynamically flip workflow.json main_policy to "pr" without reinstalling hooks
        cfg_path = repo / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["main_policy"] = "pr"
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        run_git(repo, "add", ".agents/workflow.json")
        run_git(repo, "commit", "-m", "chore: enable main protection", env={"ALLOW_MAIN_COMMIT": "1"})

        # Direct commit on main blocked
        (repo / "x.txt").write_text("x\n", encoding="utf-8")
        run_git(repo, "add", "x.txt")
        c_res = run_git(repo, "commit", "-m", "direct", check=False)
        self.assertNotEqual(c_res.returncode, 0)
        self.assertIn("main_policy=pr", c_res.stderr)
        run_git(repo, "reset", "--hard", "HEAD")

        # Even squash merge commit on main is blocked under pr policy
        run_git(repo, "switch", "-c", "feat/pr-demo")
        (repo / "pr.txt").write_text("pr\n", encoding="utf-8")
        run_git(repo, "add", "pr.txt")
        run_git(repo, "commit", "-m", "feat: pr work")

        # Pushing feature branch succeeds
        run_git(repo, "push", "-u", "origin", "feat/pr-demo")

        # Local squash merge on main blocked by pre-commit
        run_git(repo, "switch", "main")
        run_git(repo, "merge", "--squash", "feat/pr-demo")
        sq_res = run_git(repo, "commit", "-m", "squash", check=False)
        self.assertNotEqual(sq_res.returncode, 0)
        self.assertIn("main_policy=pr", sq_res.stderr)
        run_git(repo, "reset", "--hard", "HEAD")

        # Direct push to main blocked by pre-push
        push_res = run_git(repo, "push", "origin", "main", check=False)
        self.assertNotEqual(push_res.returncode, 0)
        self.assertIn("direct push to protected branch", push_res.stderr)

    def test_rejects_out_of_repo_worktree_root(self) -> None:
        repo = self.sandbox / "escape-check"
        repo.mkdir()
        outside = self.sandbox / "outside-wt"
        outside.mkdir()
        (repo / ".workflow").mkdir()
        (repo / ".workflow" / "sym-wt").symlink_to(outside)

        bad_values = [
            "~/.worktrees",
            "../outside-wt",
            str(outside),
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
            ".workflow/RUNTIME/sub",
            ".workflow/cache",
            ".workflow/tasks",
            ".workflow/TASKS/sub",
            ".workflow/sym-wt",
        ]
        for bad in bad_values:
            proc = run_bootstrap(
                str(repo), "--init-git", "--worktree-root", bad, check=False
            )
            self.assertNotEqual(proc.returncode, 0, f"Expected failure for worktree_root={bad!r}")

    def test_bootstrap_refuses_symlink_write_targets_without_partial_mutation(self) -> None:
        repo = self.sandbox / "sym-docs"
        repo.mkdir()
        outside_docs = self.sandbox / "outside-docs"
        outside_docs.mkdir()
        (repo / "docs").symlink_to(outside_docs)

        proc = run_bootstrap(str(repo), "--init-git", check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("symlink", proc.stderr.lower())
        self.assertEqual(list(outside_docs.iterdir()), [])
        self.assertFalse((repo / ".agents" / "workflow.json").exists())
        self.assertFalse((repo / ".git").exists())

        # Also reject symlinked .workflow directory before mutating anything
        repo2 = self.sandbox / "sym-wf"
        repo2.mkdir()
        outside_wf = self.sandbox / "outside-wf"
        outside_wf.mkdir()
        (repo2 / ".workflow").symlink_to(outside_wf)

        proc2 = run_bootstrap(str(repo2), "--init-git", check=False)
        self.assertNotEqual(proc2.returncode, 0)
        self.assertEqual(list(outside_wf.iterdir()), [])
        self.assertFalse((repo2 / ".agents" / "workflow.json").exists())

    def test_legacy_upgrade_atomic_on_failure_and_migrates_cleanly(self) -> None:
        repo = self.sandbox / "legacy-app"
        repo.mkdir()
        run_git(repo, "init", "-b", "main")
        (repo / ".agents").mkdir()
        legacy_cfg = {
            "schema_version": 1,
            "default_branch": "main",
            "main_policy": "local",
            "merge_strategy": "squash",
            "workspace_mode": "auto",
            "worktree_root": "~/.worktrees",
            "remote": "origin",
            "cleanup": {
                "always": [".runtime", "custom-out"],
                "cache": {"mode": "threshold", "threshold_mb": 2048, "targets": []},
                "custom_commands": [],
                "protected": [".env", ".env.*"],
            },
        }
        cfg_path = repo / ".agents" / "workflow.json"
        cfg_path.write_text(json.dumps(legacy_cfg, indent=2) + "\n", encoding="utf-8")
        legacy_agents = (
            "# legacy-app\n\n"
            "- 工作流配置（`main_policy` / 清理白名单）：`.agents/workflow.json`\n"
            "- 冷启动验证手册：`.agents/verify.md`\n"
            "- 临时运行产物统一写入 `.runtime/`（已忽略，合并收尾时自动清理）\n"
            "- 修改代码前后按 `verification-first` 锁契约并执行 `.agents/verify.md`。\n"
            "- Keep my custom note\n"
        )
        agents_path = repo / "AGENTS.md"
        agents_path.write_text(legacy_agents, encoding="utf-8")

        # 1. Upgrading without fixing legacy worktree_root fails atomically (zero partial write)
        fail = run_bootstrap(str(repo), "--main-policy", "pr", check=False)
        self.assertNotEqual(fail.returncode, 0)
        after_fail = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(after_fail["main_policy"], "local")
        self.assertEqual(agents_path.read_text(encoding="utf-8"), legacy_agents)

        # 2. Explicit upgrade migrates worktree_root, .runtime, cache target, AGENTS.md, and docs/
        ok_proc = run_bootstrap(
            str(repo), "--main-policy", "pr", "--worktree-root", ".workflow/worktrees", "--json"
        )
        ok_res = json.loads(ok_proc.stdout)
        self.assertTrue(ok_res["ok"])
        migrated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(migrated_cfg["main_policy"], "pr")
        self.assertEqual(migrated_cfg["worktree_root"], ".workflow/worktrees")
        self.assertIn(".workflow/runtime", migrated_cfg["cleanup"]["always"])
        self.assertNotIn(".runtime", migrated_cfg["cleanup"]["always"])
        self.assertIn("custom-out", migrated_cfg["cleanup"]["always"])
        self.assertIn(".workflow/cache", migrated_cfg["cleanup"]["cache"]["targets"])

        migrated_agents = agents_path.read_text(encoding="utf-8")
        self.assertIn(".workflow/", migrated_agents)
        self.assertNotIn(".runtime/", migrated_agents)
        self.assertIn("docs/agents/verify.md", migrated_agents)
        self.assertIn("docs/README.md", migrated_agents)
        self.assertIn("代码化优先：", migrated_agents)
        self.assertIn("失败固化为门禁：", migrated_agents)
        self.assertIn("- Keep my custom note", migrated_agents)

        # 3. Immediate re-run is strictly idempotent
        rerun = json.loads(run_bootstrap(str(repo), "--json").stdout)
        self.assertEqual(rerun["files"][".agents/workflow.json"], "unchanged")
        self.assertEqual(rerun["files"]["AGENTS.md"], "unchanged")
        self.assertEqual(rerun["files"]["docs/README.md"], "unchanged")

    def test_post_merge_cleans_untracked_runtime_and_reports_stale_branches(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        run_git(repo, "switch", "-c", "feat/hook-test")
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        run_git(repo, "add", "a.txt")
        run_git(repo, "commit", "-m", "feat: a")

        run_git(repo, "switch", "main")
        rt = repo / ".workflow" / "runtime"
        rt.mkdir(parents=True, exist_ok=True)
        (rt / "ephemeral.log").write_text("temp\n", encoding="utf-8")
        (rt / ".env").write_text("SECRET=1\n", encoding="utf-8")

        merged = run_git(repo, "merge", "--ff-only", "feat/hook-test")
        self.assertFalse((rt / "ephemeral.log").exists())
        self.assertEqual((rt / ".env").read_text(encoding="utf-8"), "SECRET=1\n")
        self.assertTrue(rt.is_dir())
        combined = merged.stdout + merged.stderr
        self.assertIn("feat/hook-test", combined)

    def test_post_merge_refuses_symlinked_workflow_parent_escape(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        run_git(repo, "switch", "-c", "feat/hook-escape")
        (repo / "b.txt").write_text("b\n", encoding="utf-8")
        run_git(repo, "add", "b.txt")
        run_git(repo, "commit", "-m", "feat: b")

        run_git(repo, "switch", "main")
        # Replace .workflow with a symlink to an external directory containing runtime/secret.txt
        import shutil

        shutil.rmtree(repo / ".workflow")
        outside_wf = self.sandbox / "outside-post-merge"
        (outside_wf / "runtime").mkdir(parents=True)
        outside_file = outside_wf / "runtime" / "keep.txt"
        outside_file.write_text("MUST_SURVIVE\n", encoding="utf-8")
        (repo / ".workflow").symlink_to(outside_wf)

        # Merge still succeeds (post-merge never blocks), and outside file survives untouched
        run_git(repo, "merge", "--ff-only", "feat/hook-escape")
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "MUST_SURVIVE\n")

    def test_preflight_blocks_file_collision_invalid_policy_and_external_gitdir(self) -> None:
        # 1. Existing .workflow/cache is a regular file -> fails atomically with zero policy mutation
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        (repo / ".workflow" / "cache").rmdir()
        (repo / ".workflow" / "cache").write_text("blocker\n", encoding="utf-8")
        (repo / ".workflow" / "runtime").rmdir()

        proc = run_bootstrap(str(repo), "--main-policy", "pr", check=False)
        self.assertNotEqual(proc.returncode, 0)
        cfg = json.loads((repo / ".agents" / "workflow.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["main_policy"], "local")
        self.assertFalse((repo / ".workflow" / "runtime").exists())

        # Restore directory and test invalid main_policy in existing workflow.json
        (repo / ".workflow" / "cache").unlink()
        (repo / ".workflow" / "cache").mkdir()
        (repo / ".workflow" / "runtime").mkdir()
        cfg["main_policy"] = "bogus"
        (repo / ".agents" / "workflow.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        proc_bad = run_bootstrap(str(repo), check=False)
        self.assertNotEqual(proc_bad.returncode, 0)

        # 2. Separate-git-dir outside repo must be refused before modifying external git config
        ext_repo = self.sandbox / "sep-worktree"
        ext_git = self.sandbox / "sep-gitdir"
        ext_repo.mkdir()
        run_git(ext_repo, "init", "-b", "main", f"--separate-git-dir={ext_git}")
        proc_ext = run_bootstrap(str(ext_repo), check=False)
        self.assertNotEqual(proc_ext.returncode, 0)
        self.assertIn("outside repository", proc_ext.stderr)
        hooks_cfg = run_git(ext_repo, "config", "--get", "core.hooksPath", check=False).stdout.strip()
        self.assertEqual(hooks_cfg, "")

        # 3. Minimal valid partial workflow.json (omitting default_branch) succeeds cleanly
        min_repo = self.sandbox / "minimal-cfg"
        min_repo.mkdir()
        run_git(min_repo, "init", "-b", "main")
        (min_repo / ".agents").mkdir()
        (min_repo / ".agents" / "workflow.json").write_text('{"main_policy": "local"}\n', encoding="utf-8")
        proc_min = run_bootstrap(str(min_repo), "--json")
        res_min = json.loads(proc_min.stdout)
        self.assertTrue(res_min["ok"])
        self.assertEqual(res_min["default_branch"], "main")
        self.assertEqual(res_min["main_policy"], "local")

    def test_bootstrap_ensures_permanent_rules_in_existing_agents_md_idempotently(self) -> None:
        # Case A: existing AGENTS.md without workflow pointer -> appends pointer + both permanent rules
        repo_a = self.sandbox / "existing-no-pointer"
        repo_a.mkdir()
        run_git(repo_a, "init", "-b", "main")
        agents_a = repo_a / "AGENTS.md"
        agents_a.write_text("# Legacy Service\n\n- Keep domain invariant X\n", encoding="utf-8")

        res_a1 = json.loads(run_bootstrap(str(repo_a), "--json").stdout)
        self.assertEqual(res_a1["files"]["AGENTS.md"], "appended-pointer")
        text_a = agents_a.read_text(encoding="utf-8")
        self.assertIn("- Keep domain invariant X", text_a)
        self.assertIn(".agents/workflow.json", text_a)
        self.assertIn("代码化优先：", text_a)
        self.assertIn("失败固化为门禁：", text_a)

        res_a2 = json.loads(run_bootstrap(str(repo_a), "--json").stdout)
        self.assertEqual(res_a2["files"]["AGENTS.md"], "unchanged")
        self.assertEqual(agents_a.read_text(encoding="utf-8"), text_a)

        # Case B: existing AGENTS.md WITH workflow pointer but missing one permanent rule -> inserts only missing rule
        repo_b, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        agents_b = repo_b / "AGENTS.md"
        agents_b.write_text(
            "# App B\n\n"
            "## 项目入口\n\n"
            "- 工作流配置：`.agents/workflow.json`\n\n"
            "## 仓库约定\n\n"
            "- 自定义约定\n"
            "- 代码化优先：已有自定义版本\n\n"
            "## 其他说明\n\n"
            "- 尾部备注\n",
            encoding="utf-8",
        )
        res_b1 = json.loads(run_bootstrap(str(repo_b), "--json").stdout)
        self.assertEqual(res_b1["files"]["AGENTS.md"], "appended-rules")
        text_b = agents_b.read_text(encoding="utf-8")
        self.assertEqual(text_b.count("代码化优先："), 1)
        self.assertEqual(text_b.count("失败固化为门禁："), 1)
        self.assertIn("- 自定义约定", text_b)
        self.assertIn("- 尾部备注", text_b)
        self.assertLess(text_b.index("失败固化为门禁："), text_b.index("## 其他说明"))

        res_b2 = json.loads(run_bootstrap(str(repo_b), "--json").stdout)
        self.assertEqual(res_b2["files"]["AGENTS.md"], "unchanged")
        self.assertEqual(agents_b.read_text(encoding="utf-8"), text_b)

        # Case C: commented-out rules do NOT count as active; bold custom rule IS recognized; missing docs pointers are filled; CRLF preserved
        repo_c = self.sandbox / "existing-edge-cases"
        repo_c.mkdir()
        run_git(repo_c, "init", "-b", "main")
        agents_c = repo_c / "AGENTS.md"
        crlf_initial = (
            "# App C\r\n"
            "\r\n"
            "- 工作流配置：`.agents/workflow.json`\r\n"
            "<!-- 代码化优先：被注释掉的占位 -->\r\n"
            "<!-- 失败固化为门禁：被注释掉的占位 -->\r\n"
            "- **代码化优先**：保留用户自定义粗体措辞\r\n"
        )
        agents_c.write_bytes(crlf_initial.encode("utf-8"))

        res_c1 = json.loads(run_bootstrap(str(repo_c), "--json").stdout)
        self.assertEqual(res_c1["files"]["AGENTS.md"], "appended-rules")
        raw_c = agents_c.read_bytes()
        self.assertIn(b"\r\n", raw_c)
        self.assertNotIn(b"\n", raw_c.replace(b"\r\n", b""))
        text_c = raw_c.decode("utf-8")
        # Bold custom rule preserved without adding a duplicate 代码化优先 line
        self.assertIn("- **代码化优先**：保留用户自定义粗体措辞", text_c)
        self.assertEqual(text_c.count("代码化优先"), 2)  # 1 in comment + 1 custom bold rule
        # Commented-out 失败固化为门禁 did NOT suppress appending the real active rule
        self.assertIn("- 失败固化为门禁：", text_c)
        # Missing docs pointers were filled alongside workflow pointer
        self.assertIn("docs/README.md", text_c)
        self.assertIn("docs/agents/verify.md", text_c)

        res_c2 = json.loads(run_bootstrap(str(repo_c), "--json").stdout)
        self.assertEqual(res_c2["files"]["AGENTS.md"], "unchanged")
        self.assertEqual(agents_c.read_bytes(), raw_c)

        # Case D: 4-backtick nested fence & multiline HTML comment containing pointer do NOT break idempotency or rule detection
        repo_e = self.sandbox / "nested-fence-and-multiline-comment"
        repo_e.mkdir()
        run_git(repo_e, "init", "-b", "main")
        agents_e = repo_e / "AGENTS.md"
        agents_e.write_text(
            "# App E\n\n"
            "<!--\n"
            "旧注释提及 .agents/workflow.json\n"
            "-->\n"
            "````markdown\n"
            "```text\n"
            "示例\n"
            "```\n"
            "- 代码化优先：仅位于四反引号围栏示例内\n"
            "- 失败固化为门禁：仅位于四反引号围栏示例内\n"
            "````\n\n"
            "- 工作流配置：`.agents/workflow.json`\n",
            encoding="utf-8",
        )
        res_e1 = json.loads(run_bootstrap(str(repo_e), "--json").stdout)
        self.assertEqual(res_e1["files"]["AGENTS.md"], "appended-rules")
        text_e = agents_e.read_text(encoding="utf-8")
        # Both real pointers placed AFTER the active workflow.json line, NOT inside multiline HTML comment
        self.assertLess(text_e.index("-->"), text_e.index("docs/README.md"))
        self.assertLess(text_e.index("-->"), text_e.index("docs/agents/verify.md"))
        # Real permanent rules appended outside the 4-backtick fence
        self.assertEqual(text_e.count("代码化优先："), 2)
        self.assertEqual(text_e.count("失败固化为门禁："), 2)
        res_e2 = json.loads(run_bootstrap(str(repo_e), "--json").stdout)
        self.assertEqual(res_e2["files"]["AGENTS.md"], "unchanged")
        self.assertEqual(agents_e.read_text(encoding="utf-8"), text_e)

        # Case E: >20 lines AGENTS.md surfaces a warning in bootstrap output
        repo_d = self.sandbox / "over-line-budget"
        repo_d.mkdir()
        run_git(repo_d, "init", "-b", "main")
        agents_d = repo_d / "AGENTS.md"
        body_lines = ["# App D", "- 工作流配置：`.agents/workflow.json`", *(f"- note {i}" for i in range(17))]
        agents_d.write_text("\n".join(body_lines) + "\n", encoding="utf-8")
        res_d = json.loads(run_bootstrap(str(repo_d), "--json").stdout)
        self.assertTrue(res_d["ok"])
        self.assertTrue(any("AGENTS.md" in w and "20" in w for w in res_d["warnings"]))

    def test_bootstrap_readonly_agents_md_or_git_dir_fails_atomically(self) -> None:
        repo = self.sandbox / "readonly-agents"
        repo.mkdir()
        run_git(repo, "init", "-b", "main")
        agents_md = repo / "AGENTS.md"
        agents_md.write_text("# RO\n\n- 工作流配置：`.agents/workflow.json`\n", encoding="utf-8")
        agents_md.chmod(0o444)

        def snapshot_paths(root: Path) -> set[str]:
            out: set[str] = set()
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(d for d in dirnames if d != ".git")
                for d in dirnames:
                    out.add((Path(dirpath) / d).relative_to(root).as_posix() + "/")
                for f in sorted(filenames):
                    out.add((Path(dirpath) / f).relative_to(root).as_posix())
            return out

        before_paths = snapshot_paths(repo)
        before_content = agents_md.read_bytes()
        try:
            proc_dry = run_bootstrap(str(repo), "--dry-run", check=False)
            self.assertNotEqual(proc_dry.returncode, 0)
            self.assertIn("not writable", proc_dry.stderr.lower())

            proc_real = run_bootstrap(str(repo), check=False)
            self.assertNotEqual(proc_real.returncode, 0)
            self.assertIn("not writable", proc_real.stderr.lower())

            # Zero partial files or directories created
            self.assertEqual(snapshot_paths(repo), before_paths)
            self.assertEqual(agents_md.read_bytes(), before_content)
        finally:
            agents_md.chmod(0o644)

        # Also test read-only .git directory (0555) blocking git config.lock
        repo_git = self.sandbox / "readonly-gitdir"
        repo_git.mkdir()
        run_git(repo_git, "init", "-b", "main")
        (repo_git / "AGENTS.md").write_text("# RO Git\n", encoding="utf-8")
        git_dir = repo_git / ".git"
        before_git_paths = snapshot_paths(repo_git)
        before_git_agents = (repo_git / "AGENTS.md").read_bytes()
        git_dir.chmod(0o555)
        try:
            proc_dry2 = run_bootstrap(str(repo_git), "--dry-run", check=False)
            self.assertNotEqual(proc_dry2.returncode, 0)
            proc_real2 = run_bootstrap(str(repo_git), check=False)
            self.assertNotEqual(proc_real2.returncode, 0)
            self.assertEqual(snapshot_paths(repo_git), before_git_paths)
            self.assertEqual((repo_git / "AGENTS.md").read_bytes(), before_git_agents)
        finally:
            git_dir.chmod(0o755)

        # Also test existing .git/config.lock fails pre-flight with zero writes
        repo_lock = self.sandbox / "locked-git-config"
        repo_lock.mkdir()
        run_git(repo_lock, "init", "-b", "main")
        (repo_lock / "AGENTS.md").write_text("# Locked\n", encoding="utf-8")
        (repo_lock / ".git" / "config.lock").write_text("", encoding="utf-8")
        before_lock_paths = snapshot_paths(repo_lock)
        before_lock_agents = (repo_lock / "AGENTS.md").read_bytes()

        proc_lock_dry = run_bootstrap(str(repo_lock), "--dry-run", check=False)
        self.assertNotEqual(proc_lock_dry.returncode, 0)
        self.assertIn("config.lock", proc_lock_dry.stderr)
        proc_lock_real = run_bootstrap(str(repo_lock), check=False)
        self.assertNotEqual(proc_lock_real.returncode, 0)
        self.assertIn("config.lock", proc_lock_real.stderr)
        self.assertEqual(snapshot_paths(repo_lock), before_lock_paths)
        self.assertEqual((repo_lock / "AGENTS.md").read_bytes(), before_lock_agents)

    def test_bootstrap_refuses_existing_hooks_path_or_active_default_hooks(self) -> None:
        """P1-4: Never silently disable existing core.hooksPath or active .git/hooks/* without --force-hooks."""
        # Case 1: Custom core.hooksPath (e.g., tools/hooks or husky)
        repo1 = self.sandbox / "existing-hookspath"
        repo1.mkdir()
        run_git(repo1, "init", "-b", "main")
        (repo1 / "tools" / "hooks").mkdir(parents=True)
        (repo1 / "tools" / "hooks" / "post-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (repo1 / "tools" / "hooks" / "post-commit").chmod(0o755)
        run_git(repo1, "config", "core.hooksPath", "tools/hooks")

        for extra in (("--dry-run",), ()):
            proc = run_bootstrap(str(repo1), *extra, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("core.hooksPath", proc.stderr)
            self.assertEqual(
                run_git(repo1, "config", "--get", "core.hooksPath").stdout.strip(),
                "tools/hooks",
            )
            self.assertFalse((repo1 / ".agents").exists())
            self.assertFalse((repo1 / ".githooks").exists())

        # Explicit --force-hooks takes over cleanly
        res1 = json.loads(run_bootstrap(str(repo1), "--force-hooks", "--json").stdout)
        self.assertTrue(res1["ok"])
        self.assertEqual(run_git(repo1, "config", "--get", "core.hooksPath").stdout.strip(), ".githooks")

        # Case 2: Active executable hook in .git/hooks/ (while .sample hooks alone are allowed)
        repo2 = self.sandbox / "existing-git-hooks"
        repo2.mkdir()
        run_git(repo2, "init", "-b", "main")
        hooks_dir = repo2 / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        sample_hook = hooks_dir / "pre-commit.sample"
        sample_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        sample_hook.chmod(0o755)
        # Executable .sample alone must NOT block bootstrap (--dry-run succeeds)
        proc_sample = run_bootstrap(str(repo2), "--dry-run", check=False)
        self.assertEqual(proc_sample.returncode, 0, proc_sample.stderr)

        # Adding an active executable non-sample hook blocks both --dry-run and real run
        active_hook = hooks_dir / "commit-msg"
        active_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        active_hook.chmod(0o755)
        for extra in (("--dry-run",), ()):
            proc = run_bootstrap(str(repo2), *extra, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("commit-msg", proc.stderr)
            self.assertEqual(run_git(repo2, "config", "--get", "core.hooksPath", check=False).stdout.strip(), "")
            self.assertFalse((repo2 / ".agents").exists())

        res2 = json.loads(run_bootstrap(str(repo2), "--force-hooks", "--json").stdout)
        self.assertTrue(res2["ok"])
        self.assertEqual(run_git(repo2, "config", "--get", "core.hooksPath").stdout.strip(), ".githooks")

        # Case 3: Leading/trailing spaces in core.hooksPath are preserved and NOT stripped away
        repo3 = self.sandbox / "spaced-hookspath"
        repo3.mkdir()
        run_git(repo3, "init", "-b", "main")
        spaced_path = " my hooks "
        run_git(repo3, "config", "core.hooksPath", spaced_path)
        proc3 = run_bootstrap(str(repo3), "--dry-run", check=False)
        self.assertNotEqual(proc3.returncode, 0)
        self.assertIn(repr(spaced_path), proc3.stderr)
        proc3_real = run_bootstrap(str(repo3), check=False)
        self.assertNotEqual(proc3_real.returncode, 0)
        self.assertFalse((repo3 / ".agents").exists())

        # Case 4: --init-git respects inherited core.hooksPath (global/env) on both existing and new dirs
        inherited_env = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": "tools/global-hooks",
        }
        repo4_exist = self.sandbox / "init-git-inherited-exist"
        repo4_exist.mkdir()
        for extra in (("--dry-run",), ()):
            proc4 = run_bootstrap(str(repo4_exist), "--init-git", *extra, check=False, env=inherited_env)
            self.assertNotEqual(proc4.returncode, 0)
            self.assertIn("core.hooksPath", proc4.stderr)
            self.assertFalse((repo4_exist / ".git").exists())
            self.assertFalse((repo4_exist / ".agents").exists())
        repo4_new = self.sandbox / "init-git-inherited-new"
        for extra in (("--dry-run",), ()):
            proc4_new = run_bootstrap(str(repo4_new), "--init-git", *extra, check=False, env=inherited_env)
            self.assertNotEqual(proc4_new.returncode, 0)
            self.assertFalse(repo4_new.exists())
        # Non-existent dir with clean env: --init-git --dry-run succeeds consistently with real run without creating dir
        repo4_clean_new = self.sandbox / "init-git-clean-new"
        proc4_dry_ok = run_bootstrap(str(repo4_clean_new), "--init-git", "--dry-run", "--json")
        self.assertTrue(json.loads(proc4_dry_ok.stdout)["ok"])
        self.assertFalse(repo4_clean_new.exists())
        res4_force = json.loads(
            run_bootstrap(str(repo4_exist), "--init-git", "--force-hooks", "--json", env=inherited_env).stdout
        )
        self.assertTrue(res4_force["ok"])

        # Case 5: --init-git respects active hooks in absolute AND relative GIT_TEMPLATE_DIR/hooks
        tpl_dir = self.sandbox / "custom-git-template"
        (tpl_dir / "hooks").mkdir(parents=True)
        tpl_hook = tpl_dir / "hooks" / "commit-msg"
        tpl_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        tpl_hook.chmod(0o755)

        repo5 = self.sandbox / "init-git-template-hooks"
        repo5.mkdir()
        for tpl_val in (str(tpl_dir), "../custom-git-template"):
            tpl_env = {"GIT_TEMPLATE_DIR": tpl_val}
            for extra in (("--dry-run",), ()):
                proc5 = run_bootstrap(str(repo5), "--init-git", *extra, check=False, env=tpl_env)
                self.assertNotEqual(proc5.returncode, 0)
                self.assertIn("commit-msg", proc5.stderr)
                self.assertFalse((repo5 / ".git").exists())
                self.assertFalse((repo5 / ".agents").exists())
        res5_force = json.loads(
            run_bootstrap(str(repo5), "--init-git", "--force-hooks", "--json", env={"GIT_TEMPLATE_DIR": str(tpl_dir)}).stdout
        )
        self.assertTrue(res5_force["ok"])

    def test_bootstrap_ignores_fenced_headings_when_appending_permanent_rules(self) -> None:
        """#7: Heading search in _append_missing_permanent_rules must ignore code fences and comments."""
        # Case A: ## 仓库约定 appears ONLY inside a code fence -> must NOT insert rules inside the fence
        repo_a = self.sandbox / "fenced-heading-only"
        repo_a.mkdir()
        run_git(repo_a, "init", "-b", "main")
        agents_a = repo_a / "AGENTS.md"
        agents_a.write_text(
            "# App Fence A\n\n"
            "- 工作流配置：`.agents/workflow.json`\n\n"
            "```markdown\n"
            "## 仓库约定\n"
            "- 示例规则\n"
            "```\n",
            encoding="utf-8",
        )
        res_a1 = json.loads(run_bootstrap(str(repo_a), "--json").stdout)
        self.assertEqual(res_a1["files"]["AGENTS.md"], "appended-rules")
        text_a = agents_a.read_text(encoding="utf-8")
        # Real permanent rules appended AFTER the closing code fence
        fence_close = text_a.rindex("```")
        self.assertGreater(text_a.index("代码化优先："), fence_close)
        self.assertGreater(text_a.index("失败固化为门禁："), fence_close)
        # Strictly idempotent on rerun (no infinite duplicate insertion!)
        res_a2 = json.loads(run_bootstrap(str(repo_a), "--json").stdout)
        self.assertEqual(res_a2["files"]["AGENTS.md"], "unchanged")
        self.assertEqual(agents_a.read_text(encoding="utf-8"), text_a)

        # Case B: Real ## 仓库约定 contains a fenced block with a fake ## Heading inside it
        repo_b = self.sandbox / "fenced-sub-heading"
        repo_b.mkdir()
        run_git(repo_b, "init", "-b", "main")
        agents_b = repo_b / "AGENTS.md"
        agents_b.write_text(
            "# App Fence B\n\n"
            "- 工作流配置：`.agents/workflow.json`\n\n"
            "## 仓库约定\n\n"
            "```markdown\n"
            "## 伪造标题\n"
            "```\n\n"
            "- 已有约定\n\n"
            "## 后续章节\n",
            encoding="utf-8",
        )
        res_b1 = json.loads(run_bootstrap(str(repo_b), "--json").stdout)
        self.assertEqual(res_b1["files"]["AGENTS.md"], "appended-rules")
        text_b = agents_b.read_text(encoding="utf-8")
        fence_close_b = text_b.rindex("```")
        self.assertGreater(text_b.index("代码化优先："), fence_close_b)
        self.assertLess(text_b.index("代码化优先："), text_b.index("## 后续章节"))
        res_b2 = json.loads(run_bootstrap(str(repo_b), "--json").stdout)
        self.assertEqual(res_b2["files"]["AGENTS.md"], "unchanged")
        self.assertEqual(agents_b.read_text(encoding="utf-8"), text_b)

        # Case C: No target section + unclosed trailing fence or HTML comment -> inserts BEFORE unclosed block and stays idempotent
        for label, tail in (
            ("unclosed-fence", "```markdown\nstill open at eof\n"),
            ("unclosed-comment", "<!-- still open comment at eof\n"),
        ):
            repo_u = self.sandbox / f"tail-{label}"
            repo_u.mkdir()
            run_git(repo_u, "init", "-b", "main")
            agents_u = repo_u / "AGENTS.md"
            agents_u.write_text(
                "# App Unclosed\n\n"
                "- 工作流配置：`.agents/workflow.json`\n\n"
                + tail,
                encoding="utf-8",
            )
            res_u1 = json.loads(run_bootstrap(str(repo_u), "--json").stdout)
            self.assertEqual(res_u1["files"]["AGENTS.md"], "appended-rules")
            text_u = agents_u.read_text(encoding="utf-8")
            self.assertLess(text_u.index("代码化优先："), text_u.index(tail.splitlines()[0]))
            self.assertLess(text_u.index("失败固化为门禁："), text_u.index(tail.splitlines()[0]))
            res_u2 = json.loads(run_bootstrap(str(repo_u), "--json").stdout)
            self.assertEqual(res_u2["files"]["AGENTS.md"], "unchanged")
            self.assertEqual(agents_u.read_text(encoding="utf-8"), text_u)

        # Case D: No workflow pointer + trailing unclosed fence -> inserts Workflow block BEFORE unclosed fence
        repo_np = self.sandbox / "no-ptr-unclosed-fence"
        repo_np.mkdir()
        run_git(repo_np, "init", "-b", "main")
        agents_np = repo_np / "AGENTS.md"
        agents_np.write_text("# Legacy\n\n```text\nunclosed\n", encoding="utf-8")
        res_np1 = json.loads(run_bootstrap(str(repo_np), "--json").stdout)
        self.assertEqual(res_np1["files"]["AGENTS.md"], "appended-pointer")
        text_np = agents_np.read_text(encoding="utf-8")
        self.assertLess(text_np.index(".agents/workflow.json"), text_np.index("```text"))
        res_np2 = json.loads(run_bootstrap(str(repo_np), "--json").stdout)
        self.assertEqual(res_np2["files"]["AGENTS.md"], "unchanged")
        self.assertEqual(agents_np.read_text(encoding="utf-8"), text_np)

        # Case E: Inline unclosed HTML comment at end of workflow.json pointer line -> pointers & rules inserted BEFORE comment and strictly idempotent
        repo_inline = self.sandbox / "inline-unclosed-comment"
        repo_inline.mkdir()
        run_git(repo_inline, "init", "-b", "main")
        agents_inline = repo_inline / "AGENTS.md"
        agents_inline.write_text(
            "# App Inline\n\n- 工作流配置：`.agents/workflow.json` <!-- unclosed note\n",
            encoding="utf-8",
        )
        res_i1 = json.loads(run_bootstrap(str(repo_inline), "--json").stdout)
        self.assertEqual(res_i1["files"]["AGENTS.md"], "appended-rules")
        text_i = agents_inline.read_text(encoding="utf-8")
        comment_pos = text_i.index("<!-- unclosed note")
        self.assertLess(text_i.index("docs/README.md"), comment_pos)
        self.assertLess(text_i.index("docs/agents/verify.md"), comment_pos)
        self.assertLess(text_i.index("代码化优先："), comment_pos)
        self.assertLess(text_i.index("失败固化为门禁："), comment_pos)
        res_i2 = json.loads(run_bootstrap(str(repo_inline), "--json").stdout)
        self.assertEqual(res_i2["files"]["AGENTS.md"], "unchanged")
        self.assertEqual(agents_inline.read_text(encoding="utf-8"), text_i)

    def test_pre_commit_enforces_mise_toml_two_line_limit_on_staged_blob(self) -> None:
        repo, _, _ = init_bootstrapped_repo(self.sandbox, main_policy="local")
        run_git(repo, "switch", "-c", "feat/mise-hook")
        mise_path = repo / "mise.toml"

        # 1. Valid 2-line task, 2-element array, external file task, and 3-item sources metadata -> allowed
        mise_path.write_text(
            '[tools]\npython = "3.14"\n\n'
            "[tasks.short]\n"
            'sources = ["a.py", "b.py", "c.py"]\n'
            'run = """\n'
            "echo step1\n"
            "echo step2\n"
            '"""\n\n'
            "[tasks.arr]\n"
            'run = ["echo a", "echo b"]\n\n'
            "[tasks.ext]\n"
            'file = "scripts/run.sh"\n',
            encoding="utf-8",
        )
        run_git(repo, "add", "mise.toml")
        # Even if working tree has an unstaged 3-line edit, staged blob is valid -> commit succeeds
        mise_path.write_text(
            '[tasks.bad]\nrun = """\necho 1\necho 2\necho 3\n"""\n',
            encoding="utf-8",
        )
        run_git(repo, "commit", "-m", "chore: valid mise tasks")

        # 2. Staging the 3-line task blocks commit on feature branch
        run_git(repo, "add", "mise.toml")
        bad_ml = run_git(repo, "commit", "-m", "bad 3-line", check=False)
        self.assertNotEqual(bad_ml.returncode, 0)
        self.assertIn("2-line", bad_ml.stderr)
        self.assertIn("bad", bad_ml.stderr)

        # 3. Staging a 3-element array blocks commit
        mise_path.write_text(
            '[tasks.arr3]\nrun = ["echo 1", "echo 2", "echo 3"]\n',
            encoding="utf-8",
        )
        run_git(repo, "add", "mise.toml")
        bad_arr = run_git(repo, "commit", "-m", "bad array", check=False)
        self.assertNotEqual(bad_arr.returncode, 0)
        self.assertIn("arr3", bad_arr.stderr)

        # 4. Staging invalid TOML syntax blocks commit
        mise_path.write_text('[tasks.broken\nrun = "echo 1"\n', encoding="utf-8")
        run_git(repo, "add", "mise.toml")
        bad_syn = run_git(repo, "commit", "-m", "bad toml", check=False)
        self.assertNotEqual(bad_syn.returncode, 0)
        self.assertIn("invalid staged mise.toml", bad_syn.stderr.lower())

        # 5. Deleting mise.toml does not crash pre-commit
        run_git(repo, "rm", "-f", "mise.toml")
        run_git(repo, "commit", "-m", "chore: remove mise.toml")

    def test_bootstrap_invalid_default_branch_leaves_zero_files_on_new_target(self) -> None:
        for idx, bad_branch in enumerate(("", "bad..branch", "-leading", "HEAD", "@")):
            target = self.sandbox / f"bad-branch-{idx}"
            self.assertFalse(target.exists())

            proc_dry = run_bootstrap(
                str(target), "--init-git", f"--default-branch={bad_branch}", "--dry-run", "--json", check=False
            )
            self.assertNotEqual(proc_dry.returncode, 0, f"--dry-run accepted {bad_branch!r}")
            self.assertIn("default-branch", proc_dry.stderr.lower())
            self.assertFalse(target.exists(), f"--dry-run created directory for {bad_branch!r}")

            proc_real = run_bootstrap(
                str(target), "--init-git", f"--default-branch={bad_branch}", "--json", check=False
            )
            self.assertNotEqual(proc_real.returncode, 0, f"real run accepted {bad_branch!r}")
            self.assertIn("default-branch", proc_real.stderr.lower())
            self.assertFalse(target.exists(), f"real run left partial directory for {bad_branch!r}")

    def test_full_audit_hardening_schema_hook_tamper_atomic_init_verify_and_rules_links(self) -> None:
        # 1. P0-1: Non-list cleanup.always ("dist" string) rejected by bootstrap --dry-run and real run
        repo_bad_cfg, _, _ = init_bootstrapped_repo(self.sandbox, name="bad-schema", main_policy="local")
        cfg_path = repo_bad_cfg / ".agents" / "workflow.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["cleanup"]["always"] = "dist"
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        proc_schema_dry = run_bootstrap(str(repo_bad_cfg), "--dry-run", "--json", check=False)
        self.assertNotEqual(proc_schema_dry.returncode, 0)
        self.assertIn("cleanup.always", proc_schema_dry.stderr)
        proc_schema_real = run_bootstrap(str(repo_bad_cfg), "--json", check=False)
        self.assertNotEqual(proc_schema_real.returncode, 0)

        # 2. P0-2: Malformed workflow.json causes BOTH pre-commit and pre-push to fail closed (never degrade pr->local)
        repo_fc, _, _ = init_bootstrapped_repo(
            self.sandbox, name="fail-closed", main_policy="pr", with_remote=True
        )
        (repo_fc / ".agents" / "workflow.json").write_text("{broken json\n", encoding="utf-8")
        (repo_fc / "x.txt").write_text("x\n", encoding="utf-8")
        run_git(repo_fc, "add", "x.txt")
        proc_pc = run_git(repo_fc, "commit", "-m", "should fail closed", check=False)
        self.assertNotEqual(proc_pc.returncode, 0)
        self.assertIn("workflow.json", proc_pc.stderr)
        proc_pp = run_git(repo_fc, "push", "origin", "main", check=False)
        self.assertNotEqual(proc_pp.returncode, 0)
        self.assertIn("workflow.json", proc_pp.stderr)

        # Restore valid workflow.json and verify staged 160000 gitlink at mise.toml is blocked by pre-commit
        run_git(repo_fc, "checkout", "--", ".agents/workflow.json")
        run_git(repo_fc, "reset", "--hard", "HEAD")
        run_git(repo_fc, "switch", "-c", "feat/gitlink-mise")
        sub_src = self.sandbox / "sub-mise-src"
        sub_src.mkdir()
        run_git(sub_src, "init", "-b", "main")
        (sub_src / "a.txt").write_text("sub\n", encoding="utf-8")
        run_git(sub_src, "add", "a.txt")
        run_git(sub_src, "commit", "-m", "init sub")
        run_git(repo_fc, "rm", "-f", "mise.toml")
        run_git(
            repo_fc,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            str(sub_src),
            "mise.toml",
        )
        proc_gl = run_git(repo_fc, "commit", "-m", "gitlink mise.toml", check=False)
        self.assertNotEqual(proc_gl.returncode, 0)
        self.assertIn("160000", proc_gl.stderr)

        # 3. P0-3: Locally modified managed hook is refused without --force-hooks, upgraded with --force-hooks
        repo_hk, _, _ = init_bootstrapped_repo(self.sandbox, name="hook-tamper", main_policy="local")
        pc_hook = repo_hk / ".githooks" / "pre-commit"
        tampered = pc_hook.read_text(encoding="utf-8") + "\n# local custom check\n"
        pc_hook.write_text(tampered, encoding="utf-8")
        proc_tamper_dry = run_bootstrap(str(repo_hk), "--dry-run", "--json", check=False)
        self.assertNotEqual(proc_tamper_dry.returncode, 0)
        self.assertIn("locally modified", proc_tamper_dry.stderr.lower())
        proc_tamper = run_bootstrap(str(repo_hk), "--json", check=False)
        self.assertNotEqual(proc_tamper.returncode, 0)
        self.assertEqual(pc_hook.read_text(encoding="utf-8"), tampered)
        proc_force = run_bootstrap(str(repo_hk), "--force-hooks", "--json")
        self.assertEqual(json.loads(proc_force.stdout)["hooks"]["pre-commit"], "updated")

        # 4. P1-12: New non-existent target with failing git init leaves ZERO directory or files on disk
        target_fail = self.sandbox / "nested-atomic" / "fail-init"
        self.assertFalse(target_fail.parent.exists())
        proc_gi = run_bootstrap(
            str(target_fail),
            "--init-git",
            "--json",
            check=False,
            env={"GIT_DEFAULT_HASH": "bogus-hash-algo"},
        )
        self.assertNotEqual(proc_gi.returncode, 0)
        self.assertFalse(target_fail.exists())
        self.assertFalse(target_fail.parent.exists())

        # 5. P1-13: Multi-stack mise.toml wires explicit-only test-all depends (no misleading check task / no fake-green echo); no-stack uses explicit exit 1
        repo_multi = self.sandbox / "multi-stack-check"
        repo_multi.mkdir()
        (repo_multi / "go.mod").write_text("module example.com/m\n", encoding="utf-8")
        (repo_multi / "package.json").write_text("{}\n", encoding="utf-8")
        run_bootstrap(str(repo_multi), "--init-git", "--json")
        multi_mise = (repo_multi / "mise.toml").read_text(encoding="utf-8")
        self.assertIn(
            '[tasks.test-all]\ndescription = "Run all detected full test suites (explicit request only)"\ndepends = ["test-all:go", "test-all:node"]',
            multi_mise,
        )
        self.assertNotIn("[tasks.check]", multi_mise)
        self.assertNotIn("echo 'Configure", multi_mise)

        repo_single = self.sandbox / "single-stack-check"
        repo_single.mkdir()
        (repo_single / "go.mod").write_text("module example.com/s\n", encoding="utf-8")
        run_bootstrap(str(repo_single), "--init-git", "--json")
        single_mise = (repo_single / "mise.toml").read_text(encoding="utf-8")
        self.assertIn("[tasks.test-all]", single_mise)
        self.assertIn("explicit request only", single_mise)
        self.assertNotIn("[tasks.check]", single_mise)

        repo_nostack = self.sandbox / "no-stack-check"
        res_ns = json.loads(
            run_bootstrap(str(repo_nostack), "--init-git", "--main-policy", "pr", "--json").stdout
        )
        ns_mise = (repo_nostack / "mise.toml").read_text(encoding="utf-8")
        self.assertIn("exit 1", ns_mise)
        # P2-8: Empty repo next_steps mentions initial commit and ALLOW_MAIN_PUSH for pr policy
        joined_steps = "\n".join(res_ns["next_steps"])
        self.assertIn("initial commit", joined_steps.lower())
        self.assertIn("ALLOW_MAIN_PUSH=1", joined_steps)

        # 6. P2-6 & P2-7: Existing .agents/verify.md aligns AGENTS.md pointer; docs/rules/* without README avoids dead link
        repo_compat = self.sandbox / "compat-docs"
        repo_compat.mkdir()
        run_git(repo_compat, "init", "-b", "main")
        (repo_compat / ".agents").mkdir()
        (repo_compat / ".agents" / "verify.md").write_text("# Legacy Verify\n", encoding="utf-8")
        (repo_compat / "AGENTS.md").write_text("# Custom App\n", encoding="utf-8")
        (repo_compat / "docs" / "rules").mkdir(parents=True)
        (repo_compat / "docs" / "rules" / "style.md").write_text("# Style\n", encoding="utf-8")
        run_bootstrap(str(repo_compat), "--json")
        agents_text = (repo_compat / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(".agents/verify.md", agents_text)
        self.assertNotIn("docs/agents/verify.md", agents_text)
        docs_readme = (repo_compat / "docs" / "README.md").read_text(encoding="utf-8")
        self.assertIn("(rules/)", docs_readme)
        self.assertNotIn("(rules/README.md)", docs_readme)

        # 7. R1 P2-7: next_steps acknowledges existing .agents/verify.md rather than asking to create docs/agents/verify.md
        res_compat = json.loads(run_bootstrap(str(repo_compat), "--json").stdout)
        joined_compat = "\n".join(res_compat["next_steps"])
        self.assertIn(".agents/verify.md", joined_compat)
        self.assertIn("affected modules", joined_compat)
        self.assertEqual((repo_compat / ".agents" / "verify.md").read_text(encoding="utf-8"), "# Legacy Verify\n")
        self.assertNotIn("docs/agents/verify.md", joined_compat)

        # 8. R1 P0-4 & P1-1: Invalid default_branch ref, null fields, Infinity, bool worktree_root, empty remote, list enum
        repo_r1, _, _ = init_bootstrapped_repo(self.sandbox, name="r1-schema", main_policy="pr", with_remote=True)
        orig_cfg_text = (repo_r1 / ".agents" / "workflow.json").read_text(encoding="utf-8")
        invalid_payloads = [
            '{"default_branch": "bad branch", "main_policy": "pr"}\n',
            '{"default_branch": "main", "main_policy": "pr", "cleanup": {"cache": {"targets": 123}}}\n',
            '{"default_branch": "main", "main_policy": "pr", "worktree_root": ".workflow/cache"}\n',
            '{"default_branch": "main", "main_policy": "pr", "worktree_root": ".workflow/tasks"}\n',
            '{"default_branch": "main", "main_policy": null}\n',
            '{"default_branch": "main", "cleanup": {"always": null}}\n',
            '{"default_branch": "main", "cleanup": {"cache": {"threshold_mb": 1e999}}}\n',
            '{"default_branch": "main", "worktree_root": false}\n',
            '{"default_branch": "main", "remote": ""}\n',
            '{"default_branch": "main", "merge_strategy": ["squash"]}\n',
        ]
        run_git(repo_r1, "switch", "-c", "feat/hook-schema")
        for idx, raw_bad in enumerate(invalid_payloads):
            (repo_r1 / ".agents" / "workflow.json").write_text(raw_bad, encoding="utf-8")
            p_bs = run_bootstrap(str(repo_r1), "--dry-run", "--json", check=False)
            self.assertNotEqual(p_bs.returncode, 0, f"bootstrap accepted payload #{idx}: {raw_bad}")
            self.assertNotIn("TypeError", p_bs.stderr)
            # Hooks must ALSO fail closed on invalid ref / numeric targets / reserved worktree_root even from feature branch!
            if idx in (0, 1, 2, 3):
                (repo_r1 / f"h{idx}.txt").write_text("x\n", encoding="utf-8")
                run_git(repo_r1, "add", f"h{idx}.txt")
                p_hk_c = run_git(repo_r1, "commit", "-m", "bad cfg", check=False)
                self.assertNotEqual(p_hk_c.returncode, 0, f"pre-commit accepted payload #{idx}")
                p_hk_p = run_git(repo_r1, "push", "origin", "feat/hook-schema", check=False)
                self.assertNotEqual(p_hk_p.returncode, 0, f"pre-push accepted payload #{idx}")
        (repo_r1 / ".agents" / "workflow.json").write_text(orig_cfg_text, encoding="utf-8")

        # 9. R1 P1-2: Unmodified previous official hooks upgrade cleanly WITHOUT --force-hooks
        from helpers import REPO_ROOT as DEV_REPO_ROOT

        repo_upg, _, _ = init_bootstrapped_repo(self.sandbox, name="hook-upgrade-prev", main_policy="local")
        for hname in ("pre-commit", "pre-push", "post-merge"):
            old_blob = run_git(
                DEV_REPO_ROOT, "show", f"ab4b9de:skills/z-init/templates/hooks/{hname}", check=False
            )
            if old_blob.returncode != 0:
                old_blob = run_git(
                    DEV_REPO_ROOT, "show", f"f94032ed:skills/project-bootstrap/templates/hooks/{hname}", check=False
                )
            if old_blob.returncode == 0:
                (repo_upg / ".githooks" / hname).write_text(old_blob.stdout, encoding="utf-8")
                (repo_upg / ".githooks" / hname).chmod(0o755)
        res_upg_dry = json.loads(run_bootstrap(str(repo_upg), "--dry-run", "--json").stdout)
        self.assertTrue(res_upg_dry["ok"])
        res_upg = json.loads(run_bootstrap(str(repo_upg), "--json").stdout)
        self.assertTrue(res_upg["ok"])
        self.assertEqual(res_upg["hooks"]["pre-commit"], "updated")

        # 10. R1 P2-2 & P2-3: Long valid repo name (238 chars) succeeds with short stage prefix & normal umask mode (not 0700)
        long_parent = self.sandbox / "long-parent"
        long_repo = long_parent / ("a" * 238)
        cur_umask = os.umask(0o022)
        os.umask(cur_umask)
        expected_mode = 0o777 & ~cur_umask
        run_bootstrap(str(long_repo), "--init-git", "--json")
        self.assertTrue(long_repo.is_dir())
        actual_mode = stat.S_IMODE(long_repo.stat().st_mode)
        self.assertEqual(actual_mode, expected_mode, f"Expected {oct(expected_mode)}, got {oct(actual_mode)}")


if __name__ == "__main__":
    unittest.main()
