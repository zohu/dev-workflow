"""Unit and state-machine invariant tests for z-task CLI (taskctl.py)."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any

from helpers import REPO_ROOT, cleanup_sandbox, make_sandbox, run_git

TASKCTL_SCRIPT = REPO_ROOT / "skills" / "z-task" / "scripts" / "taskctl.py"


def run_taskctl(
    repo: Path,
    *args: str,
    check: bool = True,
    as_json: bool = True,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None]:
    cmd = [sys.executable, "-B", str(TASKCTL_SCRIPT), "--repo", str(repo)]
    if as_json:
        cmd.append("--json")
    cmd.extend(args)
    proc = subprocess.run(cmd, cwd=str(repo), text=True, capture_output=True)
    if check and proc.returncode != 0:
        raise AssertionError(
            f"taskctl.py {' '.join(args)} failed ({proc.returncode}): {proc.stderr or proc.stdout}"
        )
    parsed = None
    if as_json and proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = None
    return proc, parsed


def fill_valid_spec(spec_file: Path, slug: str) -> None:
    spec_file.write_text(
        f"# Spec: {slug}\n\n"
        f"- **Slug:** {slug}\n"
        "- **Status:** draft\n\n"
        "## Problem Statement\n\n"
        "Users need deterministic task tracking without leaving the repo.\n\n"
        "## Solution\n\n"
        "Store specs and sliced task cards under .workflow/tasks/<slug>/ with a CLI state machine.\n\n"
        "## Implementation Decisions\n\n"
        "- One markdown file per task card with explicit Blocked by edges.\n\n"
        "## Invariants & Test Seams\n\n"
        "- **Invariants:** Task DAG is acyclic; prerequisites must be done before claim/done.\n"
        "- **Test Seams:** CLI subprocess boundary on isolated git sandboxes.\n\n"
        "## Acceptance Criteria\n\n"
        "- [ ] `python3 -B -m unittest discover -s tests -p test_taskctl.py -v` passes.\n\n"
        "## Out of Scope\n\n"
        "- External GitHub/Linear sync.\n",
        encoding="utf-8",
    )


class TaskCtlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = make_sandbox("taskctl")
        self.repo = self.sandbox / "proj"
        self.repo.mkdir()
        run_git(self.repo, "init", "-b", "main")
        run_git(self.repo, "config", "user.name", "Test")
        run_git(self.repo, "config", "user.email", "test@example.com")

    def tearDown(self) -> None:
        cleanup_sandbox(self.sandbox)

    def test_full_spec_and_dag_lifecycle_with_parallel_frontier(self) -> None:
        # 1. init creates draft spec + tasks/
        _, init_res = run_taskctl(self.repo, "init", "user-auth", "--title", "User Auth")
        assert init_res is not None
        spec_file = self.repo / init_res["spec_file"]
        self.assertTrue(spec_file.is_file())
        self.assertTrue((self.repo / init_res["tasks_dir"]).is_dir())

        # Duplicate init is rejected
        proc_dup, _ = run_taskctl(self.repo, "init", "user-auth", check=False)
        self.assertNotEqual(proc_dup.returncode, 0)

        # Draft validates non-strict (warnings on placeholders), fails --strict
        _, val_draft = run_taskctl(self.repo, "validate", "user-auth")
        assert val_draft is not None
        self.assertTrue(val_draft["ok"])
        self.assertGreater(len(val_draft["warnings"]), 0)

        proc_strict_draft, val_strict_draft = run_taskctl(
            self.repo, "validate", "user-auth", "--strict", check=False
        )
        self.assertNotEqual(proc_strict_draft.returncode, 0)
        assert val_strict_draft is not None
        self.assertFalse(val_strict_draft["ok"])

        # 2. Fill spec and promote to ready
        fill_valid_spec(spec_file, "user-auth")
        _, ready_res = run_taskctl(self.repo, "ready-spec", "user-auth")
        assert ready_res is not None
        self.assertEqual(ready_res["spec_status"], "ready")

        # 3. Build DAG: 01 & 02 independent; 03 blocked by 01,02; 04 blocked by 03
        run_taskctl(
            self.repo,
            "add-task",
            "user-auth",
            "schema-login",
            "--title",
            "Login schema and API",
            "--slice-type",
            "vertical",
            "--accept",
            "POST /login returns token",
        )
        run_taskctl(
            self.repo,
            "add-task",
            "user-auth",
            "session-store",
            "--title",
            "Session store",
            "--slice-type",
            "vertical",
            "--accept",
            "Sessions persist cleanly",
        )
        run_taskctl(
            self.repo,
            "add-task",
            "user-auth",
            "protected-routes",
            "--title",
            "Protect API routes",
            "--blocked-by",
            "01,02",
            "--accept",
            "Unauthenticated requests return 401",
        )
        run_taskctl(
            self.repo,
            "add-task",
            "user-auth",
            "cleanup-legacy",
            "--title",
            "Remove legacy auth",
            "--blocked-by",
            "03",
            "--slice-type",
            "contract",
            "--accept",
            "Legacy module removed and tests pass",
        )

        # 4. Initial frontier has [01, 02] in parallel; 03 cannot be claimed yet
        _, fr0 = run_taskctl(self.repo, "frontier", "user-auth")
        assert fr0 is not None
        self.assertEqual([t["id"] for t in fr0["ready_frontier"]], ["01", "02"])
        self.assertEqual([t["id"] for t in fr0["waiting_on_deps"]], ["03", "04"])

        proc_early, _ = run_taskctl(self.repo, "claim", "user-auth", "03", check=False)
        self.assertNotEqual(proc_early.returncode, 0)
        self.assertIn("not 'done'", proc_early.stderr)

        # 5. Claim 01 -> auto-promotes spec ready -> in-progress
        _, cl1 = run_taskctl(self.repo, "claim", "user-auth", "1")
        assert cl1 is not None
        self.assertEqual(cl1["id"], "01")
        self.assertTrue(cl1["spec_promoted_to_in_progress"])

        # done without --check-all fails while checkbox unchecked
        proc_unchk, _ = run_taskctl(self.repo, "done", "user-auth", "01", check=False)
        self.assertNotEqual(proc_unchk.returncode, 0)
        self.assertIn("unchecked", proc_unchk.stderr)

        _, dn1 = run_taskctl(self.repo, "done", "user-auth", "01", "--check-all")
        assert dn1 is not None
        self.assertEqual([t["id"] for t in dn1["next_frontier"]], ["02"])
        self.assertFalse(dn1["all_tasks_done"])

        # Complete 02 -> unlocks 03
        run_taskctl(self.repo, "claim", "user-auth", "02")
        _, dn2 = run_taskctl(self.repo, "done", "user-auth", "02", "--check-all")
        assert dn2 is not None
        self.assertEqual([t["id"] for t in dn2["next_frontier"]], ["03"])

        # Complete 03 -> unlocks 04 -> complete 04
        run_taskctl(self.repo, "claim", "user-auth", "03")
        run_taskctl(self.repo, "done", "user-auth", "03", "--check-all")
        run_taskctl(self.repo, "claim", "user-auth", "04")
        _, dn4 = run_taskctl(self.repo, "done", "user-auth", "04", "--check-all")
        assert dn4 is not None
        self.assertTrue(dn4["all_tasks_done"])

        # Cannot complete spec while spec acceptance box unchecked
        proc_cs_fail, _ = run_taskctl(self.repo, "complete-spec", "user-auth", check=False)
        self.assertNotEqual(proc_cs_fail.returncode, 0)

        _, cs_ok = run_taskctl(self.repo, "complete-spec", "user-auth", "--check-all")
        assert cs_ok is not None
        self.assertEqual(cs_ok["spec_status"], "completed")

        _, st = run_taskctl(self.repo, "status", "user-auth")
        assert st is not None
        self.assertEqual(st["progress_percent"], 100.0)
        self.assertEqual(st["spec_status"], "completed")

    def test_dag_cycles_dangling_refs_duplicate_ids_and_downstream_guards(self) -> None:
        run_taskctl(self.repo, "init", "dag-guard")
        spec_file = self.repo / ".workflow" / "tasks" / "dag-guard" / "spec.md"
        fill_valid_spec(spec_file, "dag-guard")
        run_taskctl(self.repo, "ready-spec", "dag-guard")
        run_taskctl(self.repo, "add-task", "dag-guard", "a", "--title", "Task A")
        run_taskctl(self.repo, "add-task", "dag-guard", "b", "--title", "Task B", "--blocked-by", "01")
        run_taskctl(self.repo, "add-task", "dag-guard", "c", "--title", "Task C", "--blocked-by", "02")

        # Complete 01 and claim 02 -> cannot reopen or block 01 while downstream 02 is active
        run_taskctl(self.repo, "claim", "dag-guard", "01")
        run_taskctl(self.repo, "done", "dag-guard", "01", "--check-all")
        run_taskctl(self.repo, "claim", "dag-guard", "02")

        proc_reopen_01, _ = run_taskctl(self.repo, "reopen", "dag-guard", "01", check=False)
        self.assertNotEqual(proc_reopen_01.returncode, 0)
        self.assertIn("downstream", proc_reopen_01.stderr)

        proc_block_01, _ = run_taskctl(self.repo, "block", "dag-guard", "01", "--reason", "nope", check=False)
        self.assertNotEqual(proc_block_01.returncode, 0)

        # Leaf task 02 can be blocked and reopened cleanly
        run_taskctl(self.repo, "block", "dag-guard", "02", "--reason", "waiting on fixture")
        run_taskctl(self.repo, "reopen", "dag-guard", "02")

        # Reopen leaf after completed spec demotes spec back to in-progress (invariant preserved)
        run_taskctl(self.repo, "done", "dag-guard", "02", "--check-all")
        run_taskctl(self.repo, "done", "dag-guard", "03", "--check-all")
        run_taskctl(self.repo, "complete-spec", "dag-guard", "--check-all")
        run_taskctl(self.repo, "reopen", "dag-guard", "03")
        _, st_demoted = run_taskctl(self.repo, "status", "dag-guard")
        assert st_demoted is not None
        self.assertEqual(st_demoted["spec_status"], "in-progress")

        # Inject a 3-node cycle (01 blocked by 03 -> 01 -> 03 -> 02 -> 01)
        t1 = self.repo / ".workflow" / "tasks" / "dag-guard" / "tasks" / "01-a.md"
        t1_orig = t1.read_text(encoding="utf-8")
        t1.write_text(t1_orig.replace("**Blocked by:** none", "**Blocked by:** 03"), encoding="utf-8")
        proc_cyc, val_cyc = run_taskctl(self.repo, "validate", "dag-guard", check=False)
        self.assertNotEqual(proc_cyc.returncode, 0)
        assert val_cyc is not None
        self.assertTrue(any("cycle" in e.lower() for e in val_cyc["errors"]))

        # Inject dangling reference 99
        t1.write_text(t1_orig.replace("**Blocked by:** none", "**Blocked by:** 99"), encoding="utf-8")
        proc_dang, val_dang = run_taskctl(self.repo, "validate", "dag-guard", check=False)
        self.assertNotEqual(proc_dang.returncode, 0)
        assert val_dang is not None
        self.assertTrue(any("dangling" in e.lower() for e in val_dang["errors"]))
        t1.write_text(t1_orig, encoding="utf-8")

        # Inject duplicate task ID file 01-dup.md
        dup_file = self.repo / ".workflow" / "tasks" / "dag-guard" / "tasks" / "01-dup.md"
        dup_file.write_text(t1_orig, encoding="utf-8")
        proc_dup, val_dup = run_taskctl(self.repo, "validate", "dag-guard", check=False)
        self.assertNotEqual(proc_dup.returncode, 0)
        assert val_dup is not None
        self.assertTrue(any("duplicate task id" in e.lower() for e in val_dup["errors"]))

    def test_slug_validation_symlink_escape_crlf_fences_and_zero_bytecode(self) -> None:
        # Invalid slugs rejected
        for bad_slug in ("../escape", "BadCase", "has space", "-leading", "a/b"):
            proc, _ = run_taskctl(self.repo, "init", bad_slug, check=False)
            self.assertNotEqual(proc.returncode, 0, f"slug {bad_slug!r} should be rejected")

        # Symlinked .workflow/tasks escaping repository is rejected
        outside = self.sandbox / "outside-specs"
        outside.mkdir()
        (self.repo / ".workflow").mkdir()
        (self.repo / ".workflow" / "tasks").symlink_to(outside)
        proc_sym, _ = run_taskctl(self.repo, "init", "sym-escape", check=False)
        self.assertNotEqual(proc_sym.returncode, 0)
        self.assertIn("symlink", proc_sym.stderr.lower())
        (self.repo / ".workflow" / "tasks").unlink()

        # CRLF preservation & fenced code block immunity
        run_taskctl(self.repo, "init", "crlf-fence")
        spec_file = self.repo / ".workflow" / "tasks" / "crlf-fence" / "spec.md"
        fill_valid_spec(spec_file, "crlf-fence")
        run_taskctl(self.repo, "ready-spec", "crlf-fence")
        run_taskctl(self.repo, "add-task", "crlf-fence", "t1", "--title", "CRLF Task")
        t1 = self.repo / ".workflow" / "tasks" / "crlf-fence" / "tasks" / "01-t1.md"
        crlf_body = (
            "# 01: CRLF Task\r\n\r\n"
            "- **ID:** 01\r\n"
            "- **Status:** ready\r\n"
            "- **Slice Type:** vertical\r\n"
            "- **Blocked by:** none\r\n\r\n"
            "## What to Build\r\n\r\n"
            "```markdown\r\n"
            "- **Status:** done\r\n"
            "## Acceptance Criteria\r\n"
            "- [ ] fake fenced box\r\n"
            "```\r\n\r\n"
            "Real behavior.\r\n\r\n"
            "## Acceptance Criteria\r\n\r\n"
            "- [ ] Real check\r\n"
        )
        t1.write_bytes(crlf_body.encode("utf-8"))
        run_taskctl(self.repo, "done", "crlf-fence", "01", "--check-all")
        raw_after = t1.read_bytes()
        self.assertIn(b"\r\n", raw_after)
        self.assertNotIn(b"\n", raw_after.replace(b"\r\n", b""))
        decoded = raw_after.decode("utf-8")
        # Fenced fake checkbox must remain untouched while real box is checked
        self.assertIn("- [ ] fake fenced box", decoded)
        self.assertIn("- [x] Real check", decoded)

        # Running taskctl.py even WITHOUT -B must leave zero bytecode in skills/
        proc_no_b = subprocess.run(
            [sys.executable, str(TASKCTL_SCRIPT), "--repo", str(self.repo), "validate", "crlf-fence", "--json"],
            text=True,
            capture_output=True,
        )
        self.assertEqual(proc_no_b.returncode, 0, proc_no_b.stderr)
        self.assertEqual(list((REPO_ROOT / "skills").rglob("__pycache__")), [])
        self.assertEqual(list((REPO_ROOT / "skills").rglob("*.pyc")), [])

    def test_cross_file_atomicity_inline_comment_checkbox_state_guards_and_id_cap(self) -> None:
        # P2-2: Bold-label template placeholders rejected by ready-spec; draft blocks claim/done
        run_taskctl(self.repo, "init", "guards")
        spec_file = self.repo / ".workflow" / "tasks" / "guards" / "spec.md"
        spec_with_bold_placeholders = (
            "# Spec: Guards\n\n"
            "- **Slug:** guards\n"
            "- **Status:** draft\n\n"
            "## Problem Statement\n\nReal problem.\n\n"
            "## Solution\n\nReal solution.\n\n"
            "## Implementation Decisions\n\n- Real decision.\n\n"
            "## Invariants & Test Seams\n\n"
            "- **Invariants:** <Core business/data invariants>\n"
            "- **Test Seams:** <Highest behavior-level seam>\n\n"
            "## Acceptance Criteria\n\n- [ ] Real check.\n\n"
            "## Out of Scope\n\n- Nothing else.\n"
        )
        spec_file.write_text(spec_with_bold_placeholders, encoding="utf-8")
        proc_ph, _ = run_taskctl(self.repo, "ready-spec", "guards", check=False)
        self.assertNotEqual(proc_ph.returncode, 0)
        self.assertIn("Invariants & Test Seams", proc_ph.stderr)

        # Partial placeholder filling (either Invariants or Test Seams left as <...>) must still be rejected
        for inv_val, seam_val in (
            ("Task DAG is acyclic.", "<fill me>"),
            ("<fill me>", "CLI subprocess tests."),
        ):
            spec_partial = spec_with_bold_placeholders.replace(
                "<Core business/data invariants>", inv_val
            ).replace("<Highest behavior-level seam>", seam_val)
            spec_file.write_text(spec_partial, encoding="utf-8")
            proc_p_val, _ = run_taskctl(self.repo, "validate", "guards", "--strict", check=False)
            self.assertNotEqual(proc_p_val.returncode, 0)
            proc_p_rdy, _ = run_taskctl(self.repo, "ready-spec", "guards", check=False)
            self.assertNotEqual(proc_p_rdy.returncode, 0)
            self.assertIn("placeholder", proc_p_rdy.stderr.lower())

        fill_valid_spec(spec_file, "guards")
        run_taskctl(self.repo, "add-task", "guards", "first", "--title", "First Slice")
        # Claim & done refused while spec is still draft
        proc_draft_cl, _ = run_taskctl(self.repo, "claim", "guards", "01", check=False)
        self.assertNotEqual(proc_draft_cl.returncode, 0)
        self.assertIn("ready-spec", proc_draft_cl.stderr)
        proc_draft_dn, _ = run_taskctl(self.repo, "done", "guards", "01", "--check-all", check=False)
        self.assertNotEqual(proc_draft_dn.returncode, 0)
        self.assertIn("ready-spec", proc_draft_dn.stderr)

        # Promote spec to ready, then verify Status-line HTML comments (trailing & preceding multi-line -->) survive claim
        run_taskctl(self.repo, "ready-spec", "guards")
        t1 = self.repo / ".workflow" / "tasks" / "guards" / "tasks" / "01-first.md"
        t1_trailing = (
            "# 01: First Slice\n\n"
            "- **ID:** 01\n"
            "- **Status:** ready <!-- verified by release owner -->\n"
            "- **Slice Type:** vertical\n"
            "- **Blocked by:** none\n\n"
            "## What to Build\n\nDeliver slice.\n\n"
            "## Acceptance Criteria\n\n- [ ] Ok.\n"
        )
        t1.write_text(t1_trailing, encoding="utf-8")
        run_taskctl(self.repo, "claim", "guards", "01")
        self.assertIn("- **Status:** in-progress <!-- verified by release owner -->", t1.read_text(encoding="utf-8"))
        run_taskctl(self.repo, "validate", "guards", "--strict")

        # Preceding multi-line HTML comment closing on the Status line must keep '-->' intact
        run_taskctl(self.repo, "reopen", "guards", "01")
        t1_leading = (
            "# 01: First Slice\n\n"
            "- **ID:** 01\n"
            "<!-- multi-line review note\n"
            "--> - **Status:** ready <!-- keep trailing too -->\n"
            "- **Slice Type:** vertical\n"
            "- **Blocked by:** none\n\n"
            "## What to Build\n\nDeliver slice.\n\n"
            "## Acceptance Criteria\n\n- [ ] Ok.\n"
        )
        t1.write_text(t1_leading, encoding="utf-8")
        run_taskctl(self.repo, "claim", "guards", "01")
        self.assertIn("--> - **Status:** in-progress <!-- keep trailing too -->", t1.read_text(encoding="utf-8"))
        run_taskctl(self.repo, "validate", "guards", "--strict")

        proc_downgrade, _ = run_taskctl(self.repo, "ready-spec", "guards", check=False)
        self.assertNotEqual(proc_downgrade.returncode, 0)
        self.assertIn("in-progress", proc_downgrade.stderr)

        # P1-4: Inline HTML comment before checkbox & 4-space indented code block
        t1.write_text(
            "# 01: First Slice\n\n"
            "- **ID:** 01\n"
            "- **Status:** in-progress\n"
            "- **Slice Type:** vertical\n"
            "- **Blocked by:** none\n\n"
            "## What to Build\n\nDeliver slice.\n\n"
            "## Acceptance Criteria\n\n"
            "<!-- note --> - [ ] Inline commented item\n\n"
            "    - [ ] Indented code block example checkbox\n",
            encoding="utf-8",
        )
        run_taskctl(self.repo, "done", "guards", "01", "--check-all")
        t1_after = t1.read_text(encoding="utf-8")
        self.assertIn("<!-- note --> - [x] Inline commented item", t1_after)
        self.assertIn("    - [ ] Indented code block example checkbox", t1_after)
        run_taskctl(self.repo, "validate", "guards", "--strict")

        # Complete spec, then P1-3: read-only spec.md blocks reopen/block/add-task atomically with zero partial write
        run_taskctl(self.repo, "complete-spec", "guards", "--check-all")
        tasks_dir = self.repo / ".workflow" / "tasks" / "guards" / "tasks"
        t1_bytes_before = t1.read_bytes()
        files_before = sorted(p.name for p in tasks_dir.iterdir())
        spec_file.chmod(0o444)
        try:
            proc_ro, _ = run_taskctl(self.repo, "reopen", "guards", "01", check=False)
            self.assertNotEqual(proc_ro.returncode, 0)
            self.assertEqual(t1.read_bytes(), t1_bytes_before)

            proc_bl, _ = run_taskctl(self.repo, "block", "guards", "01", "--reason", "test", check=False)
            self.assertNotEqual(proc_bl.returncode, 0)
            self.assertEqual(t1.read_bytes(), t1_bytes_before)

            proc_add, _ = run_taskctl(self.repo, "add-task", "guards", "extra", "--title", "Extra", check=False)
            self.assertNotEqual(proc_add.returncode, 0)
            self.assertEqual(sorted(p.name for p in tasks_dir.iterdir()), files_before)
        finally:
            spec_file.chmod(0o644)

        # After restoring permissions, reopen succeeds cleanly and strict validation passes
        run_taskctl(self.repo, "reopen", "guards", "01")
        _, st_ro = run_taskctl(self.repo, "status", "guards")
        assert st_ro is not None
        self.assertEqual(st_ro["spec_status"], "in-progress")
        run_taskctl(self.repo, "validate", "guards", "--strict")

        # P2-3: Duplicate metadata field rejected by validate and claim
        t1_orig = t1.read_text(encoding="utf-8")
        t1.write_text(
            t1_orig.replace("- **Status:** ready", "- **Status:** ready\n- **Status:** ready"),
            encoding="utf-8",
        )
        proc_dup_val, dup_val = run_taskctl(self.repo, "validate", "guards", check=False)
        self.assertNotEqual(proc_dup_val.returncode, 0)
        assert dup_val is not None
        self.assertTrue(any("duplicate metadata" in e.lower() for e in dup_val["errors"]))
        proc_dup_cl, _ = run_taskctl(self.repo, "claim", "guards", "01", check=False)
        self.assertNotEqual(proc_dup_cl.returncode, 0)
        t1.write_text(t1_orig, encoding="utf-8")

        # Low: Task ID 9999 prevents creating invalid 10000-*.md
        t9999 = tasks_dir / "9999-cap.md"
        t9999.write_text(
            "# 9999: Cap\n\n"
            "- **ID:** 9999\n"
            "- **Status:** ready\n"
            "- **Slice Type:** vertical\n"
            "- **Blocked by:** none\n\n"
            "## What to Build\n\nFinal slot.\n\n"
            "## Acceptance Criteria\n\n- [ ] Ok.\n",
            encoding="utf-8",
        )
        proc_cap, _ = run_taskctl(self.repo, "add-task", "guards", "overflow", "--title", "Overflow", check=False)
        self.assertNotEqual(proc_cap.returncode, 0)
        self.assertIn("9999", proc_cap.stderr)
        self.assertFalse((tasks_dir / "10000-overflow.md").exists())

    def test_ordered_checkboxes_draft_frontier_fenced_section_and_concurrent_lock(self) -> None:
        # 1. P2-1 & P2-2: draft spec has empty frontier (tasks in waiting_on_spec); fenced-code-only section is valid
        run_taskctl(self.repo, "init", "hardening", "--title", "Hardening Spec")
        spec_file = self.repo / ".workflow" / "tasks" / "hardening" / "spec.md"
        spec_file.write_text(
            "# Hardening Spec\n\n"
            "- **Slug:** hardening\n"
            "- **Status:** draft\n"
            "- **Owner:** dev\n\n"
            "## Problem Statement\n\nFix edge cases.\n\n"
            "## Solution\n\n```text\nOrdered checklist + lock + draft frontier\n```\n\n"
            "## Implementation Decisions\n\nUse flock.\n\n"
            "## Invariants & Test Seams\n\nNo lost updates.\n\n"
            "## Acceptance Criteria\n\n1. [ ] All checks pass\n\n"
            "## Out of Scope\n\nExternal services.\n",
            encoding="utf-8",
        )
        run_taskctl(self.repo, "add-task", "hardening", "ordered-slice", "--title", "Ordered Slice")
        t1 = self.repo / ".workflow" / "tasks" / "hardening" / "tasks" / "01-ordered-slice.md"
        t1.write_text(
            "# 01: Ordered Slice\n\n"
            "- **ID:** 01\n"
            "- **Status:** ready\n"
            "- **Slice Type:** vertical\n"
            "- **Blocked by:** none\n\n"
            "## What to Build\n\n```python\nassert True\n```\n\n"
            "## Acceptance Criteria\n\n"
            "1. [x] First step done\n"
            "2. [ ] Second step pending\n"
            "3) [ ] Third step pending\n",
            encoding="utf-8",
        )
        _, fr_draft = run_taskctl(self.repo, "frontier", "hardening")
        assert fr_draft is not None
        self.assertEqual(fr_draft["ready_frontier"], [])
        self.assertEqual([t["id"] for t in fr_draft["waiting_on_spec"]], ["01"])

        # ready-spec succeeds even though ## Solution and ## What to Build contain only fenced code blocks
        run_taskctl(self.repo, "ready-spec", "hardening")
        _, fr_ready = run_taskctl(self.repo, "frontier", "hardening")
        assert fr_ready is not None
        self.assertEqual([t["id"] for t in fr_ready["ready_frontier"]], ["01"])

        # 2. P1-11: Ordered checklists block plain done, get checked by done --check-all, pass validate --strict
        run_taskctl(self.repo, "claim", "hardening", "01")
        proc_uncheck, _ = run_taskctl(self.repo, "done", "hardening", "01", check=False)
        self.assertNotEqual(proc_uncheck.returncode, 0)
        self.assertIn("unchecked", proc_uncheck.stderr.lower())
        run_taskctl(self.repo, "done", "hardening", "01", "--check-all")
        t1_done = t1.read_text(encoding="utf-8")
        self.assertIn("2. [x] Second step pending", t1_done)
        self.assertIn("3) [x] Third step pending", t1_done)
        run_taskctl(self.repo, "validate", "hardening", "--strict")

        # Ordered spec checklist also respected by complete-spec --check-all
        proc_cs_plain, _ = run_taskctl(self.repo, "complete-spec", "hardening", check=False)
        self.assertNotEqual(proc_cs_plain.returncode, 0)
        run_taskctl(self.repo, "complete-spec", "hardening", "--check-all")
        self.assertIn("1. [x] All checks pass", spec_file.read_text(encoding="utf-8"))

        # 3. P1-15: Concurrent add-task gets distinct sequential IDs; concurrent claim succeeds for exactly 1 process
        run_taskctl(self.repo, "init", "conc", "--title", "Concurrent Spec")
        conc_spec = self.repo / ".workflow" / "tasks" / "conc" / "spec.md"
        conc_spec.write_text(
            "# Concurrent Spec\n\n"
            "- **Slug:** conc\n"
            "- **Status:** ready\n"
            "- **Owner:** dev\n\n"
            "## Problem Statement\n\nRace check.\n\n"
            "## Solution\n\nFlock.\n\n"
            "## Implementation Decisions\n\nPer-spec lock.\n\n"
            "## Invariants & Test Seams\n\nAtomic transitions.\n\n"
            "## Acceptance Criteria\n\n- [ ] Safe.\n\n"
            "## Out of Scope\n\nNone.\n",
            encoding="utf-8",
        )
        p_add1 = subprocess.Popen(
            [sys.executable, "-B", str(TASKCTL_SCRIPT), "--repo", str(self.repo), "--json", "add-task", "conc", "alpha", "--title", "Alpha"],
            cwd=str(self.repo),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        p_add2 = subprocess.Popen(
            [sys.executable, "-B", str(TASKCTL_SCRIPT), "--repo", str(self.repo), "--json", "add-task", "conc", "beta", "--title", "Beta"],
            cwd=str(self.repo),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out1, err1 = p_add1.communicate()
        out2, err2 = p_add2.communicate()
        self.assertEqual(p_add1.returncode, 0, err1)
        self.assertEqual(p_add2.returncode, 0, err2)
        ids = {json.loads(out1)["id"], json.loads(out2)["id"]}
        self.assertEqual(ids, {"01", "02"})

        p_cl1 = subprocess.Popen(
            [sys.executable, "-B", str(TASKCTL_SCRIPT), "--repo", str(self.repo), "--json", "claim", "conc", "01"],
            cwd=str(self.repo),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        p_cl2 = subprocess.Popen(
            [sys.executable, "-B", str(TASKCTL_SCRIPT), "--repo", str(self.repo), "--json", "claim", "conc", "01"],
            cwd=str(self.repo),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        _, _ = p_cl1.communicate()
        _, _ = p_cl2.communicate()
        self.assertEqual(sorted([p_cl1.returncode, p_cl2.returncode]), [0, 1])
        run_taskctl(self.repo, "validate", "conc")

        # 4. R1 P2-6: Section containing ONLY a 4-space indented code block passes ready-spec & validate --strict
        run_taskctl(self.repo, "init", "indented", "--title", "Indented Spec")
        ind_spec = self.repo / ".workflow" / "tasks" / "indented" / "spec.md"
        ind_spec.write_text(
            "# Indented Spec\n\n"
            "- **Slug:** indented\n"
            "- **Status:** draft\n"
            "- **Owner:** dev\n\n"
            "## Problem Statement\n\nIndented code check.\n\n"
            "## Solution\n\n    echo indented-solution\n\n"
            "## Implementation Decisions\n\nKeep checkboxes out of code.\n\n"
            "## Invariants & Test Seams\n\nUnit tested.\n\n"
            "## Acceptance Criteria\n\n- [ ] Works.\n\n"
            "## Out of Scope\n\nNone.\n",
            encoding="utf-8",
        )
        run_taskctl(self.repo, "ready-spec", "indented")
        run_taskctl(self.repo, "validate", "indented", "--strict")

        # 5. R1 P1-8: Unwritable spec lock fails closed (never writes spec.md unlocked)
        lock_file = self.repo / ".git" / "dev-workflow-taskctl-locked-fail.lock"
        lock_file.write_text("", encoding="utf-8")
        lock_file.chmod(0o444)
        try:
            proc_lk, _ = run_taskctl(self.repo, "init", "locked-fail", "--title", "Should Fail", check=False)
            self.assertNotEqual(proc_lk.returncode, 0)
            self.assertIn("lock", proc_lk.stderr.lower())
            self.assertFalse((self.repo / ".workflow" / "tasks" / "locked-fail" / "spec.md").exists())
        finally:
            lock_file.chmod(0o600)

    def test_shared_worktree_anchor_and_safe_clean_lifecycle(self) -> None:
        # Prepare a real git repo with .workflow/ ignored and a linked worktree
        (self.repo / ".gitignore").write_text(".workflow/\n", encoding="utf-8")
        (self.repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        run_git(self.repo, "add", ".gitignore", "README.md")
        run_git(self.repo, "commit", "-m", "init")

        wt_dir = self.repo / ".workflow" / "worktrees" / "slice-01"
        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        run_git(self.repo, "worktree", "add", "-b", "feat/slice-01", str(wt_dir), "main")

        # 1. init from main puts spec under main/.workflow/tasks/ (untracked by Git)
        _, init_res = run_taskctl(self.repo, "init", "wt-shared", "--title", "Shared Task")
        assert init_res is not None
        self.assertEqual(init_res["spec_file"], ".workflow/tasks/wt-shared/spec.md")
        self.assertEqual(run_git(self.repo, "status", "--short").stdout.strip(), "")

        spec_main = self.repo / ".workflow" / "tasks" / "wt-shared" / "spec.md"
        fill_valid_spec(spec_main, "wt-shared")
        run_taskctl(self.repo, "ready-spec", "wt-shared")
        run_taskctl(self.repo, "add-task", "wt-shared", "s1", "--title", "Slice 1")

        # 2. claim & done executed from linked worktree mutate main's shared .workflow/tasks/ (zero duplicate inside worktree)
        run_taskctl(wt_dir, "claim", "wt-shared", "01")
        self.assertFalse((wt_dir / ".workflow" / "tasks").exists())
        self.assertIn("- **Status:** in-progress", (self.repo / ".workflow" / "tasks" / "wt-shared" / "tasks" / "01-s1.md").read_text(encoding="utf-8"))
        run_taskctl(wt_dir, "done", "wt-shared", "01", "--check-all")
        self.assertIn("- **Status:** done", (self.repo / ".workflow" / "tasks" / "wt-shared" / "tasks" / "01-s1.md").read_text(encoding="utf-8"))

        # Create a second active spec that must stay protected during clean --all
        run_taskctl(self.repo, "init", "still-active", "--title", "Still Active")
        fill_valid_spec(self.repo / ".workflow" / "tasks" / "still-active" / "spec.md", "still-active")
        run_taskctl(self.repo, "ready-spec", "still-active")
        run_taskctl(self.repo, "add-task", "still-active", "a1", "--title", "Active 1")
        run_taskctl(self.repo, "claim", "still-active", "01")

        # 3. clean guards: refuse incomplete without --force, refuse --all --force, refuse missing args
        p_no_arg, _ = run_taskctl(self.repo, "clean", check=False)
        self.assertNotEqual(p_no_arg.returncode, 0)
        p_both, _ = run_taskctl(self.repo, "clean", "still-active", "--all", check=False)
        self.assertNotEqual(p_both.returncode, 0)
        p_all_force, _ = run_taskctl(self.repo, "clean", "--all", "--force", check=False)
        self.assertNotEqual(p_all_force.returncode, 0)
        p_active, _ = run_taskctl(self.repo, "clean", "still-active", check=False)
        self.assertNotEqual(p_active.returncode, 0)
        self.assertTrue((self.repo / ".workflow" / "tasks" / "still-active" / "spec.md").is_file())

        # Complete wt-shared, then dry-run clean --all previews only wt-shared with zero deletion
        run_taskctl(wt_dir, "complete-spec", "wt-shared", "--check-all")
        _, dry_all = run_taskctl(self.repo, "clean", "--all", "--dry-run")
        assert dry_all is not None
        self.assertEqual([c["slug"] for c in dry_all["cleaned"]], ["wt-shared"])
        self.assertEqual([s["slug"] for s in dry_all["skipped"]], ["still-active"])
        self.assertTrue(spec_main.is_file())

        # Real clean --all removes wt-shared and keeps still-active untouched
        _, real_all = run_taskctl(wt_dir, "clean", "--all")
        assert real_all is not None
        self.assertEqual([c["slug"] for c in real_all["cleaned"]], ["wt-shared"])
        self.assertFalse((self.repo / ".workflow" / "tasks" / "wt-shared").exists())
        self.assertTrue((self.repo / ".workflow" / "tasks" / "still-active" / "spec.md").is_file())

        # Single-slug --force cleans an incomplete spec when explicitly asked
        _, force_one = run_taskctl(self.repo, "clean", "still-active", "--force")
        assert force_one is not None
        self.assertEqual([c["slug"] for c in force_one["cleaned"]], ["still-active"])
        self.assertFalse((self.repo / ".workflow" / "tasks" / "still-active").exists())

        # 4. Adversarial fail-closed clean checks: .env, tracked file, nested git repo, escaping symlink (zero partial delete)
        outside_file = self.sandbox / "outside-secret.txt"
        outside_file.write_text("secret\n", encoding="utf-8")
        for case_slug, poison_fn in (
            ("poison-env", lambda d: (d / ".env").write_text("KEY=1\n", encoding="utf-8")),
            ("poison-sym", lambda d: (d / "escape.link").symlink_to(outside_file)),
            ("poison-git", lambda d: (d / "nested").mkdir() or run_git(d / "nested", "init", "-q")),
        ):
            run_taskctl(self.repo, "init", case_slug, "--title", case_slug)
            sp = self.repo / ".workflow" / "tasks" / case_slug / "spec.md"
            fill_valid_spec(sp, case_slug)
            run_taskctl(self.repo, "ready-spec", case_slug)
            run_taskctl(self.repo, "add-task", case_slug, "t1", "--title", "T1")
            run_taskctl(self.repo, "done", case_slug, "01", "--check-all")
            run_taskctl(self.repo, "complete-spec", case_slug, "--check-all")
            poison_fn(self.repo / ".workflow" / "tasks" / case_slug)
            p_bad, _ = run_taskctl(self.repo, "clean", case_slug, check=False)
            self.assertNotEqual(p_bad.returncode, 0, f"{case_slug} must fail closed")
            self.assertTrue(sp.is_file(), f"{case_slug} suffered partial deletion")

        # Git-tracked file inside completed spec directory must also fail closed with zero partial deletion
        run_taskctl(self.repo, "init", "poison-tracked", "--title", "Tracked")
        sp_tr = self.repo / ".workflow" / "tasks" / "poison-tracked" / "spec.md"
        fill_valid_spec(sp_tr, "poison-tracked")
        run_taskctl(self.repo, "ready-spec", "poison-tracked")
        run_taskctl(self.repo, "add-task", "poison-tracked", "t1", "--title", "T1")
        run_taskctl(self.repo, "done", "poison-tracked", "01", "--check-all")
        run_taskctl(self.repo, "complete-spec", "poison-tracked", "--check-all")
        tr_file = self.repo / ".workflow" / "tasks" / "poison-tracked" / "tracked.txt"
        tr_file.write_text("keep\n", encoding="utf-8")
        run_git(self.repo, "add", "-f", str(tr_file.relative_to(self.repo)))
        p_tr, _ = run_taskctl(self.repo, "clean", "poison-tracked", check=False)
        self.assertNotEqual(p_tr.returncode, 0)
        self.assertTrue(sp_tr.is_file())
        self.assertTrue(tr_file.is_file())
        run_git(self.repo, "rm", "--cached", "-f", str(tr_file.relative_to(self.repo)))
        run_git(self.repo, "worktree", "remove", "--force", str(wt_dir))


if __name__ == "__main__":
    unittest.main()
