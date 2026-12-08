"""Coordinator identity gate and target model resolver tests for z-team."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import subprocess
import unittest
from pathlib import Path
from typing import Any

from helpers import T3_TEAM_DIR, cleanup_sandbox, make_sandbox

SKILL_DIR = T3_TEAM_DIR
SCRIPT = SKILL_DIR / "scripts" / "resolve_team.py"
CONFIG = SKILL_DIR / "config" / "models.json"


def _provider(
    name: str,
    model_ids: list[str],
    effort_option: str,
    supported_efforts: list[str],
    **extra: Any,
) -> dict[str, Any]:
    return {
        "providerInstanceId": name,
        "canRunChildTask": True,
        "canRunCrossProviderChildTask": True,
        "models": [
            {"id": model, "options": [{"id": effort_option, "values": supported_efforts}]}
            for model in model_ids
        ],
        **extra,
    }


class TeamTestCase(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sandbox = make_sandbox("z-team")
        self.addCleanup(cleanup_sandbox, self.sandbox)
        self.temp = self.sandbox / "tmp"
        self.temp.mkdir()
        self.env = dict(
            os.environ,
            TMPDIR=str(self.temp),
            TMP=str(self.temp),
            TEMP=str(self.temp),
            PYTHONDONTWRITEBYTECODE="1",
        )


class CoordinatorGateTests(TeamTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project = self.sandbox / "project"
        self.project.mkdir()
        self.env["T3CODE_THREAD_ID"] = "thread-1"
        self.thread: dict[str, Any] = {
            "threadId": "thread-1",
            "createdBy": "user",
            "creationSource": "web",
            "relationshipToParent": None,
            "parentThreadId": None,
            "providerInstanceId": "provider",
            "model": "model",
        }

    def check(self, payload: Any, *, success: bool = True, entrypoint: bool = False) -> dict[str, Any]:
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        command = [sys.executable, "-B", str(SCRIPT), "coordinator"]
        if entrypoint:
            command.append("--entrypoint")
        proc = subprocess.run(
            command,
            input=raw,
            cwd=str(self.project),
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0 if success else 1, proc.stdout + proc.stderr)
        output = json.loads(proc.stdout)
        self.assertEqual(output["isCoordinator"], success)
        return output

    def test_user_top_level_web_and_mobile(self) -> None:
        expected = {
            "isCoordinator": True,
            "threadId": "thread-1",
            "providerInstanceId": "provider",
            "model": "model",
        }
        self.assertEqual(self.check(self.thread), expected)
        self.assertEqual(self.check({"thread": {**self.thread, "creationSource": "mobile"}}), expected)

    def test_private_entrypoint_requires_matching_user_thread(self) -> None:
        self.assertEqual(list(T3_TEAM_DIR.rglob("SKILL.md")), [])
        body = T3_TEAM_DIR / "TEAM.md"
        self.assertTrue(body.is_file())
        result = self.check({"thread": self.thread}, entrypoint=True)
        self.assertEqual(Path(result["entrypoint"]), body)
        for changes in (
            {"threadId": "different"},
            {"relationshipToParent": "subagent", "parentThreadId": "parent"},
            {"delegatedFrom": {"threadId": "external"}},
            {"workflowRun": {"id": "run"}},
        ):
            with self.subTest(changes=changes):
                denied = self.check({"thread": {**self.thread, **changes}}, success=False, entrypoint=True)
                self.assertNotIn("entrypoint", denied)
        del self.env["T3CODE_THREAD_ID"]
        self.assertNotIn("entrypoint", self.check(self.thread, success=False, entrypoint=True))

    def test_delegation_comes_from_thread_relationship(self) -> None:
        for relationship in (
            {"parentThreadId": "parent", "relationshipToParent": "subagent"},
            {"delegatedFrom": {"threadId": "remote-parent"}},
        ):
            child = {**self.thread, "createdBy": "agent", "creationSource": "mcp", **relationship}
            for text in (
                "Act as the review sub-agent for this task.\n\n[z-team:member role=reviewer] 检查候选",
                "继续上轮任务",
            ):
                result = self.check({"thread": child, "items": [{"text": text}]}, success=False)
                self.assertTrue(result["isDelegated"])
            other = self.check({**child, "threadId": "wrong-thread"}, success=False)
            self.assertFalse(other.get("isDelegated", False))

        fork = self.check({**self.thread, "parentThreadId": "parent", "relationshipToParent": "fork"}, success=False)
        self.assertFalse(fork.get("isDelegated", False))

    def test_reject_non_user_child_and_invalid_identity(self) -> None:
        for changes in (
            {"createdBy": "agent"},
            {"creationSource": "server"},
            {"creationSource": "mcp"},
            {"relationshipToParent": "subagent"},
            {"parentThreadId": "parent"},
            {"delegatedFrom": {"threadId": "remote"}},
            {"workflowRun": {"id": "workflow"}},
            {"threadId": "other"},
        ):
            with self.subTest(changes=changes):
                self.check({"thread": {**self.thread, **changes}}, success=False)

        for key in ("parentThreadId", "relationshipToParent"):
            with self.subTest(missing=key):
                self.check({k: v for k, v in self.thread.items() if k != key}, success=False)

        self.check("{not-json", success=False)
        self.check(["not-an-object"], success=False)

        del self.env["T3CODE_THREAD_ID"]
        self.check(self.thread, success=False)

    def test_repeated_checks_leave_project_temp_and_skill_dir_untouched(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.project)], env=self.env, check=True)
        exclude = self.project / ".git" / "info" / "exclude"
        exclude.write_text("# user-owned ignore rules\n", encoding="utf-8")
        for workspace in (
            {"projectId": "project", "worktreePath": str(self.project)},
            {"projectId": "project", "worktreePath": None},
            {"projectId": None, "worktreePath": None},
        ):
            payload = {"thread": {**self.thread, **workspace}}
            self.assertEqual(self.check(payload), self.check(payload))
        self.assertEqual(list(self.temp.iterdir()), [])
        self.assertEqual(list(self.project.iterdir()), [self.project / ".git"])
        self.assertEqual(exclude.read_text(encoding="utf-8"), "# user-owned ignore rules\n")
        self.assertFalse((SKILL_DIR / ".runtime").exists())
        self.assertEqual(list(SKILL_DIR.rglob("__pycache__")), [])
        self.assertEqual(list(SKILL_DIR.rglob("*.pyc")), [])


class ModelResolverTests(TeamTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.codex = _provider(
            "codex",
            ["gpt-6.2-astra", "gpt-6.2-sol"],
            "reasoningEffort",
            ["high", "xhigh", "max", "ultra"],
        )
        self.antigravity = _provider(
            "antigravity",
            ["claude-opus-5-5", "gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"],
            "thought_level",
            ["high", "xhigh"],
        )
        self.devin = _provider(
            "devin",
            ["claude-opus-5-5-medium"],
            "thought_level",
            ["high"],
        )
        self.catalog: dict[str, Any] = {
            "inheritedProviderInstanceId": "codex",
            "inheritedModel": "gpt-6.2-astra",
            "providers": [self.codex, self.antigravity],
        }

    def resolve(
        self,
        roles: str | None = None,
        *,
        success: bool = True,
        extras: list[tuple[str, dict[str, Any]]] | tuple[tuple[str, dict[str, Any]], ...] = (),
        flags: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        args = [sys.executable, "-B", str(SCRIPT), "models", *flags]
        if roles is not None:
            args.extend(["--roles", roles])
        for index, (query, catalog) in enumerate(extras):
            path = self.sandbox / f"extra-{index}.json"
            path.write_text(json.dumps(catalog), encoding="utf-8")
            args.extend(["--extra-capabilities", query, str(path)])
        proc = subprocess.run(
            args,
            input=json.dumps(self.catalog),
            text=True,
            capture_output=True,
            env=self.env,
        )
        self.assertEqual(proc.returncode, 0 if success else 1, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout or proc.stderr)
        self.assertEqual(report["ok"], success)
        self.assertNotIn("dispatchTool", report)
        return report

    def test_module_import_is_py39_safe_and_disables_bytecode(self) -> None:
        clean_env = {k: v for k, v in self.env.items() if k != "PYTHONDONTWRITEBYTECODE"}
        # Direct CLI execution without -B / PYTHONDONTWRITEBYTECODE must not create bytecode in the T3 package.
        cli_proc = subprocess.run(
            [sys.executable, str(SCRIPT), "models", "--roles", "dev_l2"],
            input=json.dumps(self.catalog),
            text=True,
            capture_output=True,
            env=clean_env,
        )
        self.assertEqual(cli_proc.returncode, 0, cli_proc.stdout + cli_proc.stderr)
        # Importing with -B verifies runtime type alias compatibility (Python 3.9/3.14) and top-level bytecode guard.
        probe = (
            "import ast, importlib.util, sys; "
            f"src = open({str(SCRIPT)!r}, encoding='utf-8').read(); "
            "tree = ast.parse(src); "
            "has_guard = any("
            "isinstance(s, ast.Assign) and isinstance(s.value, ast.Constant) and s.value.value is True "
            "and any(isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) "
            "and t.value.id == 'sys' and t.attr == 'dont_write_bytecode' for t in s.targets) "
            "for s in tree.body); "
            "assert has_guard; "
            f"spec = importlib.util.spec_from_file_location('z_team_probe', {str(SCRIPT)!r}); "
            "mod = importlib.util.module_from_spec(spec); "
            "spec.loader.exec_module(mod); "
            "assert mod.TargetConstraint is not None; "
            "print(str(mod.DEFAULT_CONFIG))"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            text=True,
            capture_output=True,
            env=clean_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(Path(proc.stdout.strip()), CONFIG)
        self.assertEqual(list(SKILL_DIR.rglob("__pycache__")), [])
        self.assertEqual(list(SKILL_DIR.rglob("*.pyc")), [])

    def test_default_roles_resolve_to_deployed_primary_targets_without_dispatch_tool(self) -> None:
        self.catalog.update(inheritedModel="gemini-4-neon", inheritedProviderInstanceId="antigravity")
        report = self.resolve()
        roles = report["roles"]
        self.assertEqual(len(roles), 6)
        self.assertTrue(all(result["status"] == "ok" for result in roles.values()))
        self.assertEqual(
            roles["ui_designer"]["target"],
            {
                "providerInstanceId": "antigravity",
                "model": "claude-opus-5-5",
                "options": {"thought_level": "high"},
            },
        )
        self.assertEqual(
            roles["plan_reviewer"]["target"],
            {
                "providerInstanceId": "codex",
                "model": "gpt-6.2-astra",
                "options": {"reasoningEffort": "ultra"},
            },
        )
        self.assertTrue(roles["plan_reviewer"]["crossFamily"])
        self.assertEqual(
            roles["dev_l1"]["target"],
            {
                "providerInstanceId": "antigravity",
                "model": "gemini-4-hydrogen",
                "options": {"thought_level": "high"},
            },
        )
        self.assertEqual(
            roles["dev_l1"]["escalate"]["target"],
            {
                "providerInstanceId": "antigravity",
                "model": "gemini-4-neon",
                "options": {"thought_level": "high"},
            },
        )
        self.assertEqual(
            roles["dev_l2"]["target"],
            {
                "providerInstanceId": "antigravity",
                "model": "gemini-4-neon",
                "options": {"thought_level": "high"},
            },
        )
        self.assertEqual(
            roles["dev_l2"]["escalate"]["target"],
            {
                "providerInstanceId": "antigravity",
                "model": "gemini-4-neon",
                "options": {"thought_level": "xhigh"},
            },
        )
        self.assertEqual(
            roles["dev_l3"]["target"],
            {
                "providerInstanceId": "antigravity",
                "model": "gemini-4-neon",
                "options": {"thought_level": "xhigh"},
            },
        )
        self.assertNotIn("escalate", roles["dev_l3"])
        self.assertEqual(
            roles["reviewer"]["target"],
            {
                "providerInstanceId": "codex",
                "model": "gpt-6.2-astra",
                "options": {"reasoningEffort": "ultra"},
            },
        )

    def test_configured_fallbacks_and_dev_l2_without_fallback(self) -> None:
        # When antigravity lacks thought_level or is absent, dev_l1/dev_l3 fall back to codex and dev_l2 is unavailable.
        broken_ag = {
            **self.antigravity,
            "models": [{"id": m["id"], "options": []} for m in self.antigravity["models"]],
        }
        for providers in ([self.codex], [self.codex, broken_ag]):
            with self.subTest(providers=[p["providerInstanceId"] for p in providers]):
                self.catalog["providers"] = providers
                report = self.resolve("dev_l1,dev_l2,dev_l3", success=False)
                self.assertEqual(report["unresolvedRoles"], ["dev_l2"])
                roles = report["roles"]
                self.assertEqual(roles["dev_l1"]["status"], "fallback")
                self.assertEqual(
                    roles["dev_l1"]["target"],
                    {
                        "providerInstanceId": "codex",
                        "model": "gpt-6.2-sol",
                        "options": {"reasoningEffort": "high"},
                    },
                )
                self.assertNotIn("target", roles["dev_l1"]["escalate"])
                self.assertNotIn("target", roles["dev_l2"])
                self.assertEqual(roles["dev_l3"]["status"], "fallback")
                self.assertEqual(
                    roles["dev_l3"]["target"],
                    {
                        "providerInstanceId": "codex",
                        "model": "gpt-6.2-astra",
                        "options": {"reasoningEffort": "high"},
                    },
                )

        # ui_designer falls back to devin first, then antigravity/gemini-4-neon xhigh.
        ag_no_claude = {
            **self.antigravity,
            "models": [m for m in self.antigravity["models"] if m["id"] != "claude-opus-5-5"],
        }
        self.catalog["providers"] = [ag_no_claude, self.devin]
        ui_devin = self.resolve("ui_designer")["roles"]["ui_designer"]
        self.assertEqual(ui_devin["status"], "fallback")
        self.assertEqual(ui_devin["target"]["providerInstanceId"], "devin")
        self.assertEqual(ui_devin["target"]["model"], "claude-opus-5-5-medium")

        self.catalog["providers"] = [ag_no_claude]
        ui_neon = self.resolve("ui_designer")["roles"]["ui_designer"]
        self.assertEqual(ui_neon["status"], "fallback")
        self.assertEqual(
            ui_neon["target"],
            {
                "providerInstanceId": "antigravity",
                "model": "gemini-4-neon",
                "options": {"thought_level": "xhigh"},
            },
        )

    def test_required_roles_fail_as_a_group_and_require_known_coordinator(self) -> None:
        self.catalog["providers"] = [self.codex]
        report = self.resolve("reviewer,plan_reviewer,misspelled", success=False)
        self.assertEqual(report["unresolvedRoles"], ["plan_reviewer", "misspelled"])
        self.assertIn("target", report["roles"]["reviewer"])
        self.assertNotIn("target", report["roles"]["plan_reviewer"])
        self.assertEqual(report["roles"]["misspelled"]["status"], "unconfigured")

        self.catalog["providers"] = [self.codex, self.antigravity]
        for selection in (None, "default", "auto"):
            with self.subTest(selection=selection):
                self.catalog["inheritedModel"] = selection
                report = self.resolve("plan_reviewer,reviewer", success=False)
                self.assertEqual(report["unresolvedRoles"], ["plan_reviewer"])
                result = report["roles"]["plan_reviewer"]
                self.assertNotIn("target", result)
                self.assertIn("coordinator model is unknown", result["errors"][0])

    def test_cross_family_precedes_same_family_and_excludes_same_model_variants(self) -> None:
        self.catalog["inheritedModel"] = "gpt-6.2-sol"
        result = self.resolve("plan_reviewer")["roles"]["plan_reviewer"]
        self.assertEqual(result["status"], "fallback")
        self.assertEqual(result["target"]["model"], "gemini-4-neon")
        self.assertTrue(result["crossFamily"])

        self.catalog["providers"] = [self.codex]
        result = self.resolve("plan_reviewer")["roles"]["plan_reviewer"]
        self.assertEqual(result["target"]["model"], "gpt-6.2-astra")
        self.assertFalse(result["crossFamily"])
        self.assertTrue(any("antigravity" in reason for reason in result["skippedReasons"]))

        for coordinator, catalog in (
            ("anthropic/claude-opus-5-5-high", self.devin),
            ("Claude Opus 5.5", self.devin),
            ("gpt-6-2-astra", self.codex),
        ):
            with self.subTest(coordinator=coordinator):
                self.catalog.update(
                    inheritedModel=coordinator,
                    inheritedProviderInstanceId="antigravity",
                    providers=[catalog],
                )
                result = self.resolve("plan_reviewer", success=False)["roles"]["plan_reviewer"]
                self.assertTrue(any("matches coordinator model" in reason for reason in result["errors"]))

    def test_incomplete_catalog_and_exact_model_supplement_searches(self) -> None:
        self.codex.update(models=[m for m in self.codex["models"] if m["id"] == "gpt-6.2-sol"], omittedModels=10)
        report = self.resolve("reviewer,dev_l2", success=False)
        self.assertEqual(report["requiredSearches"], ["gpt-6.2-astra"])
        self.assertNotIn("target", report["roles"]["reviewer"])
        self.assertEqual(report["roles"]["dev_l2"]["target"]["model"], "gemini-4-neon")

        found = _provider("codex", ["gpt-6.2-astra"], "reasoningEffort", ["ultra"])
        search = {**self.catalog, "providers": [found]}
        report = self.resolve("reviewer,dev_l2", extras=[("gpt-6.2-astra", search)])
        self.assertEqual(report["roles"]["reviewer"]["target"]["model"], "gpt-6.2-astra")
        self.assertEqual(report["roles"]["dev_l2"]["target"]["model"], "gemini-4-neon")

        # Only a complete exact-model search allows fallback; truncated search blocks without re-requesting.
        self.codex.update(models=[], omittedModels=10)
        searched = {**self.codex, "models": [], "omittedModels": 0}
        empty_search = {**self.catalog, "providers": [searched]}
        for query in ("gpt-6.2-sol", "claude-opus-5-5"):
            report = self.resolve("reviewer", extras=[(query, empty_search)], success=False)
            self.assertEqual(report["requiredSearches"], ["gpt-6.2-astra"])

        extras = [("gpt-6.2-astra", empty_search)]
        result = self.resolve("reviewer", extras=extras)["roles"]["reviewer"]
        self.assertEqual(result["target"]["model"], "gemini-4-carbon")
        self.assertEqual(result["target"]["options"], {"thought_level": "high"})

        searched["omittedModels"] = 1
        report = self.resolve("reviewer", extras=extras, success=False)
        self.assertEqual(report["requiredSearches"], [])
        self.assertIn("still truncated", report["roles"]["reviewer"]["errors"][0])

        other = {**self.catalog, "parentThreadId": "other"}
        report = self.resolve("reviewer", extras=[("gpt-6.2-astra", other)], success=False)
        self.assertIn("another coordinator", report["error"])

    def test_role_validation_and_per_task_approval(self) -> None:
        self.resolve(" , ", success=False)
        role = "dev_l1"
        ag_flag = ["--approved-target", role, "antigravity", "gemini-4-hydrogen"]
        codex_flag = ["--approved-target", role, "codex", "gpt-6.2-sol"]
        result = self.resolve("dev_l1,dev_l1", flags=ag_flag + codex_flag, success=False)
        self.assertIn("separate", result["error"])
        for flags in (ag_flag, codex_flag):
            target = self.resolve(role, flags=flags)["roles"][role]["target"]
            self.assertEqual((target["providerInstanceId"], target["model"]), tuple(flags[2:]))

    def test_dispatch_retry_requires_approved_remaining_target_and_respects_pinning(self) -> None:
        retry = ["--failed-target", "reviewer", "codex", "gpt-6.2-astra"]
        report = self.resolve("reviewer", flags=retry, success=False)
        self.assertNotIn("target", report["roles"]["reviewer"])

        # Neon alone was approved: earlier visible Carbon cannot win.
        allow_neon = ["--approved-target", "reviewer", "antigravity", "gemini-4-neon"]
        role = self.resolve("reviewer", flags=retry + allow_neon)["roles"]["reviewer"]
        self.assertEqual(role["target"]["model"], "gemini-4-neon")
        self.assertEqual(role["target"]["options"], {"thought_level": "xhigh"})

        # When both Carbon and Neon are approved, higher-priority Carbon wins until it fails too.
        allow_carbon = ["--approved-target", "reviewer", "antigravity", "gemini-4-carbon"]
        role = self.resolve("reviewer", flags=retry + allow_neon + allow_carbon)["roles"]["reviewer"]
        self.assertEqual(role["target"]["model"], "gemini-4-carbon")
        retry.extend(["--failed-target", "reviewer", "antigravity", "gemini-4-carbon"])
        role = self.resolve("reviewer", flags=retry + allow_neon + allow_carbon)["roles"]["reviewer"]
        self.assertEqual(role["target"]["model"], "gemini-4-neon")

        # Pinned target never switches even after failure or provider absence.
        pin = ["--approved-target", "reviewer", "codex", "gpt-6.2-astra"]
        failed = ["--failed-target", *pin[1:]]
        result = self.resolve("reviewer", flags=pin + failed, success=False)
        self.assertNotIn("target", result["roles"]["reviewer"])
        self.catalog["providers"] = [self.antigravity]
        result = self.resolve("reviewer", flags=pin, success=False)
        self.assertNotIn("target", result["roles"]["reviewer"])
        result = self.resolve("reviewer", flags=["--approved-target", "reviever", *pin[2:]], success=False)
        self.assertIn("unrequested role", result["error"])

    def test_dispatch_retry_distinguishes_dev_l2_reasoning_levels_and_rejects_bad_options(self) -> None:
        model = ["dev_l2", "antigravity", "gemini-4-neon"]
        broad_approval = ["--approved-target", *model]
        primary = {"thought_level": "high"}
        escalation = {"thought_level": "xhigh"}
        allow_primary = [*broad_approval, json.dumps(primary)]
        fail_escalation = ["--failed-target", *model, json.dumps(escalation)]
        escalate = ["--escalate-role", "dev_l2"]

        for approval in (allow_primary, broad_approval):
            role = self.resolve("dev_l2", flags=approval + fail_escalation)["roles"]["dev_l2"]
            self.assertEqual(role["target"]["options"], primary)
            self.assertNotIn("target", role["escalate"])
            self.resolve(flags=escalate + approval + fail_escalation, success=False)

        role = self.resolve("dev_l2", flags=allow_primary)["roles"]["dev_l2"]
        self.assertNotIn("target", role["escalate"])
        self.resolve(flags=escalate + allow_primary, success=False)

        allow_escalation = [*broad_approval, json.dumps(escalation)]
        self.resolve("dev_l2", flags=allow_escalation, success=False)
        fail_primary = ["--failed-target", *model, json.dumps(primary)]
        result = self.resolve(flags=escalate + allow_escalation + fail_primary)
        self.assertEqual(result["roles"]["dev_l2"]["target"]["options"], escalation)
        self.resolve("dev_l2", flags=[*allow_primary, "--failed-target", *model], success=False)

        for bad_options in (
            "{}",
            "null",
            "[]",
            "high",
            '{"thought_level":1}',
            '{"thought_level":"low"}',
            '{"thought_level":"high","extra":"x"}',
        ):
            with self.subTest(options=bad_options):
                self.resolve("dev_l2", flags=[*broad_approval, bad_options], success=False)

    def test_instance_scoping_driver_fallback_and_truncation(self) -> None:
        self.catalog.update(inheritedModel="gemini-4-neon", inheritedProviderInstanceId="antigravity")
        retry = [
            "--failed-target",
            "reviewer",
            "codex",
            "gpt-6.2-astra",
            "--approved-target",
            "reviewer",
            "antigravity",
            "gemini-4-carbon",
        ]
        roles = self.resolve("plan_reviewer,reviewer", flags=retry)["roles"]
        self.assertEqual(roles["plan_reviewer"]["target"]["model"], "gpt-6.2-astra")
        self.assertEqual(roles["reviewer"]["target"]["model"], "gemini-4-carbon")

        self.catalog["providers"] = [{**self.codex, "displayName": "Codex", "providerInstanceId": "second-codex"}]
        retry.extend(["--approved-target", "reviewer", "second-codex", "gpt-6.2-astra"])
        target = self.resolve("reviewer", flags=retry)["roles"]["reviewer"]["target"]
        self.assertEqual(target["providerInstanceId"], "second-codex")

        # All matching driver instances are checked before falling back to another model.
        second = {**self.codex, "providerInstanceId": "codex-b", "driverKind": "codex"}
        for first_id in ("codex-a", "codex"):
            for constraint in (
                {"canRunChildTask": False},
                {"canRunCrossProviderChildTask": False},
                {"models": []},
                {"models": [], "omittedModels": 1},
            ):
                first = {**self.codex, "providerInstanceId": first_id, "driverKind": "codex", **constraint}
                for pair in ([first, second], [second, first]):
                    with self.subTest(first_id=first_id, constraint=constraint, order=pair[0]["providerInstanceId"]):
                        self.catalog["providers"] = [*pair, self.antigravity]
                        result = self.resolve("reviewer")
                        self.assertEqual(result["requiredSearches"], [])
                        self.assertEqual(
                            result["roles"]["reviewer"]["target"],
                            {
                                "providerInstanceId": "codex-b",
                                "model": "gpt-6.2-astra",
                                "options": {"reasoningEffort": "ultra"},
                            },
                        )

        # Approval and dispatch failure apply to exact instances; custom instance ID overrides displayName.
        model = "gpt-6.2-astra"
        first = {**self.codex, "driverKind": "codex"}
        second = {**first, "providerInstanceId": "codex-b"}
        self.catalog["providers"] = [first, second, self.antigravity]
        allow_first = ["--approved-target", "reviewer", "codex", model]
        allow_second = ["--approved-target", "reviewer", "codex-b", model]
        failed_first = ["--failed-target", "reviewer", "codex", model]
        for flags in (allow_second, failed_first + allow_first + allow_second):
            result = self.resolve("reviewer", flags=flags)
            self.assertEqual(result["roles"]["reviewer"]["target"]["providerInstanceId"], "codex-b")
        self.resolve("reviewer", flags=failed_first + allow_first, success=False)

        config = self.sandbox / "models-instance.json"
        config.write_text(
            json.dumps({"profiles": {"default": {"reviewer": {"primary": {"provider": "codex-b", "model": model}}}}}),
            encoding="utf-8",
        )
        first["displayName"] = "codex-b"
        second["canRunChildTask"] = False
        self.resolve("reviewer", flags=["--config", str(config)], success=False)

        # Truncation on one instance blocks fallback until exact-model search completes.
        first_empty = {**self.codex, "providerInstanceId": "codex-a", "driverKind": "codex", "models": []}
        second_trunc = {**first_empty, "providerInstanceId": "codex-b", "omittedModels": 2}
        self.catalog["providers"] = [first_empty, second_trunc, self.antigravity]
        result = self.resolve("reviewer", success=False)
        self.assertEqual(result["requiredSearches"], ["gpt-6.2-astra"])
        search = {**self.catalog, "providers": [{**second_trunc, "omittedModels": 0}]}
        result = self.resolve("reviewer", extras=[("gpt-6.2-astra", search)])
        self.assertEqual(result["roles"]["reviewer"]["target"]["model"], "gemini-4-carbon")

    def test_cross_family_priority_and_hidden_approved_label_search(self) -> None:
        model = {"id": "gpt-6.2-sol", "label": "Review model"}
        first = {**self.antigravity, "driverKind": "antigravity", "models": [model, {"id": "gemini-4-neon"}]}
        second = {**first, "providerInstanceId": "second", "models": [{**model, "id": "claude-opus-5-5"}]}
        self.catalog["providers"] = [first, second]
        config = self.sandbox / "models-label.json"
        config.write_text(
            json.dumps(
                {
                    "profiles": {
                        "default": {
                            "plan_reviewer": {
                                "primary": {"provider": "antigravity", "model": "Review model"},
                                "fallbacks": [{"provider": "antigravity", "model": "gemini-4-neon"}],
                            }
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        for available, expected in ((True, "claude-opus-5-5"), (False, "gemini-4-neon")):
            with self.subTest(available=available):
                second["canRunChildTask"] = available
                result = self.resolve("plan_reviewer", flags=["--config", str(config)])
                self.assertEqual(result["roles"]["plan_reviewer"]["target"]["model"], expected)

        # Hidden approved model ID referenced by display label triggers exact-model search before skipping.
        hidden = {**self.antigravity, "models": [], "omittedModels": 3}
        self.catalog["providers"] = [hidden]
        allow_id = ["--approved-target", "plan_reviewer", "antigravity", "claude-opus-5-5"]
        report = self.resolve("plan_reviewer", flags=["--config", str(config), *allow_id], success=False)
        self.assertEqual(report["requiredSearches"], ["claude-opus-5-5"])

    def test_escalation_search_on_demand_and_new_grade(self) -> None:
        all_models = self.antigravity["models"]
        self.antigravity.update(models=[m for m in all_models if m["id"] != "gemini-4-neon"], omittedModels=1)

        initial = self.resolve("dev_l1")
        self.assertEqual(initial["requiredSearches"], [])
        self.assertEqual(initial["roles"]["dev_l1"]["target"]["model"], "gemini-4-hydrogen")
        self.assertNotIn("target", initial["roles"]["dev_l1"]["escalate"])

        escalate = ["--escalate-role", "dev_l1"]
        report = self.resolve(flags=escalate, success=False)
        self.assertEqual(report["requiredSearches"], ["gemini-4-neon"])

        exact = {
            **self.antigravity,
            "models": [m for m in all_models if m["id"] == "gemini-4-neon"],
            "omittedModels": 0,
        }
        extras = [("gemini-4-neon", {**self.catalog, "providers": [exact]})]
        target = self.resolve(flags=escalate, extras=extras)["roles"]["dev_l1"]["target"]
        self.assertEqual(target, {"providerInstanceId": "antigravity", "model": "gemini-4-neon", "options": {"thought_level": "high"}})

        regraded = self.resolve("dev_l3", extras=extras)["roles"]["dev_l3"]["target"]
        self.assertEqual(
            regraded,
            {
                "providerInstanceId": "antigravity",
                "model": "gemini-4-neon",
                "options": {"thought_level": "xhigh"},
            },
        )

        missing = self.resolve(flags=["--escalate-role", "dev_l3"], success=False)
        self.assertIn("no escalation", missing["roles"]["dev_l3"]["errors"][0])
        self.assertNotIn("target", missing["roles"]["dev_l3"])


if __name__ == "__main__":
    unittest.main()
