"""Executable repository standards checks (replaces prose-only rules in docs/rules/)."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import os
import re
import subprocess
import sys
import sysconfig
import unittest
import urllib.parse
from pathlib import Path

from helpers import REPO_ROOT

MAX_SKILL_LINES = 50
MAX_AGENTS_MD_LINES = 20
REQUIRED_PERMANENT_RULES = ("代码化优先", "失败固化为门禁")
EXPECTED_MANUAL_SKILLS = {"z-init"}
EXPECTED_AUTO_CORE_SKILLS = {"z-git", "z-task", "z-verify", "z-inv"}
EXPECTED_AUTO_OPTIONAL_SKILLS = {
    "z-debug",
    "z-review",
    "z-design",
    "z-research",
    "z-tdd",
    "z-rust",
    "z-roles",
}
EXPECTED_ALL_SKILLS = EXPECTED_MANUAL_SKILLS | EXPECTED_AUTO_CORE_SKILLS | EXPECTED_AUTO_OPTIONAL_SKILLS
CLI_SCRIPTS = (
    REPO_ROOT / "skills" / "z-git" / "scripts" / "workflow.py",
    REPO_ROOT / "skills" / "z-init" / "scripts" / "bootstrap.py",
    REPO_ROOT / "skills" / "z-task" / "scripts" / "taskctl.py",
)
HOOK_NAMES = ("pre-commit", "pre-push", "post-merge")


def _parse_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return {}
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}
    meta: dict[str, str] = {}
    for ln in lines[1:end_idx]:
        stripped = ln.strip()
        if not stripped or stripped.startswith("#") or ":" not in ln:
            continue
        k, raw_v = ln.split(":", 1)
        val = raw_v.strip()
        if val.startswith('"'):
            m_q = re.match(r'^"((?:\\.|[^"\\])*)"(?:\s*(?:#.*)?)$', val)
            val = m_q.group(1) if m_q else val.strip('"')
        elif val.startswith("'"):
            m_sq = re.match(r"^'((?:''|[^'])*)'(?:\s*(?:#.*)?)$", val)
            val = m_sq.group(1).replace("''", "'") if m_sq else val.strip("'")
        else:
            # Strip YAML inline comment on unquoted scalar (e.g. `true # manual`).
            val = re.sub(r"(?:^|\s+)#.*$", "", val).strip()
        meta[k.strip()] = val
    return meta


def _parse_yaml_bool(raw: str | None) -> bool | None:
    if raw is None or raw == "":
        return None
    low = raw.strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return None


def _extract_h2_section_body(active_md: str, heading_title: str) -> list[str] | None:
    lines = active_md.splitlines()
    collecting = False
    body: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s.startswith("## "):
            if collecting:
                break
            if s[3:].strip() == heading_title:
                collecting = True
            continue
        if collecting and s.startswith("# "):
            break
        if collecting:
            body.append(ln)
    return body if collecting else None


def _has_optional_skill_criteria(active_md: str) -> tuple[bool, bool]:
    body = _extract_h2_section_body(active_md, "启用与跳过标准")
    if body is None:
        return False, False
    enable_re = re.compile(r"^\s*[-*+]\s+(?:\*\*|__)?启用(?:\*\*|__)?\s*[：:]\s*(\S.*)$")
    skip_re = re.compile(r"^\s*[-*+]\s+(?:\*\*|__)?跳过(?:\*\*|__)?\s*[：:]\s*(\S.*)$")
    has_enable = any(enable_re.match(ln) for ln in body)
    has_skip = any(skip_re.match(ln) for ln in body)
    return has_enable, has_skip


def _has_external_tmp_reference(text: str) -> bool:
    return bool(re.search(r"(?:^|[\s`'\"(=:,;：，、（【\[])/tmp(?:/|[\s`'\"=:),;：，、。）】\]]|$)", text))


def _gfm_heading_slugs(md_text: str) -> set[str]:
    active = _strip_non_active_markdown(md_text)
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    for ln in active.splitlines():
        m = re.match(r"^\s*#{1,6}\s+(.+?)\s*$", ln)
        if not m:
            continue
        raw_h = re.sub(r"\s+#+\s*$", "", m.group(1)).strip()
        raw_h = re.sub(r"`([^`]*)`", r"\1", raw_h)
        raw_h = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", raw_h)
        base = raw_h.strip().lower()
        # Match GitHub GFM github-slugger: keep Unicode alnum, space, '-', '_'; map spaces to '-' (preserving leading '-' after stripped emoji).
        cleaned_chars = [ch for ch in base if ch.isalnum() or ch in (" ", "-", "_")]
        slug = re.sub(r"\s+", "-", "".join(cleaned_chars))
        if not slug:
            continue
        cnt = counts.get(slug, 0)
        counts[slug] = cnt + 1
        slugs.add(slug if cnt == 0 else f"{slug}-{cnt}")
    return slugs


def _parse_inline_link_dest(raw_inside: str) -> str:
    s = raw_inside.strip()
    if not s:
        return ""
    if s.startswith("<"):
        end = s.find(">")
        if end != -1:
            return s[1:end].strip()
    return s.split(None, 1)[0].strip()


def _validate_markdown_links(source_path: Path, text: str, repo_root: Path) -> list[str]:
    errors: list[str] = []
    active = _strip_non_active_markdown(text)

    ref_defs: dict[str, str] = {}
    for m_def in re.finditer(r"^\s*\[([^\]]+)\]:\s*(\S+)(?:\s+.*)?$", active, re.MULTILINE):
        dest = m_def.group(2).strip()
        if dest.startswith("<") and dest.endswith(">"):
            dest = dest[1:-1].strip()
        ref_defs[m_def.group(1).strip().lower()] = dest

    targets_to_check: list[tuple[str, str]] = [
        (f"[{ref_id}]: {dest}", dest) for ref_id, dest in ref_defs.items()
    ]
    # Single-pass scan: skip inline code spans outside links, while preserving links with backtick labels like [`README.md`](...).
    link_or_code_re = re.compile(
        r"`[^`\n]+`"
        r"|(?<!!)\[(?:`[^`\n]+`|[^\]\n])+\]\(([^)\n]+)\)"
        r"|(?<!!)\[((?:`[^`\n]+`|[^\]\n])+)\]\[([^\]]*)\]"
    )
    for m in link_or_code_re.finditer(active):
        if m.group(1) is not None:
            dest = _parse_inline_link_dest(m.group(1))
            if dest:
                targets_to_check.append((m.group(0), dest))
        elif m.group(2) is not None:
            ref_key = (m.group(3) or m.group(2)).strip().lower()
            if ref_key in ref_defs:
                targets_to_check.append((m.group(0), ref_defs[ref_key]))
            elif m.group(3).strip():
                errors.append(f"Undefined reference link {m.group(0)!r} in {source_path.name}")

    real_root = repo_root.resolve()
    heading_cache: dict[Path, set[str]] = {}
    for raw_expr, dest in targets_to_check:
        if dest.startswith(("http://", "https://", "mailto:")):
            continue
        if "<" in dest and ">" in dest:
            # Template path placeholder such as .workflow/tasks/<slug>/spec.md
            continue
        if "#" in dest:
            rel_part, anchor_raw = dest.split("#", 1)
            anchor = urllib.parse.unquote(anchor_raw).strip().lower()
        else:
            rel_part, anchor = dest, ""
        target_path = (source_path.parent / rel_part).resolve() if rel_part else source_path.resolve()
        if not target_path.exists():
            errors.append(f"Broken link target {dest!r} ({raw_expr}) in {source_path.name}")
            continue
        if not target_path.is_relative_to(real_root):
            errors.append(f"Escaping link target {dest!r} ({raw_expr}) in {source_path.name}")
            continue
        if anchor and target_path.is_file() and target_path.suffix == ".md":
            if target_path not in heading_cache:
                heading_cache[target_path] = _gfm_heading_slugs(target_path.read_text(encoding="utf-8"))
            if anchor not in heading_cache[target_path]:
                errors.append(
                    f"Missing anchor '#{anchor}' in {target_path.name} (from {raw_expr} in {source_path.name})"
                )
    return errors


def _strip_non_active_markdown(content: str) -> str:
    lines = content.splitlines()
    out_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    in_comment = False
    for line in lines:
        if in_fence:
            stripped = line.lstrip()
            if re.match(r"^" + re.escape(fence_char) + r"{" + str(fence_len) + r",}\s*$", stripped):
                in_fence = False
            continue
        if not in_comment:
            fence_m = re.match(r"^\s*(`{3,}|~{3,})", line)
            if fence_m:
                in_fence = True
                fence_char = fence_m.group(1)[0]
                fence_len = len(fence_m.group(1))
                continue
        pos = 0
        chunks: list[str] = []
        while pos < len(line):
            if in_comment:
                end = line.find("-->", pos)
                if end == -1:
                    pos = len(line)
                else:
                    in_comment = False
                    pos = end + 3
            else:
                start = line.find("<!--", pos)
                if start == -1:
                    chunks.append(line[pos:])
                    pos = len(line)
                else:
                    chunks.append(line[pos:start])
                    in_comment = True
                    pos = start + 4
        text = "".join(chunks)
        if text.strip():
            out_lines.append(text)
    return "\n".join(out_lines)


def _has_active_rule(content: str, rule_name: str) -> bool:
    active = _strip_non_active_markdown(content)
    pattern = re.compile(
        r"^\s*(?:[-*+]\s+)?(?:\*\*|__)?\s*" + re.escape(rule_name) + r"\s*(?:\*\*|__)?\s*[：:]"
    )
    return any(pattern.match(line) for line in active.splitlines())


def _is_stdlib_module(module_name: str) -> bool:
    if module_name == "__future__" or module_name in sys.builtin_module_names:
        return True
    stdlib_names = getattr(sys, "stdlib_module_names", None)
    if stdlib_names is not None:
        return module_name in stdlib_names

    # Python 3.9 fallback: verify spec lives inside Python stdlib dirs (never site-packages, repo, or external namespace pkg).
    spec = importlib.util.find_spec(module_name)
    if spec is None:
        return False
    if spec.origin in ("built-in", "frozen"):
        return True
    paths = sysconfig.get_paths()
    stdlib_roots = [
        Path(paths[k]).resolve()
        for k in ("stdlib", "platstdlib")
        if k in paths and paths[k]
    ]
    site_roots = [
        Path(paths[k]).resolve()
        for k in ("purelib", "platlib")
        if k in paths and paths[k]
    ]

    def _in_stdlib(candidate: Path) -> bool:
        resolved = candidate.resolve()
        if any(resolved == sr or str(resolved).startswith(str(sr) + os.sep) for sr in site_roots):
            return False
        return any(resolved == st or str(resolved).startswith(str(st) + os.sep) for st in stdlib_roots)

    if spec.origin is None:
        locs = list(spec.submodule_search_locations or [])
        return bool(locs) and all(_in_stdlib(Path(loc)) for loc in locs)

    return _in_stdlib(Path(spec.origin))


def _imported_top_level_modules(tree: ast.Module) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".")[0])
    return modules


def _has_executable_disable_bytecode(tree: ast.Module) -> bool:
    """Return True if module body has an executable top-level `sys.dont_write_bytecode = True`."""
    for stmt in tree.body:
        if not isinstance(stmt, ast.Assign):
            continue
        if not (isinstance(stmt.value, ast.Constant) and stmt.value.value is True):
            continue
        for target in stmt.targets:
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "sys"
                and target.attr == "dont_write_bytecode"
            ):
                return True
    return False


class RepositoryRulesTests(unittest.TestCase):
    def test_verification_table_selects_individual_test_suites(self) -> None:
        manual = (REPO_ROOT / "docs" / "agents" / "verify.md").read_text(encoding="utf-8")
        # Every suite needs a focused entry. Keep full regression outside the daily table.
        rows = re.findall(r"^\|([^|\n]+)\| *`([^`\n]+)`", manual, re.MULTILINE)
        scopes = {command: scope for scope, command in rows}

        def command_for(filename: str) -> str:
            return f'python3 -B -m unittest discover -s tests -p "{filename}" -v'

        suites = (REPO_ROOT / "tests").glob("test_*.py")
        self.assertEqual(set(scopes), {command_for(suite.name) for suite in suites})
        for script in CLI_SCRIPTS:
            self.assertIn(str(script.relative_to(REPO_ROOT)), scopes[command_for(f"test_{script.name}")])

    def test_all_skills_stay_within_line_budget(self) -> None:
        skill_files = sorted((REPO_ROOT / "skills").glob("*/SKILL.md"))
        found_names = {p.parent.name for p in skill_files}
        self.assertEqual(found_names, EXPECTED_ALL_SKILLS)
        for skill_md in skill_files:
            text = skill_md.read_text(encoding="utf-8")
            line_count = len(text.splitlines())
            self.assertLessEqual(
                line_count,
                MAX_SKILL_LINES,
                f"{skill_md.relative_to(REPO_ROOT)} has {line_count} lines (limit {MAX_SKILL_LINES})",
            )
            fm = _parse_frontmatter(text)
            skill_name = skill_md.parent.name
            self.assertEqual(
                fm.get("name"),
                skill_name,
                f"{skill_md.relative_to(REPO_ROOT)} frontmatter name mismatch",
            )
            self.assertTrue(
                bool(fm.get("description")),
                f"{skill_md.relative_to(REPO_ROOT)} missing frontmatter description",
            )
            raw_dmi = fm.get("disable-model-invocation")
            parsed_dmi = _parse_yaml_bool(raw_dmi)
            if raw_dmi is not None:
                self.assertIsNotNone(
                    parsed_dmi,
                    f"{skill_md.relative_to(REPO_ROOT)} has non-boolean disable-model-invocation: {raw_dmi!r}",
                )
            is_manual = parsed_dmi is True
            if skill_name in EXPECTED_MANUAL_SKILLS:
                self.assertTrue(
                    is_manual,
                    f"Manual skill {skill_name!r} must set disable-model-invocation: true",
                )
            else:
                self.assertFalse(
                    is_manual,
                    f"Auto-trigger skill {skill_name!r} must NOT set disable-model-invocation: true",
                )
            if skill_name == "z-task" or skill_name in EXPECTED_AUTO_OPTIONAL_SKILLS:
                active = _strip_non_active_markdown(text)
                has_enable, has_skip = _has_optional_skill_criteria(active)
                self.assertTrue(
                    has_enable and has_skip,
                    f"Conditional skill {skill_name!r} must declare non-empty 启用 and 跳过 bullets under '## 启用与跳过标准'",
                )

    def test_agents_md_and_template_are_thin_and_include_permanent_rules(self) -> None:
        targets = (
            REPO_ROOT / "AGENTS.md",
            REPO_ROOT / "skills" / "z-init" / "templates" / "AGENTS.md.tmpl",
        )
        for path in targets:
            text = path.read_text(encoding="utf-8")
            line_count = len(text.splitlines())
            self.assertLessEqual(
                line_count,
                MAX_AGENTS_MD_LINES,
                f"{path.relative_to(REPO_ROOT)} has {line_count} lines (limit {MAX_AGENTS_MD_LINES})",
            )
            for rule_name in REQUIRED_PERMANENT_RULES:
                self.assertTrue(
                    _has_active_rule(text, rule_name),
                    f"{path.relative_to(REPO_ROOT)} missing active permanent rule {rule_name!r}",
                )

    def test_cli_scripts_use_only_python_stdlib_and_disable_bytecode(self) -> None:
        for script in CLI_SCRIPTS:
            source = script.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(script))
            self.assertTrue(
                _has_executable_disable_bytecode(tree),
                f"{script.relative_to(REPO_ROOT)} must execute `sys.dont_write_bytecode = True` at top level",
            )
            imports = _imported_top_level_modules(tree)
            non_stdlib = sorted(m for m in imports if not _is_stdlib_module(m))
            self.assertEqual(
                non_stdlib,
                [],
                f"{script.relative_to(REPO_ROOT)} imports non-stdlib module(s): {non_stdlib}",
            )

    def test_managed_hooks_match_templates_and_are_executable(self) -> None:
        tmpl_dir = REPO_ROOT / "skills" / "z-init" / "templates" / "hooks"
        hooks_dir = REPO_ROOT / ".githooks"
        bs_spec = importlib.util.spec_from_file_location(
            "dev_workflow_bootstrap_rules_check",
            str(REPO_ROOT / "skills" / "z-init" / "scripts" / "bootstrap.py"),
        )
        assert bs_spec is not None and bs_spec.loader is not None
        bs_mod = importlib.util.module_from_spec(bs_spec)
        bs_spec.loader.exec_module(bs_mod)
        for name in HOOK_NAMES:
            tmpl = tmpl_dir / name
            installed = hooks_dir / name
            self.assertTrue(installed.is_file(), f"Missing installed hook .githooks/{name}")
            self.assertTrue(os.access(installed, os.X_OK), f"Hook not executable: .githooks/{name}")
            tmpl_bytes = tmpl.read_bytes()
            self.assertEqual(
                installed.read_bytes(),
                tmpl_bytes,
                f".githooks/{name} drifted from template {tmpl.relative_to(REPO_ROOT)}",
            )
            digest = hashlib.sha256(tmpl_bytes).hexdigest()
            self.assertIn(
                digest,
                bs_mod.KNOWN_OFFICIAL_HOOK_SHA256[name],
                f"Current hook template {name} SHA-256 ({digest}) missing from bootstrap.KNOWN_OFFICIAL_HOOK_SHA256",
            )

    def test_active_docs_and_templates_contain_no_legacy_escape_paths(self) -> None:
        checked_files = [
            REPO_ROOT / "AGENTS.md",
            REPO_ROOT / "README.md",
            *sorted((REPO_ROOT / "docs").rglob("*.md")),
            *sorted((REPO_ROOT / "skills").glob("*/SKILL.md")),
            *sorted((REPO_ROOT / "skills").glob("*/references/*.md")),
            *sorted((REPO_ROOT / "skills" / "z-init" / "templates").rglob("*")),
        ]
        for path in checked_files:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(
                "~/.worktrees",
                text,
                f"Legacy ~/.worktrees reference found in {path.relative_to(REPO_ROOT)}",
            )
            self.assertNotIn(
                ".runtime/",
                text,
                f"Legacy .runtime/ reference found in {path.relative_to(REPO_ROOT)}",
            )
            self.assertNotIn(
                "docs/specs",
                text,
                f"Legacy docs/specs reference found in {path.relative_to(REPO_ROOT)} (task state must live under .workflow/tasks/)",
            )
            self.assertFalse(
                _has_external_tmp_reference(text),
                f"External /tmp reference found in {path.relative_to(REPO_ROOT)}",
            )

    def test_python39_stdlib_fallback_rejects_external_namespace_package(self) -> None:
        from helpers import cleanup_sandbox, make_sandbox

        sandbox = make_sandbox("ns-pkg")
        ns_pkg_name = "dev_workflow_fake_third_party_ns"
        (sandbox / ns_pkg_name).mkdir()
        sys.path.insert(0, str(sandbox))
        orig_stdlib = getattr(sys, "stdlib_module_names", None)
        try:
            if hasattr(sys, "stdlib_module_names"):
                delattr(sys, "stdlib_module_names")
            self.assertFalse(_is_stdlib_module(ns_pkg_name))
            self.assertTrue(_is_stdlib_module("json"))
        finally:
            if orig_stdlib is not None:
                sys.stdlib_module_names = orig_stdlib
            if str(sandbox) in sys.path:
                sys.path.remove(str(sandbox))
            cleanup_sandbox(sandbox)

    def test_repo_mise_toml_exists_and_obeys_two_line_task_limit(self) -> None:
        mise_path = REPO_ROOT / "mise.toml"
        self.assertTrue(mise_path.is_file(), "Repository root must provide mise.toml")
        spec = importlib.util.spec_from_file_location(
            "dev_workflow_cli_rules_check",
            str(REPO_ROOT / "skills" / "z-git" / "scripts" / "workflow.py"),
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        errs = mod.validate_mise_toml_bytes(mise_path.read_bytes())
        self.assertEqual(errs, [], f"mise.toml rule violations: {errs}")
        layout_warns = mod.find_root_layout_warnings(REPO_ROOT)
        self.assertEqual(layout_warns, [], f"Stray root layout warnings: {layout_warns}")

    def test_bundled_skills_have_no_external_global_skill_dependencies(self) -> None:
        banned_external_skills = (
            "t3-dev-team",
            "z-team",
            "grilling",
            "domain-modeling",
            "setup-matt-pocock-skills",
        )
        skill_docs = [
            *sorted((REPO_ROOT / "skills").glob("*/SKILL.md")),
            *sorted((REPO_ROOT / "skills").glob("*/references/*.md")),
        ]
        for path in skill_docs:
            text = path.read_text(encoding="utf-8")
            for ext in banned_external_skills:
                self.assertNotIn(
                    ext,
                    text,
                    f"Self-contained skill doc {path.relative_to(REPO_ROOT)} must not depend on external skill {ext!r}",
                )
        link_checked_docs = [
            *skill_docs,
            REPO_ROOT / "README.md",
            REPO_ROOT / "docs" / "README.md",
        ]
        for path in link_checked_docs:
            errs = _validate_markdown_links(path, path.read_text(encoding="utf-8"), REPO_ROOT)
            self.assertEqual(errs, [], f"Link check failures in {path.relative_to(REPO_ROOT)}: {errs}")

    def test_rule_helpers_catch_negative_fixtures_and_allow_valid_cases(self) -> None:
        from helpers import cleanup_sandbox, make_sandbox

        # 1. YAML inline comment on disable-model-invocation must still resolve as boolean True
        fm_comment = _parse_frontmatter("---\nname: demo\ndisable-model-invocation: true # 手动\n---\n")
        self.assertIs(_parse_yaml_bool(fm_comment.get("disable-model-invocation")), True)

        # 2. Heading alone without non-empty 启用/跳过 bullets must fail; 1-char criteria must pass
        empty_criteria = "# Demo\n\n## 启用与跳过标准\n\n## 其他\n"
        self.assertEqual(_has_optional_skill_criteria(empty_criteria), (False, False))
        only_enable = "## 启用与跳过标准\n- **启用**：有明确触发条件\n"
        self.assertEqual(_has_optional_skill_criteria(only_enable), (True, False))
        short_criteria = "## 启用与跳过标准\n- 启用：是\n- 跳过：否\n"
        self.assertEqual(_has_optional_skill_criteria(short_criteria), (True, True))

        # 3. External /tmp path boundary check allows .workflow/runtime/tmp/... and rejects /tmp/... (including after Chinese colon)
        self.assertFalse(_has_external_tmp_reference("写入 .workflow/runtime/tmp/report.log"))
        self.assertTrue(_has_external_tmp_reference("写入 /tmp/report.html"))
        self.assertTrue(_has_external_tmp_reference("写入：/tmp/report.log"))
        self.assertTrue(_has_external_tmp_reference("fallback to `/tmp`"))

        # 4. Link checker catches backtick-labeled dead links/anchors, <absent.md>, and dead reference links; accepts titled links
        sandbox = make_sandbox("link-check")
        try:
            doc = sandbox / "SKILL.md"
            doc.write_text("# Entry\n\n## Real Section\n", encoding="utf-8")
            self.assertEqual(
                _validate_markdown_links(
                    doc,
                    '[自己](SKILL.md "入口")\n[`SKILL.md`](SKILL.md#real-section)\n`[ignored](absent.md)`\n',
                    sandbox,
                ),
                [],
            )
            self.assertTrue(_validate_markdown_links(doc, "[参考](<absent.md>)\n", sandbox))
            self.assertTrue(_validate_markdown_links(doc, "[`README.md`](SKILL.md#absent-anchor)\n", sandbox))
            self.assertTrue(_validate_markdown_links(doc, "[`missing.md`](missing.md)\n", sandbox))
            self.assertTrue(_validate_markdown_links(doc, "[参考][dead]\n\n[dead]: missing.md\n", sandbox))
            self.assertTrue(_validate_markdown_links(doc, "[断锚点](SKILL.md#不存在章节)\n", sandbox))

            # 5. Verify z-debug HITL template distinguishes green(0), red(1), and unobserved/write-error(2)
            loop_doc = (
                REPO_ROOT / "skills" / "z-debug" / "references" / "loop-patterns.md"
            ).read_text(encoding="utf-8")
            sh_block = loop_doc.split("```sh\n", 1)[1].split("\n```", 1)[0]
            script = sandbox / "hitl.sh"
            script.write_text(sh_block + "\n", encoding="utf-8")

            p_eof = subprocess.run(["sh", str(script)], cwd=str(sandbox), input="", text=True, capture_output=True)
            self.assertEqual(p_eof.returncode, 2)
            p_red_empty = subprocess.run(
                ["sh", str(script)], cwd=str(sandbox), input="red\n", text=True, capture_output=True
            )
            self.assertEqual(p_red_empty.returncode, 2)
            p_green = subprocess.run(
                ["sh", str(script)], cwd=str(sandbox), input="green\n", text=True, capture_output=True
            )
            self.assertEqual(p_green.returncode, 0)

            cap_dir = sandbox / ".workflow" / "runtime" / "diag"
            cap_dir.mkdir(parents=True, exist_ok=True)
            (cap_dir / "capture.txt").write_text("redacted error trace\n", encoding="utf-8")
            script_keep = sandbox / "hitl_keep.sh"
            script_keep.write_text(
                sh_block.replace('|| ! rm -f "$CAPTURE" 2>/dev/null', "") + "\n", encoding="utf-8"
            )
            p_red_ok = subprocess.run(
                ["sh", str(script_keep)], cwd=str(sandbox), input="red\n", text=True, capture_output=True
            )
            self.assertEqual(p_red_ok.returncode, 1)

            # Read-only diag/ directory (0555) with no stale files must fail write_verdict with exit 2 (unobserved), NEVER 1 (red)
            for p_rm in (cap_dir / "capture.txt", cap_dir / "verdict.txt"):
                p_rm.unlink(missing_ok=True)
            cap_dir.chmod(0o555)
            try:
                for inp in ("", "green\n"):
                    p_ro = subprocess.run(
                        ["sh", str(script)], cwd=str(sandbox), input=inp, text=True, capture_output=True
                    )
                    self.assertEqual(p_ro.returncode, 2, f"Read-only diag/ with input {inp!r} exited {p_ro.returncode}")
            finally:
                cap_dir.chmod(0o755)
        finally:
            cleanup_sandbox(sandbox)


if __name__ == "__main__":
    unittest.main()
