#!/usr/bin/env python3
"""Idempotent project workflow bootstrapper (safe to re-run on new or existing repos)."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
HOOK_NAMES = ("pre-commit", "pre-push", "post-merge")
MANAGED_HOOK_MARKER = "Managed by dev-workflow (project-bootstrap)"
KNOWN_OFFICIAL_HOOK_SHA256: dict[str, frozenset[str]] = {
    "pre-commit": frozenset(
        {
            "7f788b87499a3c538672e1c0c44f3292b9a3a00d5dcb9c8be1a26bf716306a88",  # current
            "2e738a6a4d784097a9e9f083f102f47170b9e9729404fd8ec15108226c8e444b",  # ab4b9de
            "bc6670ebf84cc8a3f007f677a4872043d3c972a9efe8b1fe0f8504e0e48a5e48",  # c24cc11c
            "7e4bf0a76f2d11294af1109a19f4f73277e7e645b5e7f1e5ec208e05784189e5",  # f94032ed / 688ce5fc
            "779a767d74e0246caa231e87df9c8d09dc126b1473571b5fcfe774922f3efb79",  # 36da7eab
            "c6bc7d381856f6861d85e58cdf02e0afe35585216256ddabdbacd5909552ef2f",  # 2dd84ebb
            "4ab60b7b0750839947870a338fd34c30ee32bd7460f46ccea3dd117afb1af752",  # 7f5607ec
        }
    ),
    "pre-push": frozenset(
        {
            "044b11f4e02c071e7f95ef7670c2828c5bc06d24896216f670887509f5604cf3",  # current
            "8e3ee44c9e0bc8c2c6d16ed65cf1fe7fdb6d86b9f45aff25bd0e459cd3e919a9",  # ab4b9de
            "529cd6fc775836059aef304b8069f4ab93dadb4ff5798dadda639b5f4b4c563e",  # c24cc11c
            "5d98776e2cb99c59f6ba5eff34a2b7b4576b56ca26e2bcd533dc12ab95f836d8",  # f94032ed / 2dd84ebb
            "6f27d43fcc31ddde8b8aa5dc0eff4d7bdcb0e862c5d8c78a96449ee1b21f71ab",  # 7f5607ec
        }
    ),
    "post-merge": frozenset(
        {
            "dff6cae949fe7608452bd4b38c02692d113adc8207d1e35e300c09965da344bd",  # current
            "6f2d8bdbeb205b2ef9294e6b815e67aa20559c8676d8de90a5faa383b23dc71c",  # ab4b9de
            "02b1cc6d497069909370d43d875fb86b8dbfbe0566aad79634f9188247fd0514",  # f94032ed / 36da7eab
            "867a54f6edbb7e62fd90edc5b67499caadb32b75f7f0c6795a5df230260f0820",  # 2dd84ebb
            "26956a9bab5747129f3a7c627903bda57c729f8aaf97ac5775647b079a33349c",  # 7f5607ec
        }
    ),
}
AGENTS_POINTER_MARKER = ".agents/workflow.json"
MAX_AGENTS_MD_LINES = 20
PERMANENT_AGENTS_RULES: tuple[tuple[str, str], ...] = (
    (
        "代码化优先",
        "- 代码化优先：永久文档（`AGENTS.md`、`docs/`）严禁复述代码已有事实、严禁写入可用类型/Schema/Linter/测试表达的约束、严禁落盘任务规划等时效性过程内容；仅保留自动化检查无法捕捉的决策依据（Why）、外部/运维事实与极薄入口指针。",
    ),
    (
        "失败固化为门禁",
        "- 失败固化为门禁：反复出现的失败模式或评审问题，转化为回归测试、代码检查或 Hook 拦截，不以追加文档禁令打补丁。",
    ),
)

WORKFLOW_DIR_NAME = ".workflow"
DEFAULT_RUNTIME_DIR = ".workflow/runtime"
DEFAULT_TASKS_DIR = ".workflow/tasks"
DEFAULT_CACHE_DIR = ".workflow/cache"
DEFAULT_WORKTREE_ROOT = ".workflow/worktrees"
RESERVED_WORKFLOW_SUBDIRS = {"runtime", "cache", "tasks"}

STACK_PRESETS: dict[str, dict[str, list[str]]] = {
    "go": {
        "always": [DEFAULT_RUNTIME_DIR, "coverage", "coverage.out", "bin"],
        "cache": [],
        "custom_commands": [],
    },
    "rust": {
        "always": [DEFAULT_RUNTIME_DIR, "coverage", "*.profraw"],
        "cache": ["target"],
        "custom_commands": [],
    },
    "node": {
        "always": [
            DEFAULT_RUNTIME_DIR,
            "coverage",
            "dist",
            "build",
            ".next",
            ".nuxt",
            ".vite",
            ".turbo",
            "playwright-report",
            "test-results",
        ],
        "cache": [".cache"],
        "custom_commands": [],
    },
    "python": {
        "always": [
            DEFAULT_RUNTIME_DIR,
            "coverage",
            "htmlcov",
            ".coverage",
            ".pytest_cache",
            ".mypy_cache",
            ".ruff_cache",
            "dist",
            "build",
        ],
        "cache": [],
        "custom_commands": [],
    },
    "swift": {
        "always": [DEFAULT_RUNTIME_DIR],
        "cache": [".build"],
        "custom_commands": [],
    },
}


class BootstrapError(RuntimeError):
    """Expected setup error."""


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
    )
    if check and proc.returncode != 0:
        raise BootstrapError(f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc


def detect_stacks(repo: Path) -> list[str]:
    stacks: list[str] = []
    if (repo / "go.mod").is_file():
        stacks.append("go")
    if (repo / "Cargo.toml").is_file():
        stacks.append("rust")
    if (repo / "package.json").is_file():
        stacks.append("node")
    if any((repo / f).is_file() for f in ("pyproject.toml", "setup.py", "requirements.txt")):
        stacks.append("python")
    if (repo / "Package.swift").is_file() or any(repo.glob("*.xcodeproj")) or any(repo.glob("*.xcworkspace")):
        stacks.append("swift")
    return stacks


def dedupe_keep_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def detect_default_branch(repo: Path, explicit: str | None) -> str:
    if explicit is not None:
        return explicit
    # Check symbolic origin/HEAD if remote exists
    sym = run_git(repo, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False)
    if sym.returncode == 0 and sym.stdout.strip().startswith("refs/remotes/origin/"):
        return sym.stdout.strip()[len("refs/remotes/origin/") :]
    for cand in ("main", "master"):
        if run_git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{cand}", check=False).returncode == 0:
            return cand
    cur = run_git(repo, "symbolic-ref", "--quiet", "HEAD", check=False)
    if cur.returncode == 0:
        full_ref = cur.stdout.strip()
        if full_ref.startswith("refs/heads/"):
            return full_ref[len("refs/heads/") :]
        if full_ref:
            return full_ref
    return "main"


VALID_MAIN_POLICIES = {"local", "pr"}
VALID_MERGE_STRATEGIES = {"squash", "rebase-ff"}
VALID_WORKSPACE_MODES = {"auto", "branch", "worktree"}
VALID_CACHE_MODES = {"threshold", "always", "manual"}


def _validate_str_list(value: Any, field_name: str) -> None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise BootstrapError(f"Invalid workflow.json: '{field_name}' must be an array of strings.")


def _validate_nonempty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise BootstrapError(f"Invalid workflow.json: '{field_name}' must be a non-empty trimmed string.")
    return value


def _is_valid_git_branch_name(repo: Path | None, name: str) -> bool:
    if not isinstance(name, str) or not name or name != name.strip():
        return False
    if name.startswith("-") or name in {"HEAD", "@"}:
        return False
    cwd = repo if (repo is not None and repo.is_dir()) else Path.cwd()
    proc = subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{name}"],
        cwd=str(cwd),
        capture_output=True,
    )
    return proc.returncode == 0


def validate_workflow_config(cfg: dict[str, Any], *, repo: Path | None = None) -> None:
    """Validate workflow.json fields match workflow.py schema strictly before any disk writes."""
    if "schema_version" in cfg:
        sv = cfg["schema_version"]
        if isinstance(sv, bool) or not isinstance(sv, int) or sv < 1:
            raise BootstrapError("Invalid workflow.json: 'schema_version' must be an integer >= 1.")
    if "default_branch" in cfg:
        db = _validate_nonempty_str(cfg["default_branch"], "default_branch")
        if not _is_valid_git_branch_name(repo, db):
            raise BootstrapError(f"Invalid workflow.json: 'default_branch' ({db!r}) is not a valid Git branch name.")
    if "remote" in cfg:
        _validate_nonempty_str(cfg["remote"], "remote")
    if "worktree_root" in cfg:
        _validate_nonempty_str(cfg["worktree_root"], "worktree_root")
    if "main_policy" in cfg:
        mp = _validate_nonempty_str(cfg["main_policy"], "main_policy")
        if mp not in VALID_MAIN_POLICIES:
            raise BootstrapError(
                f"Invalid workflow.json: 'main_policy' must be one of {sorted(VALID_MAIN_POLICIES)}."
            )
    if "merge_strategy" in cfg:
        ms = _validate_nonempty_str(cfg["merge_strategy"], "merge_strategy")
        if ms not in VALID_MERGE_STRATEGIES:
            raise BootstrapError(
                f"Invalid workflow.json: 'merge_strategy' must be one of {sorted(VALID_MERGE_STRATEGIES)}."
            )
    if "workspace_mode" in cfg:
        wm = _validate_nonempty_str(cfg["workspace_mode"], "workspace_mode")
        if wm not in VALID_WORKSPACE_MODES:
            raise BootstrapError(
                f"Invalid workflow.json: 'workspace_mode' must be one of {sorted(VALID_WORKSPACE_MODES)}."
            )
    if "cleanup" in cfg:
        cleanup = cfg["cleanup"]
        if not isinstance(cleanup, dict):
            raise BootstrapError("Invalid workflow.json: 'cleanup' must be an object.")
        for list_field in ("always", "protected", "custom_commands"):
            if list_field in cleanup:
                _validate_str_list(cleanup[list_field], f"cleanup.{list_field}")
        if "cache" in cleanup:
            cache = cleanup["cache"]
            if not isinstance(cache, dict):
                raise BootstrapError("Invalid workflow.json: 'cleanup.cache' must be an object.")
            if "mode" in cache:
                cm = _validate_nonempty_str(cache["mode"], "cleanup.cache.mode")
                if cm not in VALID_CACHE_MODES:
                    raise BootstrapError(
                        f"Invalid workflow.json: 'cleanup.cache.mode' must be one of {sorted(VALID_CACHE_MODES)}."
                    )
            if "threshold_mb" in cache:
                threshold = cache["threshold_mb"]
                if (
                    isinstance(threshold, bool)
                    or not isinstance(threshold, (int, float))
                    or not math.isfinite(threshold)
                    or threshold < 0
                ):
                    raise BootstrapError(
                        "Invalid workflow.json: 'cleanup.cache.threshold_mb' must be a finite number >= 0."
                    )
            if "targets" in cache:
                _validate_str_list(cache["targets"], "cleanup.cache.targets")


def resolve_git_common_dir(repo: Path) -> Path:
    """Resolve the absolute git common dir for repo (fallback to repo/.git)."""
    proc = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=str(repo),
        capture_output=True,
    )
    if proc.returncode == 0:
        raw = os.fsdecode(proc.stdout.rstrip(b"\r\n"))
        if raw:
            return Path(raw).resolve(strict=False)
    return (repo / ".git").resolve(strict=False)


def assert_in_repo_git_dir(repo: Path) -> None:
    """Reject repositories whose Git metadata directory resides outside repo."""
    real_repo = repo.resolve()
    proc = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=str(repo),
        capture_output=True,
    )
    if proc.returncode != 0:
        return
    git_common = Path(os.fsdecode(proc.stdout.rstrip(b"\r\n"))).resolve(strict=False)
    if not git_common.is_relative_to(real_repo):
        raise BootstrapError(
            f"Refusing to modify Git config outside repository ({git_common} is outside {real_repo})."
        )


def assert_safe_repo_path(repo: Path, rel_path: str) -> Path:
    """Verify rel_path has no symlink components or escapes outside repo."""
    real_repo = repo.resolve()
    rel = Path(rel_path)
    if rel.is_absolute() or not rel.parts or ".." in rel.parts or rel.parts[0] in {".", ""}:
        raise BootstrapError(f"Unsafe repository path: {rel_path!r}")
    cur = real_repo
    for idx, part in enumerate(rel.parts):
        cur = cur / part
        if cur.is_symlink():
            raise BootstrapError(f"Refusing to traverse or write through symlink: {rel_path}")
        if idx < len(rel.parts) - 1 and cur.exists() and not cur.is_dir():
            raise BootstrapError(f"Parent path is not a directory: {cur}")
    resolved = (real_repo / rel).resolve(strict=False)
    if resolved == real_repo or not resolved.is_relative_to(real_repo):
        raise BootstrapError(f"Resolved path escapes repository: {rel_path!r}")
    return real_repo / rel


def validate_worktree_root_syntax(raw_value: Any) -> str:
    """Syntactically validate worktree_root must be a relative path under .workflow/."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise BootstrapError("--worktree-root must be a non-empty relative path under '.workflow/'.")
    raw = raw_value.strip()
    if raw.startswith("~"):
        raise BootstrapError(
            f"Invalid --worktree-root {raw!r}: escaping to user home directory is forbidden. "
            f"Use a relative path under '.workflow/' such as '{DEFAULT_WORKTREE_ROOT}'."
        )
    raw_path = Path(raw)
    if raw_path.is_absolute():
        raise BootstrapError(
            f"Invalid --worktree-root {raw!r}: absolute paths are forbidden; "
            f"use a relative path under '.workflow/' such as '{DEFAULT_WORKTREE_ROOT}'."
        )
    parts = raw_path.parts
    if not parts or ".." in parts or parts[0] in {".", ""}:
        raise BootstrapError(
            f"Invalid --worktree-root {raw!r}: parent traversal outside repository is forbidden. "
            f"Use a relative path under '.workflow/' such as '{DEFAULT_WORKTREE_ROOT}'."
        )
    if len(parts) < 2 or parts[0].lower() != WORKFLOW_DIR_NAME:
        raise BootstrapError(
            f"Invalid --worktree-root {raw!r}: worktrees must live under '{WORKFLOW_DIR_NAME}/' "
            f"(for example '{DEFAULT_WORKTREE_ROOT}')."
        )
    if parts[1].lower() in RESERVED_WORKFLOW_SUBDIRS:
        raise BootstrapError(
            f"Invalid --worktree-root {raw!r}: cannot overlap '{WORKFLOW_DIR_NAME}/{parts[1].lower()}'."
        )
    return "/".join((WORKFLOW_DIR_NAME, *parts[1:]))


def validate_worktree_root(repo: Path, raw_value: Any) -> str:
    """Validate worktree_root syntactically and against the repository filesystem."""
    normalized = validate_worktree_root_syntax(raw_value)
    target = assert_safe_repo_path(repo, normalized)
    real_repo = repo.resolve()
    wf_real = (real_repo / WORKFLOW_DIR_NAME).resolve(strict=False)
    resolved = target.resolve(strict=False)
    if (
        resolved == real_repo
        or resolved == wf_real
        or not resolved.is_relative_to(real_repo)
        or not resolved.is_relative_to(wf_real)
    ):
        raise BootstrapError(
            f"Invalid --worktree-root {raw_value!r}: resolved path escapes '{WORKFLOW_DIR_NAME}/'."
        )
    rel_parts = resolved.relative_to(real_repo).parts
    if (
        len(rel_parts) < 2
        or rel_parts[0].lower() != WORKFLOW_DIR_NAME
        or rel_parts[1].lower() in RESERVED_WORKFLOW_SUBDIRS
    ):
        raise BootstrapError(
            f"Invalid --worktree-root {raw_value!r}: must stay under '{WORKFLOW_DIR_NAME}/' outside runtime/cache/tasks."
        )
    return normalized


def build_default_workflow_config(
    stacks: list[str],
    *,
    default_branch: str,
    main_policy: str,
    merge_strategy: str,
    workspace_mode: str,
    cache_threshold_mb: int,
    worktree_root: str,
) -> dict[str, Any]:
    always = [DEFAULT_RUNTIME_DIR]
    cache_targets: list[str] = [DEFAULT_CACHE_DIR]
    custom_commands: list[str] = []

    if stacks:
        for st in stacks:
            preset = STACK_PRESETS[st]
            always.extend(preset["always"])
            cache_targets.extend(preset["cache"])
            custom_commands.extend(preset["custom_commands"])
    else:
        always.extend(["coverage", "dist", "build"])

    return {
        "schema_version": 1,
        "default_branch": default_branch,
        "main_policy": main_policy,
        "merge_strategy": merge_strategy,
        "workspace_mode": workspace_mode,
        "worktree_root": worktree_root,
        "remote": "origin",
        "cleanup": {
            "always": dedupe_keep_order(always),
            "cache": {
                "mode": "threshold",
                "threshold_mb": cache_threshold_mb,
                "targets": dedupe_keep_order(cache_targets),
            },
            "custom_commands": dedupe_keep_order(custom_commands),
            "protected": [".env", ".env.*"],
        },
    }


def _scan_markdown(content: str) -> tuple[list[tuple[int, str]], int | None]:
    """Return ((active lines), trailing unclosed fence/comment start line index or None)."""
    lines = content.splitlines()
    active: list[tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_start: int | None = None
    in_comment = False
    comment_start: int | None = None

    for idx, line in enumerate(lines):
        if in_fence:
            stripped = line.lstrip()
            if re.match(r"^" + re.escape(fence_char) + r"{" + str(fence_len) + r",}\s*$", stripped):
                in_fence = False
                fence_start = None
            continue

        if not in_comment:
            fence_m = re.match(r"^\s*(`{3,}|~{3,})", line)
            if fence_m:
                in_fence = True
                fence_char = fence_m.group(1)[0]
                fence_len = len(fence_m.group(1))
                fence_start = idx
                continue

        # Strip single-line and multiline HTML comments while tracking comment state across lines.
        pos = 0
        chunks: list[str] = []
        while pos < len(line):
            if in_comment:
                end = line.find("-->", pos)
                if end == -1:
                    pos = len(line)
                else:
                    in_comment = False
                    comment_start = None
                    pos = end + 3
            else:
                start = line.find("<!--", pos)
                if start == -1:
                    chunks.append(line[pos:])
                    pos = len(line)
                else:
                    chunks.append(line[pos:start])
                    in_comment = True
                    comment_start = idx
                    pos = start + 4
        text = "".join(chunks)
        if text.strip():
            active.append((idx, text))

    unclosed_start = fence_start if in_fence else (comment_start if in_comment else None)
    return active, unclosed_start


def _active_markdown_lines(content: str) -> list[tuple[int, str]]:
    """Return (0-based line index, active text) skipping HTML comments and CommonMark code fences."""
    active, _ = _scan_markdown(content)
    return active


def _append_or_insert_before_unclosed(
    content: str,
    block_lines: list[str],
    verify_fn: Any,
) -> str:
    """Append block_lines at EOF; if swallowed by a trailing unclosed fence/comment, insert before it."""
    sep = "" if (not content or content.endswith("\n")) else "\n"
    candidate = content + f"{sep}\n" + "\n".join(block_lines) + "\n"
    if verify_fn(candidate):
        return candidate

    _, unclosed_start = _scan_markdown(content)
    lines = content.splitlines()
    if unclosed_start is not None:
        prefix = lines[:unclosed_start]
        suffix = lines[unclosed_start:]
        while prefix and prefix[-1].strip() == "":
            prefix.pop()
        merged = (prefix + [""] if prefix else []) + block_lines + [""] + suffix
        res = "\n".join(merged) + "\n"
        if verify_fn(res):
            return res

    # Fallback: prepend at top of file if no active trailing position exists.
    return "\n".join(block_lines + ([""] + lines if lines else [])) + "\n"


def _strip_non_active_markdown(content: str) -> str:
    """Remove HTML comments and fenced code blocks so inactive text does not satisfy rule checks."""
    return "\n".join(text for _, text in _active_markdown_lines(content))


def has_active_rule(content: str, rule_name: str) -> bool:
    """Return True if rule_name appears as an active rule entry in Markdown body."""
    active = _strip_non_active_markdown(content)
    pattern = re.compile(
        r"^\s*(?:[-*+]\s+)?(?:\*\*|__)?\s*" + re.escape(rule_name) + r"\s*(?:\*\*|__)?\s*[：:]"
    )
    return any(pattern.match(line) for line in active.splitlines())


def _nearest_existing_dir(path: Path) -> Path:
    cur = path
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return cur


def assert_writable_target(path: Path, *, is_dir: bool = False) -> None:
    """Fail pre-flight if a planned file or directory mutation cannot be written."""
    if path.exists():
        if is_dir:
            if not path.is_dir():
                raise BootstrapError(f"Expected directory at {path}, found a non-directory.")
            if not os.access(path, os.W_OK | os.X_OK):
                raise BootstrapError(f"Target directory is not writable: {path}")
        else:
            if not path.is_file():
                raise BootstrapError(f"Expected regular file at {path}, found a non-file.")
            if not os.access(path, os.W_OK):
                raise BootstrapError(f"Target file is not writable: {path}")
        return

    ancestor = _nearest_existing_dir(path.parent)
    if not ancestor.is_dir() or not os.access(ancestor, os.W_OK | os.X_OK):
        raise BootstrapError(f"Parent directory is not writable for planned path: {path}")


def plan_workflow_dirs(
    repo: Path,
    worktree_root_rel: str,
) -> tuple[dict[str, str], list[Path]]:
    statuses: dict[str, str] = {}
    to_create: list[Path] = []
    targets = dedupe_keep_order([DEFAULT_RUNTIME_DIR, DEFAULT_TASKS_DIR, DEFAULT_CACHE_DIR, worktree_root_rel])
    for rel in targets:
        d = assert_safe_repo_path(repo, rel)
        if d.exists():
            if not d.is_dir():
                raise BootstrapError(f"Expected directory at {rel}, found a non-directory.")
            statuses[f"{rel}/"] = "unchanged"
        else:
            statuses[f"{rel}/"] = "created"
            to_create.append(d)
    return statuses, to_create


def plan_docs_skeleton(
    repo: Path,
    *,
    project_name: str | None = None,
) -> tuple[dict[str, str], list[tuple[Path, bytes]]]:
    statuses: dict[str, str] = {}
    writes: list[tuple[Path, bytes]] = []
    docs_readme = assert_safe_repo_path(repo, "docs/README.md")
    rules_readme = assert_safe_repo_path(repo, "docs/rules/README.md")
    rules_dir = rules_readme.parent
    display_name = project_name or repo.name

    rules_has_content = rules_dir.is_dir() and any(rules_dir.iterdir())
    if rules_has_content:
        statuses["docs/rules/README.md"] = "unchanged"
    else:
        tmpl = (TEMPLATES_DIR / "docs" / "rules" / "README.md.tmpl").read_text(encoding="utf-8")
        writes.append((rules_readme, tmpl.format(project_name=display_name).encode("utf-8")))
        statuses["docs/rules/README.md"] = "created"

    if docs_readme.is_file():
        statuses["docs/README.md"] = "unchanged"
    else:
        tmpl = (TEMPLATES_DIR / "docs" / "README.md.tmpl").read_text(encoding="utf-8")
        rendered = tmpl.format(project_name=display_name)
        # If docs/rules/ already has custom rule files without a README.md, link the directory so the index has zero dead links.
        if rules_has_content and not rules_readme.is_file():
            rendered = rendered.replace("[`rules/`](rules/README.md)", "[`rules/`](rules/)")
        writes.append((docs_readme, rendered.encode("utf-8")))
        statuses["docs/README.md"] = "created"

    return statuses, writes


def plan_mise_toml(repo: Path, stacks: list[str]) -> tuple[str, tuple[Path, bytes] | None]:
    """Generate a thin mise.toml skeleton if absent (each task <= 2 lines); never overwrite existing mise.toml."""
    mise_path = assert_safe_repo_path(repo, "mise.toml")
    if mise_path.is_file():
        return "unchanged", None

    stack_cmds = {
        "go": ("test-all:go", "Run full Go test suite (explicit request only)", "go test ./..."),
        "rust": ("test-all:rust", "Run full Rust test suite (explicit request only)", "cargo test"),
        "node": ("test-all:node", "Run full Node test suite (explicit request only)", "npm test"),
        "python": (
            "test-all:python",
            "Run full Python test suite (explicit request only)",
            "python3 -B -m unittest discover -s tests -v",
        ),
        "swift": ("test-all:swift", "Run full Swift test suite (explicit request only)", "swift test"),
    }
    tool_hints = {
        "go": '# go = "1.24"',
        "rust": '# rust = "stable"',
        "node": '# node = "22"',
        "python": '# python = "3.12"',
    }

    lines = [
        "# Project toolchain & short task entrypoints (TOML 1.0; each task <= 2 lines; move longer scripts to scripts/).",
        "[tools]",
    ]
    hints = [tool_hints[s] for s in stacks if s in tool_hints]
    if hints:
        lines.extend(hints)
    else:
        lines.append('# Pin project tool versions here, e.g. go = "1.24" / node = "22" / python = "3.12"')
    lines.append("")

    if len(stacks) == 1 and stacks[0] in stack_cmds:
        _, desc, cmd = stack_cmds[stacks[0]]
        lines.extend(
            [
                "[tasks.test-all]",
                f'description = "{desc}"',
                f'run = "{cmd}"',
            ]
        )
    elif len(stacks) > 1:
        dep_names: list[str] = []
        for stack in stacks:
            if stack in stack_cmds:
                tname, desc, cmd = stack_cmds[stack]
                dep_names.append(tname)
                lines.extend(
                    [
                        f'[tasks."{tname}"]',
                        f'description = "{desc}"',
                        f'run = "{cmd}"',
                        "",
                    ]
                )
        deps_literal = ", ".join(f'"{d}"' for d in dep_names)
        lines.extend(
            [
                "[tasks.test-all]",
                'description = "Run all detected full test suites (explicit request only)"',
                f"depends = [{deps_literal}]",
            ]
        )
    else:
        lines.extend(
            [
                "[tasks.test-all]",
                'description = "Configure full regression entrypoint (explicit request only; put scripts > 2 lines in scripts/)"',
                'run = "echo \'Configure real checks in mise.toml or scripts/check.sh\' >&2 && exit 1"',
            ]
        )

    content = "\n".join(lines).rstrip("\n") + "\n"
    return "created", (mise_path, content.encode("utf-8"))


def plan_gitignore(repo: Path) -> tuple[str, tuple[Path, bytes] | None]:
    gitignore = assert_safe_repo_path(repo, ".gitignore")
    if gitignore.is_file():
        raw = gitignore.read_bytes()
        nl = "\r\n" if b"\r\n" in raw else "\n"
        content = raw.decode("utf-8").replace("\r\n", "\n")
        lines = [ln.strip() for ln in content.splitlines()]
        if any(ln in {".workflow", ".workflow/", "/.workflow", "/.workflow/"} for ln in lines):
            return "unchanged", None
        sep = "" if (not content or content.endswith("\n")) else "\n"
        addition = f"{sep}\n# dev-workflow local runtime, cache & worktrees\n.workflow/\n"
        updated = (content + addition).replace("\n", nl).encode("utf-8")
        return "updated", (gitignore, updated)
    content = "# dev-workflow local runtime, cache & worktrees\n.workflow/\n"
    return "created", (gitignore, content.encode("utf-8"))


def _resolve_verify_rel_path(repo: Path) -> str:
    if (repo / "docs" / "agents" / "verify.md").is_file():
        return "docs/agents/verify.md"
    if (repo / ".agents" / "verify.md").is_file():
        return ".agents/verify.md"
    return "docs/agents/verify.md"


def _insert_missing_pointers(content: str, repo: Path) -> tuple[str, bool]:
    active = _strip_non_active_markdown(content)
    missing_ptrs: list[str] = []
    if "docs/README.md" not in active:
        missing_ptrs.append("- 文档索引与不可机检规范：`docs/README.md`、`docs/rules/`")
    if "verify.md" not in active:
        verify_target = _resolve_verify_rel_path(repo)
        missing_ptrs.append(f"- 冷启动验证手册：`{verify_target}`")
    if not missing_ptrs:
        return content, False

    lines = content.splitlines()
    anchor_idx: int | None = None
    for idx, active_text in _active_markdown_lines(content):
        if AGENTS_POINTER_MARKER in active_text:
            anchor_idx = idx
            break
    if anchor_idx is not None:
        after_lines = lines[: anchor_idx + 1] + missing_ptrs + lines[anchor_idx + 1 :]
        candidate = "\n".join(after_lines) + "\n"
        active_after = _strip_non_active_markdown(candidate)
        if "docs/README.md" in active_after and "verify.md" in active_after:
            return candidate, True
        before_lines = lines[:anchor_idx] + missing_ptrs + lines[anchor_idx:]
        return "\n".join(before_lines) + "\n", True

    sep = "" if (not content or content.endswith("\n")) else "\n"
    return content + sep + "\n".join(missing_ptrs) + "\n", True


def _append_missing_permanent_rules(content: str) -> tuple[str, bool]:
    missing = [line for name, line in PERMANENT_AGENTS_RULES if not has_active_rule(content, name)]
    if not missing:
        return content, False

    lines = content.splitlines()
    active_lines = _active_markdown_lines(content)
    section_idx: int | None = None
    for idx, active_text in active_lines:
        if active_text.strip() in {"## 仓库约定", "## Workflow"}:
            section_idx = idx
            break

    if section_idx is not None:
        insert_at = len(lines)
        for idx, active_text in active_lines:
            if idx > section_idx and active_text.lstrip().startswith("## "):
                insert_at = idx
                break
        while insert_at > section_idx + 1 and lines[insert_at - 1].strip() == "":
            insert_at -= 1
        updated_lines = lines[:insert_at] + missing + lines[insert_at:]
        candidate = "\n".join(updated_lines) + "\n"
        if all(has_active_rule(candidate, name) for name, _ in PERMANENT_AGENTS_RULES):
            return candidate, True
        fallback_lines = lines[: section_idx + 1] + [""] + missing + lines[section_idx + 1 :]
        return "\n".join(fallback_lines) + "\n", True

    updated = _append_or_insert_before_unclosed(
        content,
        ["## 仓库约定", "", *missing],
        lambda txt: all(has_active_rule(txt, name) for name, _ in PERMANENT_AGENTS_RULES),
    )
    return updated, True


def plan_agents_md(
    repo: Path,
    *,
    project_name: str | None = None,
) -> tuple[str, tuple[Path, bytes] | None, list[str]]:
    agents_md = assert_safe_repo_path(repo, "AGENTS.md")
    tmpl = (TEMPLATES_DIR / "AGENTS.md.tmpl").read_text(encoding="utf-8")
    warnings: list[str] = []
    verify_target = _resolve_verify_rel_path(repo)
    display_name = project_name or repo.name

    if not agents_md.is_file():
        rendered = tmpl.format(project_name=display_name)
        if verify_target != "docs/agents/verify.md":
            rendered = rendered.replace("`docs/agents/verify.md`", f"`{verify_target}`")
        return "created", (agents_md, rendered.encode("utf-8")), warnings

    raw = agents_md.read_bytes()
    nl = "\r\n" if b"\r\n" in raw else "\n"
    existing = raw.decode("utf-8").replace("\r\n", "\n")
    active = _strip_non_active_markdown(existing)

    if AGENTS_POINTER_MARKER in active:
        migrated = existing
        migrated = migrated.replace(
            "- 临时运行产物统一写入 `.runtime/`（已忽略，合并收尾时自动清理）",
            "- 本地易失运行态（临时产物/缓存/隔离 worktree）：`.workflow/`（不进 Git，禁止逃逸到技能目录或用户根目录）",
        )
        migrated = migrated.replace(
            "（临时产物写入 `.runtime/`）",
            "（临时产物、缓存与隔离 worktree 统一写入 `.workflow/`）",
        )
        if not (repo / ".agents" / "verify.md").is_file():
            migrated = migrated.replace(
                "- 冷启动验证手册：`.agents/verify.md`",
                "- 文档索引与不可机检规范：`docs/README.md`、`docs/rules/`\n- 冷启动验证手册：`docs/agents/verify.md`"
                if "docs/README.md" not in _strip_non_active_markdown(migrated)
                else "- 冷启动验证手册：`docs/agents/verify.md`",
            )
            migrated = migrated.replace(
                "锁契约并执行 `.agents/verify.md`。",
                "锁契约并执行 `docs/agents/verify.md`。",
            )
        legacy_changed = migrated != existing
        with_ptrs, ptrs_added = _insert_missing_pointers(migrated, repo)
        updated, rules_added = _append_missing_permanent_rules(with_ptrs)
        line_count = len(updated.splitlines())
        if line_count > MAX_AGENTS_MD_LINES:
            warnings.append(
                f"AGENTS.md has {line_count} lines (recommended <= {MAX_AGENTS_MD_LINES}); "
                "prune machine-checkable rules into linters/tests."
            )
        if not legacy_changed and not ptrs_added and not rules_added:
            return "unchanged", None, warnings
        status = "migrated" if legacy_changed else "appended-rules"
        return status, (agents_md, updated.replace("\n", nl).encode("utf-8")), warnings

    missing_rules = [line for name, line in PERMANENT_AGENTS_RULES if not has_active_rule(existing, name)]
    snippet_lines = [
        "## Workflow",
        "",
        "- 工作流配置：`.agents/workflow.json`（临时产物、缓存与隔离 worktree 统一写入 `.workflow/`）",
        "- 文档索引与不可机检规范：`docs/README.md`、`docs/rules/`",
        f"- 冷启动验证手册：`{verify_target}`",
        *missing_rules,
    ]
    updated = _append_or_insert_before_unclosed(
        existing,
        snippet_lines,
        lambda txt: AGENTS_POINTER_MARKER in _strip_non_active_markdown(txt)
        and all(has_active_rule(txt, name) for name, _ in PERMANENT_AGENTS_RULES),
    )
    line_count = len(updated.splitlines())
    if line_count > MAX_AGENTS_MD_LINES:
        warnings.append(
            f"AGENTS.md has {line_count} lines (recommended <= {MAX_AGENTS_MD_LINES}); "
            "prune machine-checkable rules into linters/tests."
        )
    return "appended-pointer", (agents_md, updated.replace("\n", nl).encode("utf-8")), warnings


def plan_workflow_json(
    repo: Path,
    stacks: list[str],
    args: argparse.Namespace,
    default_branch: str,
) -> tuple[str, dict[str, Any]]:
    cfg_path = assert_safe_repo_path(repo, ".agents/workflow.json")

    if cfg_path.is_file():
        try:
            existing = json.loads(cfg_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise BootstrapError(f"Existing {cfg_path} contains invalid JSON: {exc}") from exc
        if not isinstance(existing, dict):
            raise BootstrapError(f"Existing {cfg_path} is not a JSON object.")

        updated: dict[str, Any] = json.loads(json.dumps(existing))
        changed = False
        migrated_legacy = False
        old_wt = updated.get("worktree_root")
        explicit_updates = {
            "main_policy": args.main_policy if args.main_policy_set else None,
            "default_branch": args.default_branch,
            "merge_strategy": args.merge_strategy if args.merge_strategy_set else None,
            "workspace_mode": args.workspace_mode if args.workspace_mode_set else None,
            "worktree_root": args.worktree_root if args.worktree_root_set else None,
        }
        for key, val in explicit_updates.items():
            if val is not None and updated.get(key) != val:
                updated[key] = val
                changed = True
                if key == "worktree_root" and isinstance(old_wt, str) and not old_wt.strip().lower().startswith(f"{WORKFLOW_DIR_NAME}/"):
                    migrated_legacy = True

        if "cleanup" in updated and not isinstance(updated["cleanup"], dict):
            raise BootstrapError("Invalid workflow.json: 'cleanup' must be an object.")
        cleanup = updated.get("cleanup")
        if isinstance(cleanup, dict):
            if "always" in cleanup:
                _validate_str_list(cleanup["always"], "cleanup.always")
            always = cleanup.get("always")
            if isinstance(always, list) and ".runtime" in always:
                cleanup["always"] = dedupe_keep_order(
                    [DEFAULT_RUNTIME_DIR if item == ".runtime" else item for item in always]
                )
                changed = True
                migrated_legacy = True
            if "cache" in cleanup and not isinstance(cleanup["cache"], dict):
                raise BootstrapError("Invalid workflow.json: 'cleanup.cache' must be an object.")
            if migrated_legacy:
                cache = cleanup.setdefault("cache", {})
                if "targets" in cache:
                    _validate_str_list(cache["targets"], "cleanup.cache.targets")
                targets = cache.get("targets") if "targets" in cache else []
                if DEFAULT_CACHE_DIR not in targets:
                    cache["targets"] = dedupe_keep_order([DEFAULT_CACHE_DIR, *targets])
                    changed = True

        if args.cache_threshold_mb_set:
            cleanup_obj = updated.setdefault("cleanup", {})
            if not isinstance(cleanup_obj, dict):
                raise BootstrapError("Invalid workflow.json: 'cleanup' must be an object.")
            cache_obj = cleanup_obj.setdefault("cache", {})
            if not isinstance(cache_obj, dict):
                raise BootstrapError("Invalid workflow.json: 'cleanup.cache' must be an object.")
            if cache_obj.get("threshold_mb") != args.cache_threshold_mb:
                cache_obj["threshold_mb"] = args.cache_threshold_mb
                changed = True

        return ("updated" if changed else "unchanged"), updated

    cfg = build_default_workflow_config(
        stacks,
        default_branch=default_branch,
        main_policy=args.main_policy,
        merge_strategy=args.merge_strategy,
        workspace_mode=args.workspace_mode,
        cache_threshold_mb=args.cache_threshold_mb,
        worktree_root=args.worktree_root,
    )
    return "created", cfg


def write_workflow_json(
    repo: Path,
    status: str,
    cfg: dict[str, Any],
    *,
    dry_run: bool,
) -> str:
    if status == "unchanged" or dry_run:
        return status
    cfg_path = assert_safe_repo_path(repo, ".agents/workflow.json")
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return status


def _read_effective_git_config(repo: Path, key: str, *, is_git: bool) -> str | None:
    """Read effective git config value preserving leading/trailing spaces; isolate non-git dirs from parent repos."""
    cwd = repo if repo.is_dir() else _nearest_existing_dir(repo.parent)
    env = os.environ.copy()
    if not is_git:
        env["GIT_DIR"] = os.devnull
    proc = subprocess.run(
        ["git", "config", "--get", "--null", key],
        cwd=str(cwd),
        capture_output=True,
        env=env,
    )
    if proc.returncode != 0:
        return None
    raw = proc.stdout
    if raw.endswith(b"\0"):
        raw = raw[:-1]
    return os.fsdecode(raw)


def _find_active_hooks_in_dir(hooks_dir: Path) -> list[str]:
    if not hooks_dir.is_dir():
        return []
    return [
        entry.name
        for entry in sorted(hooks_dir.iterdir())
        if not entry.name.endswith(".sample")
        and (entry.is_file() or entry.is_symlink())
        and os.access(entry, os.X_OK)
    ]


def _resolve_git_init_template_dir(repo: Path) -> Path | None:
    raw = os.environ.get("GIT_TEMPLATE_DIR")
    if not raw:
        raw = _read_effective_git_config(repo, "init.templateDir", is_git=False)
    if not raw:
        return None
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        p = (repo / p).resolve(strict=False)
    return p


def _hooks_path_is_managed_githooks(repo: Path, raw_hooks_path: str) -> bool:
    if not raw_hooks_path:
        return False
    if raw_hooks_path in {".githooks", "./.githooks", ".githooks/", "./.githooks/"}:
        return True
    p = Path(os.path.expanduser(raw_hooks_path))
    resolved = p.resolve(strict=False) if p.is_absolute() else (repo / p).resolve(strict=False)
    return resolved == (repo / ".githooks").resolve(strict=False)


def _plan_hooks_path_change(
    repo: Path,
    *,
    force_hooks: bool,
    is_git: bool,
) -> tuple[str, bool]:
    """Validate existing/inherited core.hooksPath and active default/template hooks before takeover."""
    cur_hooks_path = _read_effective_git_config(repo, "core.hooksPath", is_git=is_git)
    if cur_hooks_path:
        if _hooks_path_is_managed_githooks(repo, cur_hooks_path):
            if cur_hooks_path == ".githooks" and is_git:
                return "unchanged", False
            return "configured (.githooks)", True
        if not force_hooks:
            raise BootstrapError(
                f"Refusing to overwrite existing core.hooksPath ({cur_hooks_path!r}). "
                "Migrate existing hooks into .githooks/ or re-run with --force-hooks to take over."
            )
        return f"overwritten (.githooks, was {cur_hooks_path})", True

    if is_git:
        default_hooks_dir = resolve_git_common_dir(repo) / "hooks"
        active_default_hooks = _find_active_hooks_in_dir(default_hooks_dir)
        if active_default_hooks and not force_hooks:
            raise BootstrapError(
                f"Refusing to disable active Git hook(s) in {default_hooks_dir}: "
                f"{', '.join(active_default_hooks)}. "
                "Migrate them into .githooks/ or re-run with --force-hooks to take over."
            )
    else:
        tmpl_dir = _resolve_git_init_template_dir(repo)
        if tmpl_dir is not None:
            tmpl_hooks_dir = tmpl_dir / "hooks"
            active_tmpl_hooks = _find_active_hooks_in_dir(tmpl_hooks_dir)
            if active_tmpl_hooks and not force_hooks:
                raise BootstrapError(
                    f"Refusing to disable active Git init template hook(s) in {tmpl_hooks_dir}: "
                    f"{', '.join(active_tmpl_hooks)}. "
                    "Migrate them into .githooks/ or re-run with --force-hooks to take over."
                )

    return "configured (.githooks)", True


def _is_unmodified_managed_hook(name: str, current_bytes: bytes, desired_bytes: bytes) -> bool:
    """Return True only if current_bytes matches a known official dev-workflow hook release SHA-256."""
    actual = hashlib.sha256(current_bytes).hexdigest()
    allowed = KNOWN_OFFICIAL_HOOK_SHA256.get(name, frozenset()) | {
        hashlib.sha256(desired_bytes).hexdigest()
    }
    return actual in allowed


def plan_hooks(
    repo: Path,
    *,
    force_hooks: bool,
    is_git: bool,
) -> tuple[dict[str, str], list[tuple[Path, bytes]], list[Path], bool]:
    """Validate and plan all hook writes and git config changes before touching disk."""
    statuses: dict[str, str] = {}
    writes: list[tuple[Path, bytes]] = []
    chmod_only: list[Path] = []

    for name in HOOK_NAMES:
        src = TEMPLATES_DIR / "hooks" / name
        dst = assert_safe_repo_path(repo, f".githooks/{name}")
        desired_bytes = src.read_bytes()
        if dst.is_file():
            current_bytes = dst.read_bytes()
            if current_bytes == desired_bytes:
                if not os.access(dst, os.X_OK):
                    chmod_only.append(dst)
                statuses[name] = "unchanged"
                continue
            if not _is_unmodified_managed_hook(name, current_bytes, desired_bytes) and not force_hooks:
                current_text = current_bytes.decode("utf-8", errors="replace")
                if MANAGED_HOOK_MARKER in current_text:
                    raise BootstrapError(
                        f"Refusing to overwrite locally modified managed hook {dst}. "
                        "Preserve your custom checks or re-run with --force-hooks if intended."
                    )
                raise BootstrapError(
                    f"Refusing to overwrite custom hook {dst}. Re-run with --force-hooks if intended."
                )
            writes.append((dst, desired_bytes))
            statuses[name] = "updated"
        else:
            writes.append((dst, desired_bytes))
            statuses[name] = "created"

    hooks_path_status, set_hooks_path = _plan_hooks_path_change(
        repo, force_hooks=force_hooks, is_git=is_git
    )
    statuses["core.hooksPath"] = hooks_path_status
    return statuses, writes, chmod_only, set_hooks_path


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="bootstrap.py",
        description="Idempotently initialize dev-workflow config, hooks, and minimal AGENTS.md.",
    )
    parser.add_argument("repo", nargs="?", default=".", help="Target repository directory.")
    parser.add_argument("--main-policy", choices=["local", "pr"], default=None)
    parser.add_argument("--default-branch", default=None)
    parser.add_argument("--merge-strategy", choices=["squash", "rebase-ff"], default=None)
    parser.add_argument("--workspace-mode", choices=["auto", "branch", "worktree"], default=None)
    parser.add_argument("--worktree-root", default=None)
    parser.add_argument("--cache-threshold-mb", type=int, default=None)
    parser.add_argument("--init-git", action="store_true", help="Run git init if repo is not yet a git repository.")
    parser.add_argument(
        "--force-hooks",
        action="store_true",
        help="Overwrite unmanaged hooks in .githooks/ and take over existing core.hooksPath or .git/hooks/*.",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    args.main_policy_set = args.main_policy is not None
    args.merge_strategy_set = args.merge_strategy is not None
    args.workspace_mode_set = args.workspace_mode is not None
    args.worktree_root_set = args.worktree_root is not None
    args.cache_threshold_mb_set = args.cache_threshold_mb is not None

    args.main_policy = args.main_policy or "local"
    args.merge_strategy = args.merge_strategy or "squash"
    args.workspace_mode = args.workspace_mode or "auto"
    args.worktree_root = DEFAULT_WORKTREE_ROOT if args.worktree_root is None else args.worktree_root
    args.cache_threshold_mb = 2048 if args.cache_threshold_mb is None else args.cache_threshold_mb
    if args.cache_threshold_mb < 0:
        raise BootstrapError("--cache-threshold-mb must be >= 0.")
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
        args.worktree_root = validate_worktree_root_syntax(args.worktree_root)
        repo = Path(args.repo).expanduser().resolve()
        repo_existed = repo.exists()
        if not repo_existed and not args.init_git:
            raise BootstrapError(f"Target path does not exist: {repo}")

        has_local_git = repo_existed and (repo / ".git").exists()
        is_git = has_local_git or (
            repo_existed
            and not args.init_git
            and run_git(repo, "rev-parse", "--is-inside-work-tree", check=False).returncode == 0
        )
        if not is_git and not args.init_git:
            raise BootstrapError(
                f"{repo} is not a Git repository. Pass --init-git to initialize it."
            )
        if is_git and not has_local_git:
            top_proc = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=str(repo),
                capture_output=True,
            )
            if top_proc.returncode != 0:
                raise BootstrapError("git rev-parse --show-toplevel failed.")
            top = os.fsdecode(top_proc.stdout.rstrip(b"\r\n"))
            repo = Path(top).resolve()

        # Pre-flight validation BEFORE any filesystem or git mutation.
        if args.default_branch is not None:
            default_branch = args.default_branch
        else:
            default_branch = "main" if not is_git else detect_default_branch(repo, None)
        if (
            not default_branch
            or default_branch.startswith("-")
            or default_branch in {"HEAD", "@"}
            or subprocess.run(
                ["git", "check-ref-format", f"refs/heads/{default_branch}"],
                cwd=str(repo if repo.is_dir() else _nearest_existing_dir(repo.parent)),
                capture_output=True,
            ).returncode
            != 0
        ):
            raise BootstrapError(f"Invalid --default-branch name: {default_branch!r}")
        stacks = detect_stacks(repo) if repo_existed else []
        wf_status = "created"
        wf_cfg: dict[str, Any] = {}
        effective_wt_root = args.worktree_root
        warnings: list[str] = []

        planned_dirs_to_create: list[Path] = []
        planned_file_writes: list[tuple[Path, bytes]] = []
        planned_hook_writes: list[tuple[Path, bytes]] = []
        planned_hook_chmods: list[Path] = []
        set_hooks_path = False

        if repo_existed:
            if is_git:
                assert_in_repo_git_dir(repo)
            args.worktree_root = validate_worktree_root(repo, args.worktree_root)
            wf_status, wf_cfg = plan_workflow_json(repo, stacks, args, default_branch)
            validate_workflow_config(wf_cfg, repo=repo)
            wt_raw = wf_cfg["worktree_root"] if "worktree_root" in wf_cfg else DEFAULT_WORKTREE_ROOT
            effective_wt_root = validate_worktree_root(repo, wt_raw)
            planned_dirs = (
                ".agents",
                ".githooks",
                "docs",
                "docs/rules",
                DEFAULT_RUNTIME_DIR,
                DEFAULT_TASKS_DIR,
                DEFAULT_CACHE_DIR,
                effective_wt_root,
            )
            planned_files = (
                ".agents/workflow.json",
                ".gitignore",
                "AGENTS.md",
                "mise.toml",
                "docs/README.md",
                "docs/rules/README.md",
                *(f".githooks/{name}" for name in HOOK_NAMES),
            )
            for rel_dir in planned_dirs:
                p = assert_safe_repo_path(repo, rel_dir)
                if p.exists() and not p.is_dir():
                    raise BootstrapError(f"Expected directory at {rel_dir}, found a non-directory.")
            for rel_file in planned_files:
                p = assert_safe_repo_path(repo, rel_file)
                if p.exists() and not p.is_file():
                    raise BootstrapError(f"Expected regular file at {rel_file}, found a non-file.")

            if wf_status != "unchanged":
                cfg_path = assert_safe_repo_path(repo, ".agents/workflow.json")
                planned_file_writes.append(
                    (cfg_path, (json.dumps(wf_cfg, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
                )
            wf_dirs_status, planned_dirs_to_create = plan_workflow_dirs(repo, effective_wt_root)
            docs_status, doc_writes = plan_docs_skeleton(repo)
            planned_file_writes.extend(doc_writes)
            mise_status, mise_write = plan_mise_toml(repo, stacks)
            if mise_write is not None:
                planned_file_writes.append(mise_write)
            gi_status, gi_write = plan_gitignore(repo)
            if gi_write is not None:
                planned_file_writes.append(gi_write)
            ag_status, ag_write, ag_warnings = plan_agents_md(repo)
            warnings.extend(ag_warnings)
            if ag_write is not None:
                planned_file_writes.append(ag_write)
            hooks_status, planned_hook_writes, planned_hook_chmods, set_hooks_path = plan_hooks(
                repo, force_hooks=args.force_hooks, is_git=is_git
            )

            # Pre-flight writability check on EVERY planned mutation BEFORE writing a single byte.
            for d in planned_dirs_to_create:
                assert_writable_target(d, is_dir=True)
            for target_path, _ in planned_file_writes + planned_hook_writes:
                assert_writable_target(target_path, is_dir=False)
            for target_path in planned_hook_chmods:
                assert_writable_target(target_path, is_dir=False)
            if not is_git:
                assert_writable_target(repo, is_dir=True)
            elif set_hooks_path:
                git_common = resolve_git_common_dir(repo)
                assert_writable_target(git_common, is_dir=True)
                git_cfg = git_common / "config"
                if git_cfg.exists():
                    assert_writable_target(git_cfg, is_dir=False)
                git_cfg_lock = git_common / "config.lock"
                if git_cfg_lock.exists() or git_cfg_lock.is_symlink():
                    raise BootstrapError(
                        f"Git config lock file exists ({git_cfg_lock}); wait for other git processes or remove stale lock before running bootstrap."
                    )
        else:
            assert_writable_target(repo, is_dir=True)
            hooks_path_status, set_hooks_path = _plan_hooks_path_change(
                repo, force_hooks=args.force_hooks, is_git=False
            )
            wf_cfg = build_default_workflow_config(
                stacks,
                default_branch=default_branch,
                main_policy=args.main_policy,
                merge_strategy=args.merge_strategy,
                workspace_mode=args.workspace_mode,
                cache_threshold_mb=args.cache_threshold_mb,
                worktree_root=args.worktree_root,
            )
            wf_dirs_status = {
                f"{rel}/": "created"
                for rel in dedupe_keep_order(
                    [DEFAULT_RUNTIME_DIR, DEFAULT_TASKS_DIR, DEFAULT_CACHE_DIR, effective_wt_root]
                )
            }
            docs_status = {"docs/README.md": "created", "docs/rules/README.md": "created"}
            mise_status = "created"
            gi_status = "created"
            ag_status = "created"
            hooks_status = {name: "created" for name in HOOK_NAMES}
            hooks_status["core.hooksPath"] = hooks_path_status

        # Commit mutations only after all pre-flight checks succeed.
        git_init_status = "existing"
        if not repo_existed:
            init_branch = default_branch
            if not args.dry_run:
                # Stage the entire new repository inside a sibling temporary directory, then atomically rename into place.
                created_ancestors: list[Path] = []
                stage_dir: Path | None = None
                try:
                    cur_anc = repo.parent
                    missing_ancs: list[Path] = []
                    while not cur_anc.exists() and cur_anc != cur_anc.parent:
                        missing_ancs.append(cur_anc)
                        cur_anc = cur_anc.parent
                    for anc in reversed(missing_ancs):
                        anc.mkdir()
                        created_ancestors.append(anc)
                    stage_dir = Path(tempfile.mkdtemp(prefix=".bs-stage-", dir=str(repo.parent)))
                    run_git(stage_dir, "init", "-b", init_branch)
                    wf_status = write_workflow_json(stage_dir, wf_status, wf_cfg, dry_run=False)
                    wf_dirs_status, planned_dirs_to_create = plan_workflow_dirs(stage_dir, effective_wt_root)
                    docs_status, doc_writes = plan_docs_skeleton(stage_dir, project_name=repo.name)
                    mise_status, mise_write = plan_mise_toml(stage_dir, stacks)
                    gi_status, gi_write = plan_gitignore(stage_dir)
                    ag_status, ag_write, ag_warnings = plan_agents_md(stage_dir, project_name=repo.name)
                    warnings.extend(ag_warnings)
                    stage_file_writes = list(doc_writes)
                    if mise_write is not None:
                        stage_file_writes.append(mise_write)
                    if gi_write is not None:
                        stage_file_writes.append(gi_write)
                    if ag_write is not None:
                        stage_file_writes.append(ag_write)
                    hooks_status, stage_hook_writes, stage_hook_chmods, stage_set_hooks = plan_hooks(
                        stage_dir, force_hooks=args.force_hooks, is_git=False
                    )
                    for d in planned_dirs_to_create:
                        d.mkdir(parents=True, exist_ok=True)
                    for target_path, content_bytes in stage_file_writes:
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        target_path.write_bytes(content_bytes)
                    for target_path, content_bytes in stage_hook_writes:
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        target_path.write_bytes(content_bytes)
                        target_path.chmod(0o755)
                    for target_path in stage_hook_chmods:
                        target_path.chmod(
                            target_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
                        )
                    if stage_set_hooks:
                        run_git(stage_dir, "config", "core.hooksPath", ".githooks")
                    # Restore standard umask-derived directory mode before publishing (mkdtemp uses 0700).
                    cur_umask = os.umask(0o022)
                    os.umask(cur_umask)
                    stage_dir.chmod(0o777 & ~cur_umask)
                    os.rename(stage_dir, repo)
                except Exception:
                    if stage_dir is not None:
                        shutil.rmtree(stage_dir, ignore_errors=True)
                    for anc in reversed(created_ancestors):
                        try:
                            anc.rmdir()
                        except OSError:
                            break
                    raise
            else:
                hooks_status = {name: "dry-run" for name in HOOK_NAMES}
            git_init_status = f"initialized ({init_branch})"
        else:
            if not is_git:
                init_branch = default_branch
                if not args.dry_run:
                    run_git(repo, "init", "-b", init_branch)
                git_init_status = f"initialized ({init_branch})"

            if not args.dry_run:
                for d in planned_dirs_to_create:
                    d.mkdir(parents=True, exist_ok=True)
                for target_path, content_bytes in planned_file_writes:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    target_path.write_bytes(content_bytes)
                for target_path, content_bytes in planned_hook_writes:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    target_path.write_bytes(content_bytes)
                    target_path.chmod(0o755)
                for target_path in planned_hook_chmods:
                    target_path.chmod(target_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                if set_hooks_path:
                    run_git(repo, "config", "core.hooksPath", ".githooks")
            elif not is_git:
                hooks_status = {name: "dry-run" for name in HOOK_NAMES}

        effective_policy = wf_cfg.get("main_policy") or args.main_policy
        effective_default = wf_cfg.get("default_branch") or default_branch
        has_head = False
        if repo.is_dir() and (repo / ".git").exists():
            has_head = run_git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode == 0
        next_steps: list[str] = []
        if not has_head:
            next_steps.append(
                f"Create the initial commit on '{effective_default}' (git add -A && git commit -m 'chore: bootstrap dev-workflow') before running workflow.py start."
            )
            if effective_policy == "pr":
                next_steps.append(
                    f"For main_policy=pr, publish '{effective_default}' once (ALLOW_MAIN_PUSH=1 git push -u origin {effective_default}) before opening PRs."
                )
        verify_rel = _resolve_verify_rel_path(repo) if repo.is_dir() else "docs/agents/verify.md"
        verify_exists = repo.is_dir() and (repo / verify_rel).is_file()
        verify_action = "review existing" if verify_exists else "generate"
        next_steps.extend(
            [
                f"Run z-verify (Branch C) to {verify_action} {verify_rel}. "
                "Record targeted filter commands for affected modules and their dependents; "
                "keep full regression explicit-request only.",
                "If repo contains high-risk domains, run z-inv to create docs/agents/invariants.md.",
                "Run python3 -B workflow.py doctor --strict to confirm all guardrails and verify.md are green.",
            ]
        )

        payload = {
            "ok": True,
            "dry_run": args.dry_run,
            "repo": str(repo),
            "git": git_init_status,
            "detected_stacks": stacks,
            "main_policy": effective_policy,
            "default_branch": effective_default,
            "worktree_root": effective_wt_root,
            "files": {
                ".agents/workflow.json": wf_status,
                ".gitignore": gi_status,
                "AGENTS.md": ag_status,
                "mise.toml": mise_status,
                **docs_status,
            },
            "directories": wf_dirs_status,
            "hooks": hooks_status,
            "warnings": warnings,
            "next_steps": next_steps,
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for k, v in payload.items():
                print(f"{k}: {json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v}")
        return 0
    except BootstrapError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
