#!/usr/bin/env python3
"""Deterministic Git branch/worktree lifecycle & safe artifact cleanup CLI."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import datetime
import fnmatch
import importlib
import json
import math
import os
import re
import shutil
import subprocess
import time
import unicodedata
from pathlib import Path
from typing import Any, Iterator

MAX_MISE_TASK_LINES = 2
MAX_AGENTS_MD_LINES = 20
ROOT_DEPLOY_EXACT_NAMES = {
    "dockerfile",
    "containerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
}
ROOT_DEPLOY_GLOBS = (
    "dockerfile*",
    "*.dockerfile",
    "containerfile*",
    "docker-compose*",
    "compose.*.yml",
    "compose.*.yaml",
    "compose-*.yml",
    "compose-*.yaml",
)
MISE_TASK_NON_SUBTASK_DICT_KEYS = {"env", "tools"}
MISE_TASK_META_KEYS = {
    "run",
    "run_windows",
    "description",
    "file",
    "depends",
    "depends_post",
    "wait_for",
    "alias",
    "env",
    "dir",
    "sources",
    "outputs",
    "tools",
    "quiet",
    "silent",
    "raw",
    "hide",
    "usage",
    "shell",
    "confirm",
}

WORKFLOW_DIR_NAME = ".workflow"
DEFAULT_WORKTREE_ROOT = ".workflow/worktrees"
DEFAULT_RUNTIME_DIR = ".workflow/runtime"
DEFAULT_CACHE_DIR = ".workflow/cache"
DEFAULT_TASKS_DIR = ".workflow/tasks"
PRESERVED_EMPTY_DIRS = {DEFAULT_RUNTIME_DIR, DEFAULT_CACHE_DIR, DEFAULT_TASKS_DIR}

DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": 1,
    "default_branch": "main",
    "main_policy": "local",
    "merge_strategy": "squash",
    "workspace_mode": "auto",
    "worktree_root": DEFAULT_WORKTREE_ROOT,
    "remote": "origin",
    "cleanup": {
        "always": [DEFAULT_RUNTIME_DIR, "coverage", ".pytest_cache", "dist", "build"],
        "cache": {
            "mode": "threshold",
            "threshold_mb": 2048,
            "targets": [DEFAULT_CACHE_DIR],
        },
        "custom_commands": [],
        "protected": [".env", ".env.*"],
    },
}

VALID_MAIN_POLICIES = {"local", "pr"}
VALID_MERGE_STRATEGIES = {"squash", "rebase-ff"}
VALID_WORKSPACE_MODES = {"auto", "branch", "worktree"}
VALID_CACHE_MODES = {"threshold", "always", "manual"}

HARD_PROTECTED_NAMES = {".git", ".agents", ".githooks", "agents.md", "claude.md"}
HARD_PROTECTED_GLOBS = (".env", ".env.*")
HARD_PROTECTED_EXACT_PATHS = {WORKFLOW_DIR_NAME}
HARD_PROTECTED_SUBTREES = {DEFAULT_WORKTREE_ROOT, DEFAULT_TASKS_DIR}
RESERVED_WORKFLOW_SUBDIRS = {"runtime", "cache", "tasks"}
LARGE_FILE_WARN_BYTES = 5 * 1024 * 1024

_TASK_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_TASK_FILE_RE = re.compile(r"^(\d{2,4})-([a-z0-9][a-z0-9-]{0,63})\.md$")
_TASK_ID_RE = re.compile(r"^\d{1,4}$")
_TASK_META_RE = re.compile(r"^(\s*[-*+]\s+\*\*([^*:]+?):\*\*)([ \t]*)(.*?)\s*$")
_TASK_CHECKBOX_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+\[)([ xX])(\]\s+)(.*)$")
_TASK_VALID_SLICE_TYPES = {"vertical", "prefactor", "expand", "migrate", "contract", "research"}
_TASK_REQUIRED_SPEC_SECTIONS = (
    "Problem Statement",
    "Solution",
    "Implementation Decisions",
    "Invariants & Test Seams",
    "Acceptance Criteria",
    "Out of Scope",
)
_TASK_REQUIRED_CARD_SECTIONS = ("What to Build", "Acceptance Criteria")


class WorkflowError(RuntimeError):
    """Expected operational or guardrail violation."""


def run_cmd(
    args: list[str],
    cwd: Path,
    *,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        args,
        cwd=str(cwd),
        text=True,
        capture_output=True,
        env=merged_env,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise WorkflowError(f"Command failed ({' '.join(args)}): {detail}")
    return proc


def git(
    repo: Path,
    *args: str,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return run_cmd(["git", *args], cwd=repo, check=check, env=env)


def git_raw(
    repo: Path,
    *args: str,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        env=merged_env,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        raise WorkflowError(f"Command failed (git {' '.join(args)}): {detail}")
    return proc


def resolve_repo_roots(start_dir: Path) -> tuple[Path, Path]:
    """Return (current_worktree_root, main_worktree_root)."""
    top = os.fsdecode(git_raw(start_dir, "rev-parse", "--show-toplevel").stdout.rstrip(b"\r\n"))
    current_root = Path(top).resolve()
    worktrees = list_worktrees(current_root)
    main_root = Path(worktrees[0]["path"]).resolve() if worktrees else current_root
    return current_root, main_root


def list_worktrees(repo: Path) -> list[dict[str, Any]]:
    proc = git_raw(repo, "worktree", "list", "--porcelain", "-z", check=False)
    if proc.returncode == 0:
        tokens = [os.fsdecode(tok) for tok in proc.stdout.split(b"\0")]
    else:
        tokens = [os.fsdecode(tok) for tok in git_raw(repo, "worktree", "list", "--porcelain").stdout.splitlines()]
    items: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for line in tokens:
        if line == "":
            if cur:
                items.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[len("worktree ") :]
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :]
            cur["branch_ref"] = ref
            cur["branch"] = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
        elif line == "bare":
            cur["bare"] = True
        elif line == "detached":
            cur["detached"] = True
        elif line == "locked" or line.startswith("locked "):
            cur["locked"] = True
        elif line.startswith("prunable"):
            cur["prunable"] = True
    if cur:
        items.append(cur)
    return items


def _require_str_list(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise WorkflowError(f"Invalid workflow.json: '{field_name}' must be an array of strings.")
    return list(value)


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


def _require_nonempty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise WorkflowError(f"Invalid workflow.json: '{field_name}' must be a non-empty trimmed string.")
    return value


def deep_merge_config(raw: dict[str, Any]) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if "schema_version" in raw:
        sv = raw["schema_version"]
        if isinstance(sv, bool) or not isinstance(sv, int) or sv < 1:
            raise WorkflowError("Invalid workflow.json: 'schema_version' must be an integer >= 1.")
        cfg["schema_version"] = sv
    for key in (
        "default_branch",
        "main_policy",
        "merge_strategy",
        "workspace_mode",
        "worktree_root",
        "remote",
    ):
        if key in raw:
            cfg[key] = _require_nonempty_str(raw[key], key)
    if "cleanup" in raw:
        raw_cleanup = raw["cleanup"]
        if not isinstance(raw_cleanup, dict):
            raise WorkflowError("Invalid workflow.json: 'cleanup' must be a JSON object.")
        if "always" in raw_cleanup:
            cfg["cleanup"]["always"] = _require_str_list(raw_cleanup["always"], "cleanup.always")
        if "custom_commands" in raw_cleanup:
            cfg["cleanup"]["custom_commands"] = _require_str_list(
                raw_cleanup["custom_commands"], "cleanup.custom_commands"
            )
        if "protected" in raw_cleanup:
            cfg["cleanup"]["protected"] = _require_str_list(raw_cleanup["protected"], "cleanup.protected")
        if "cache" in raw_cleanup:
            raw_cache = raw_cleanup["cache"]
            if not isinstance(raw_cache, dict):
                raise WorkflowError("Invalid workflow.json: 'cleanup.cache' must be a JSON object.")
            if "mode" in raw_cache:
                cfg["cleanup"]["cache"]["mode"] = _require_nonempty_str(
                    raw_cache["mode"], "cleanup.cache.mode"
                )
            if "threshold_mb" in raw_cache:
                th = raw_cache["threshold_mb"]
                if (
                    isinstance(th, bool)
                    or not isinstance(th, (int, float))
                    or not math.isfinite(th)
                    or th < 0
                ):
                    raise WorkflowError(
                        "Invalid workflow.json: 'cleanup.cache.threshold_mb' must be a finite number >= 0."
                    )
                cfg["cleanup"]["cache"]["threshold_mb"] = th
            if "targets" in raw_cache:
                cfg["cleanup"]["cache"]["targets"] = _require_str_list(
                    raw_cache["targets"], "cleanup.cache.targets"
                )
    return cfg


def has_symlink_ancestor(root: Path, path: Path, *, include_self: bool = False) -> bool:
    """Return True if any path component under root up to path (or path itself) is a symlink."""
    real_root = root.resolve()
    try:
        rel_parts = path.relative_to(real_root).parts
    except ValueError:
        return True
    limit = len(rel_parts) if include_self else max(0, len(rel_parts) - 1)
    cur = real_root
    for part in rel_parts[:limit]:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def is_repo_case_insensitive(repo: Path) -> bool:
    proc = git(repo, "config", "--bool", "--get", "core.ignorecase", check=False)
    if proc.returncode == 0 and proc.stdout.strip().lower() == "true":
        return True
    git_lower = repo / ".git"
    git_upper = repo / ".GIT"
    if git_lower.exists() and git_upper.exists():
        try:
            return os.path.samefile(git_lower, git_upper)
        except OSError:
            return False
    return False


def resolve_worktree_root(main_root: Path, raw_value: Any) -> Path:
    """Resolve worktree_root strictly as a relative path inside <main_root>/.workflow/."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise WorkflowError(
            "Invalid workflow.json: 'worktree_root' must be a non-empty relative path under '.workflow/'."
        )
    raw = raw_value.strip()
    if raw.startswith("~"):
        raise WorkflowError(
            f"Invalid worktree_root {raw!r}: escaping to user home directory is forbidden. "
            f"Use a path under '.workflow/' such as '{DEFAULT_WORKTREE_ROOT}'."
        )
    raw_path = Path(raw)
    if raw_path.is_absolute():
        raise WorkflowError(
            f"Invalid worktree_root {raw!r}: absolute paths are forbidden; "
            f"use a relative path under '.workflow/' such as '{DEFAULT_WORKTREE_ROOT}'."
        )
    parts = raw_path.parts
    if not parts or ".." in parts or parts[0] in {".", ""}:
        raise WorkflowError(
            f"Invalid worktree_root {raw!r}: path traversal outside repository is forbidden. "
            f"Use a path under '.workflow/' such as '{DEFAULT_WORKTREE_ROOT}'."
        )
    if len(parts) < 2 or parts[0].lower() != WORKFLOW_DIR_NAME:
        raise WorkflowError(
            f"Invalid worktree_root {raw!r}: worktrees must live under '{WORKFLOW_DIR_NAME}/' "
            f"(for example '{DEFAULT_WORKTREE_ROOT}')."
        )
    if parts[1].lower() in RESERVED_WORKFLOW_SUBDIRS:
        raise WorkflowError(
            f"Invalid worktree_root {raw!r}: cannot overlap '{WORKFLOW_DIR_NAME}/{parts[1].lower()}'."
        )
    real_main = main_root.resolve()
    candidate = real_main / raw_path
    if has_symlink_ancestor(real_main, candidate, include_self=True):
        raise WorkflowError(
            f"Invalid worktree_root {raw!r}: symlink components are forbidden in worktree_root."
        )
    resolved = candidate.resolve(strict=False)
    workflow_real = (real_main / WORKFLOW_DIR_NAME).resolve(strict=False)
    if (
        resolved == real_main
        or resolved == workflow_real
        or not resolved.is_relative_to(real_main)
        or not resolved.is_relative_to(workflow_real)
    ):
        raise WorkflowError(
            f"Invalid worktree_root {raw!r}: resolved path escapes '{WORKFLOW_DIR_NAME}/' ({real_main})."
        )
    rel_parts = resolved.relative_to(real_main).parts
    if (
        len(rel_parts) < 2
        or rel_parts[0].lower() != WORKFLOW_DIR_NAME
        or rel_parts[1].lower() in RESERVED_WORKFLOW_SUBDIRS
    ):
        raise WorkflowError(
            f"Invalid worktree_root {raw!r}: resolved path must stay under '{WORKFLOW_DIR_NAME}/' outside runtime/cache/tasks."
        )
    return resolved


def worktree_protected_paths(main_root: Path, cfg: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Return (protected_exact_paths, protected_subtrees) protecting worktree_root & active worktrees."""
    exact = {p.lower() for p in HARD_PROTECTED_EXACT_PATHS}
    subtrees = {p.lower() for p in HARD_PROTECTED_SUBTREES}
    real_main = main_root.resolve()

    def register_rel(rel_posix: str) -> None:
        clean = rel_posix.strip("/").lower()
        if not clean:
            return
        subtrees.add(clean)
        parts = clean.split("/")
        for idx in range(1, len(parts)):
            exact.add("/".join(parts[:idx]))

    try:
        wt_root = resolve_worktree_root(main_root, cfg.get("worktree_root"))
        register_rel(wt_root.relative_to(real_main).as_posix())
    except WorkflowError:
        pass

    for wt in list_worktrees(main_root):
        wt_path = Path(wt["path"]).resolve()
        if wt_path != real_main and wt_path.is_relative_to(real_main):
            register_rel(wt_path.relative_to(real_main).as_posix())

    return exact, subtrees


def validate_config(
    cfg: dict[str, Any],
    main_root: Path | None = None,
    *,
    strict_worktree_root: bool = True,
) -> dict[str, Any]:
    db = cfg.get("default_branch")
    if not isinstance(db, str) or not _is_valid_git_branch_name(main_root, db):
        raise WorkflowError(f"Invalid workflow.json: 'default_branch' ({db!r}) is not a valid Git branch name.")
    rem = cfg.get("remote")
    if not isinstance(rem, str) or not rem.strip() or rem != rem.strip():
        raise WorkflowError("Invalid workflow.json: 'remote' must be a non-empty string.")
    if not isinstance(cfg.get("main_policy"), str) or cfg.get("main_policy") not in VALID_MAIN_POLICIES:
        raise WorkflowError(
            f"Invalid workflow.json: 'main_policy' must be one of {sorted(VALID_MAIN_POLICIES)}."
        )
    if not isinstance(cfg.get("merge_strategy"), str) or cfg.get("merge_strategy") not in VALID_MERGE_STRATEGIES:
        raise WorkflowError(
            f"Invalid workflow.json: 'merge_strategy' must be one of {sorted(VALID_MERGE_STRATEGIES)}."
        )
    if not isinstance(cfg.get("workspace_mode"), str) or cfg.get("workspace_mode") not in VALID_WORKSPACE_MODES:
        raise WorkflowError(
            f"Invalid workflow.json: 'workspace_mode' must be one of {sorted(VALID_WORKSPACE_MODES)}."
        )
    if strict_worktree_root and main_root is not None:
        resolve_worktree_root(main_root, cfg.get("worktree_root"))
    cache = cfg.get("cleanup", {}).get("cache", {})
    if not isinstance(cache.get("mode"), str) or cache.get("mode") not in VALID_CACHE_MODES:
        raise WorkflowError(
            f"Invalid workflow.json: 'cleanup.cache.mode' must be one of {sorted(VALID_CACHE_MODES)}."
        )
    threshold = cache.get("threshold_mb")
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(threshold)
        or threshold < 0
    ):
        raise WorkflowError("Invalid workflow.json: 'cleanup.cache.threshold_mb' must be a finite number >= 0.")
    return cfg


def _read_config_from_commit(main_root: Path, commit_oid: str) -> dict[str, Any] | None:
    """Read and parse .agents/workflow.json strictly from a pinned Git commit OID (returns None if absent)."""
    ls_proc = git_raw(main_root, "ls-tree", "-z", commit_oid, "--", ".agents/workflow.json", check=False)
    if ls_proc.returncode != 0:
        raise WorkflowError(
            f"Failed to inspect .agents/workflow.json at {commit_oid[:12]}: {os.fsdecode(ls_proc.stderr).strip()}"
        )
    if not ls_proc.stdout:
        return None
    entry = ls_proc.stdout.split(b"\0")[0]
    if b"\t" not in entry:
        raise WorkflowError(f"Unexpected ls-tree entry for .agents/workflow.json at {commit_oid[:12]}.")
    meta_parts = os.fsdecode(entry.split(b"\t", 1)[0]).split()
    mode = meta_parts[0] if meta_parts else ""
    blob_oid = meta_parts[2] if len(meta_parts) >= 3 else ""
    if mode not in {"100644", "100755"} or not blob_oid:
        raise WorkflowError(
            f"Expected regular file at .agents/workflow.json in {commit_oid[:12]} (got mode {mode!r})."
        )
    blob = git_raw(main_root, "cat-file", "blob", blob_oid, check=False)
    if blob.returncode != 0:
        raise WorkflowError(
            f"Failed to read .agents/workflow.json blob {blob_oid[:12]}: {os.fsdecode(blob.stderr).strip()}"
        )
    try:
        raw = json.loads(blob.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkflowError(f"Malformed .agents/workflow.json in commit {commit_oid[:12]}: {exc}") from exc
    if not isinstance(raw, dict):
        raise WorkflowError(f"Expected JSON object in .agents/workflow.json at commit {commit_oid[:12]}.")
    return raw


def _resolve_trusted_default_branch(main_root: Path) -> str | None:
    """Identify the trusted default branch independently of a feature branch's edited workflow.json."""
    if not has_commits(main_root):
        return None

    def _branch_self_declares(bname: str) -> bool:
        oid_p = git(main_root, "rev-parse", f"refs/heads/{bname}^{{commit}}", check=False)
        if oid_p.returncode != 0:
            return False
        try:
            raw_b = _read_config_from_commit(main_root, oid_p.stdout.strip())
        except WorkflowError:
            return False
        if raw_b is None:
            return False
        return raw_b.get("default_branch", "main") == bname

    refs_proc = git(main_root, "for-each-ref", "--format=%(refname)", "refs/heads", check=False)
    local_branches: list[str] = []
    if refs_proc.returncode == 0:
        for ln in refs_proc.stdout.splitlines():
            s = ln.strip()
            if s.startswith("refs/heads/"):
                local_branches.append(s[len("refs/heads/") :])

    self_declaring = [b for b in local_branches if _branch_self_declares(b)]

    rec_proc = git(main_root, "config", "--local", "--get", "devworkflow.defaultBranch", check=False)
    recorded_db = rec_proc.stdout.strip() if rec_proc.returncode == 0 else ""

    rem_head = ""
    sym = git(main_root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False)
    if sym.returncode == 0 and sym.stdout.strip().startswith("refs/remotes/origin/"):
        cand_rem = sym.stdout.strip()[len("refs/remotes/origin/") :]
        if cand_rem in local_branches:
            rem_head = cand_rem

    if self_declaring:
        if recorded_db and recorded_db in self_declaring:
            return recorded_db
        if len(self_declaring) == 1:
            return self_declaring[0]
        cur_main = current_branch(main_root)
        if cur_main and cur_main in self_declaring:
            return cur_main
        if rem_head and rem_head in self_declaring:
            return rem_head
        for std_b in ("main", "master"):
            if std_b in self_declaring:
                return std_b
        raise WorkflowError(
            "Ambiguous trusted default_branch: multiple branches self-declare default_branch "
            f"({', '.join(self_declaring)}). Switch main worktree to the intended default branch "
            "or set 'git config --local devworkflow.defaultBranch <branch>'."
        )

    if recorded_db and recorded_db in local_branches:
        return recorded_db
    if rem_head:
        return rem_head
    for std_b in ("main", "master"):
        if std_b in local_branches:
            return std_b
    return None


def load_config(
    current_root: Path,
    main_root: Path,
    *,
    strict_worktree_root: bool = True,
    prefer_main: bool = False,
) -> tuple[dict[str, Any], Path | None]:
    if prefer_main:
        trusted_default = _resolve_trusted_default_branch(main_root)
        main_cur = current_branch(main_root)
        # If main_root is currently checked out on a feature branch (in-place mode) or detached HEAD,
        # read .agents/workflow.json strictly from the trusted default branch's committed OID.
        if trusted_default is not None and main_cur != trusted_default:
            trusted_oid = git(main_root, "rev-parse", f"refs/heads/{trusted_default}^{{commit}}").stdout.strip()
            raw_committed = _read_config_from_commit(main_root, trusted_oid)
            if raw_committed is not None:
                return (
                    validate_config(
                        deep_merge_config(raw_committed),
                        main_root,
                        strict_worktree_root=strict_worktree_root,
                    ),
                    main_root / ".agents" / "workflow.json",
                )
            fallback_raw = {"default_branch": trusted_default}
            return (
                validate_config(
                    deep_merge_config(fallback_raw),
                    main_root,
                    strict_worktree_root=strict_worktree_root,
                ),
                None,
            )
        # main_root is on trusted_default (or unborn repo): check ONLY main_root (never fall back to candidate worktree).
        cfg_path = main_root / ".agents" / "workflow.json"
        if cfg_path.is_symlink() or (cfg_path.exists() and not cfg_path.is_file()):
            raise WorkflowError(f"Expected regular file at {cfg_path}.")
        if cfg_path.is_file():
            try:
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise WorkflowError(f"Malformed JSON in {cfg_path}: {exc}") from exc
            if not isinstance(raw, dict):
                raise WorkflowError(f"Expected JSON object in {cfg_path}.")
            return (
                validate_config(
                    deep_merge_config(raw),
                    main_root,
                    strict_worktree_root=strict_worktree_root,
                ),
                cfg_path,
            )
        return (
            validate_config(
                deep_merge_config({}),
                main_root,
                strict_worktree_root=strict_worktree_root,
            ),
            None,
        )

    for root in (current_root, main_root):
        cfg_path = root / ".agents" / "workflow.json"
        if cfg_path.is_file():
            try:
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise WorkflowError(f"Malformed JSON in {cfg_path}: {exc}") from exc
            if not isinstance(raw, dict):
                raise WorkflowError(f"Expected JSON object in {cfg_path}.")
            return (
                validate_config(
                    deep_merge_config(raw),
                    main_root,
                    strict_worktree_root=strict_worktree_root,
                ),
                cfg_path,
            )
    return (
        validate_config(
            deep_merge_config({}),
            main_root,
            strict_worktree_root=strict_worktree_root,
        ),
        None,
    )


def current_branch(repo: Path) -> str | None:
    proc = git(repo, "symbolic-ref", "--quiet", "HEAD", check=False)
    if proc.returncode != 0:
        return None
    full_ref = proc.stdout.strip()
    if full_ref.startswith("refs/heads/"):
        return full_ref[len("refs/heads/") :] or None
    return full_ref or None


def branch_exists(repo: Path, branch: str) -> bool:
    return (
        git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode
        == 0
    )


def remote_exists(repo: Path, remote: str) -> bool:
    if not remote:
        return False
    return git(repo, "remote", "get-url", remote, check=False).returncode == 0


def remote_branch_exists(repo: Path, remote: str, branch: str) -> bool:
    return (
        git(
            repo,
            "show-ref",
            "--verify",
            "--quiet",
            f"refs/remotes/{remote}/{branch}",
            check=False,
        ).returncode
        == 0
    )


def has_commits(repo: Path) -> bool:
    return git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode == 0


def dirty_entries(repo: Path, *, ignore_untracked_workflow: bool = True) -> list[str]:
    out = git_raw(repo, "status", "--porcelain", "-z", "--untracked-files=all").stdout
    entries: list[str] = []
    tokens = [os.fsdecode(tok) for tok in out.split(b"\0")]
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        status = entry[:2]
        path_part = entry[3:]
        if status[0] in {"R", "C"} or status[1] in {"R", "C"}:
            if idx < len(tokens):
                idx += 1
        if ignore_untracked_workflow and status == "??":
            low = path_part.lower()
            if low == WORKFLOW_DIR_NAME or low.startswith(f"{WORKFLOW_DIR_NAME}/"):
                continue
        entries.append(f"{status} {path_part}")
    return entries


def is_clean(repo: Path, *, ignore_untracked_workflow: bool = True) -> bool:
    return len(dirty_entries(repo, ignore_untracked_workflow=ignore_untracked_workflow)) == 0


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    return (
        git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0
    )


def commits_ahead(repo: Path, base_ref: str, head_ref: str) -> int:
    out = git(repo, "rev-list", "--count", f"{base_ref}..{head_ref}").stdout.strip()
    return int(out)


def slugify_branch(branch: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", branch.strip("/"))
    return slug.strip("-") or "worktree"


def find_branch_worktree(main_root: Path, branch: str) -> Path | None:
    for wt in list_worktrees(main_root):
        if wt.get("branch") == branch:
            return Path(wt["path"]).resolve()
    return None


def sync_local_default_branch(
    main_root: Path,
    default_branch: str,
    remote: str,
    *,
    fetch: bool = True,
    fetch_default_only: bool = False,
) -> tuple[str, list[str]]:
    """Fetch remote if available and fast-forward local default_branch when safe.

    When fetch_default_only is True, only fetch default_branch so feature-branch
    remote-tracking refs stay at the last commit seen by this workspace (preserving
    --force-with-lease safety against concurrent collaborator pushes).

    Returns (resolved_base_ref, notes).
    """
    notes: list[str] = []
    has_rem = remote_exists(main_root, remote)
    if has_rem and fetch:
        if fetch_default_only:
            refspec = f"+refs/heads/{default_branch}:refs/remotes/{remote}/{default_branch}"
            proc = git(main_root, "fetch", remote, refspec, check=False)
        else:
            proc = git(main_root, "fetch", "--prune", remote, check=False)
        if proc.returncode != 0:
            notes.append(f"Warning: git fetch {remote} failed: {proc.stderr.strip()}")
            has_rem = False

    local_def_ref = f"refs/heads/{default_branch}"
    rem_def_ref = f"refs/remotes/{remote}/{default_branch}"

    if not branch_exists(main_root, default_branch):
        if has_rem and remote_branch_exists(main_root, remote, default_branch):
            rem_sha = git(main_root, "rev-parse", f"{rem_def_ref}^{{commit}}").stdout.strip()
            git(main_root, "branch", default_branch, rem_sha)
        else:
            raise WorkflowError(f"Default branch '{default_branch}' does not exist.")

    if has_rem and remote_branch_exists(main_root, remote, default_branch):
        rem_display = f"{remote}/{default_branch}"
        local_sha = git(main_root, "rev-parse", f"{local_def_ref}^{{commit}}").stdout.strip()
        rem_sha = git(main_root, "rev-parse", f"{rem_def_ref}^{{commit}}").stdout.strip()
        if is_ancestor(main_root, local_sha, rem_sha) and not is_ancestor(
            main_root, rem_sha, local_sha
        ):
            # Remote default branch is strictly ahead: fast-forward local default branch safely.
            default_wt = find_branch_worktree(main_root, default_branch)
            if default_wt is None:
                git(main_root, "branch", "-f", default_branch, rem_sha)
                notes.append(f"Fast-forwarded local '{default_branch}' to '{rem_display}'.")
            elif is_clean(default_wt):
                git(
                    default_wt,
                    "merge",
                    "--ff-only",
                    rem_sha,
                    env={"GIT_WORKFLOW_SKIP_POST_MERGE": "1"},
                )
                notes.append(f"Fast-forwarded local '{default_branch}' to '{rem_display}'.")
            else:
                notes.append(
                    f"Skipped fast-forward of '{default_branch}' because {default_wt} has local changes."
                )
                return rem_display, notes
        elif not is_ancestor(main_root, rem_sha, local_sha):
            notes.append(
                f"Warning: local '{default_branch}' and '{rem_display}' have diverged."
            )
    return default_branch, notes


def resolve_base_commit(
    repo: Path,
    base_display: str,
    default_branch: str,
    remote: str,
) -> str:
    """Resolve display base_ref ('main' or 'origin/main') unambiguously via full ref -> commit OID."""
    if base_display == f"{remote}/{default_branch}":
        full_ref = f"refs/remotes/{remote}/{default_branch}"
    elif base_display == default_branch:
        full_ref = f"refs/heads/{default_branch}"
    else:
        full_ref = base_display
    return git(repo, "rev-parse", f"{full_ref}^{{commit}}").stdout.strip()


def merged_stale_branches(main_root: Path, default_branch: str) -> list[str]:
    """Return local branches merged into default_branch that are NOT active in any worktree."""
    if not branch_exists(main_root, default_branch):
        return []
    active_wt_branches = {
        wt["branch"] for wt in list_worktrees(main_root) if wt.get("branch")
    }
    default_sha = git(main_root, "rev-parse", f"refs/heads/{default_branch}^{{commit}}").stdout.strip()
    out = git(main_root, "branch", "--format=%(refname)", "--merged", default_sha).stdout
    results: list[str] = []
    for raw_ref in out.splitlines():
        ref = raw_ref.strip()
        if not ref.startswith("refs/heads/"):
            continue
        name = ref[len("refs/heads/") :]
        if name and name != default_branch and name not in active_wt_branches:
            results.append(name)
    return results


def format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def path_size_bytes(path: Path) -> int:
    if path.is_symlink():
        try:
            return path.lstat().st_size
        except OSError:
            return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    if path.is_dir():
        for root, dirs, files in os.walk(path, followlinks=False):
            for name in files:
                p = Path(root) / name
                try:
                    total += p.lstat().st_size
                except OSError:
                    pass
            for name in dirs:
                p = Path(root) / name
                if p.is_symlink():
                    try:
                        total += p.lstat().st_size
                    except OSError:
                        pass
    return total


def norm_unicode_rel(rel_posix: str) -> str:
    return unicodedata.normalize("NFC", rel_posix)


def tracked_files_set(repo: Path) -> set[str]:
    proc = git_raw(repo, "ls-files", "-z", check=True)
    tracked: set[str] = set()
    if proc.stdout:
        for raw_item in proc.stdout.split(b"\0"):
            if raw_item:
                item = os.fsdecode(raw_item)
                tracked.add(item)
                tracked.add(norm_unicode_rel(item))
    if has_commits(repo):
        head_proc = git_raw(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", check=True)
        if head_proc.stdout:
            for raw_item in head_proc.stdout.split(b"\0"):
                if raw_item:
                    item = os.fsdecode(raw_item)
                    tracked.add(item)
                    tracked.add(norm_unicode_rel(item))
    return tracked


def tracked_submodule_paths(repo: Path) -> set[str]:
    """Return normalized relative POSIX paths of all Git submodule (mode 160000) entries."""
    submodules: set[str] = set()
    stage_proc = git_raw(repo, "ls-files", "--stage", "-z", check=True)
    if stage_proc.stdout:
        for raw_entry in stage_proc.stdout.split(b"\0"):
            if not raw_entry or b"\t" not in raw_entry:
                continue
            meta, raw_path = raw_entry.split(b"\t", 1)
            if meta.startswith(b"160000 "):
                rel = norm_unicode_rel(os.fsdecode(raw_path)).strip("/")
                if rel:
                    submodules.add(rel)
    if has_commits(repo):
        tree_proc = git_raw(repo, "ls-tree", "-r", "-z", "HEAD", check=True)
        if tree_proc.stdout:
            for raw_entry in tree_proc.stdout.split(b"\0"):
                if not raw_entry or b"\t" not in raw_entry:
                    continue
                meta, raw_path = raw_entry.split(b"\t", 1)
                if meta.startswith(b"160000 "):
                    rel = norm_unicode_rel(os.fsdecode(raw_path)).strip("/")
                    if rel:
                        submodules.add(rel)
    return submodules


def is_git_repo_dir(path: Path) -> bool:
    """Return True if path is a standard Git worktree/submodule dir or a bare Git repository."""
    if path.is_symlink() or not path.is_dir():
        return False
    git_marker = path / ".git"
    if git_marker.exists() or git_marker.is_symlink():
        return True
    head = path / "HEAD"
    objects = path / "objects"
    refs = path / "refs"
    return (
        head.is_file()
        and not head.is_symlink()
        and objects.is_dir()
        and not objects.is_symlink()
        and refs.is_dir()
        and not refs.is_symlink()
    )


def has_nested_git_repo(root: Path, path: Path) -> bool:
    """Return True if path (when a directory) or any ancestor inside root is a nested/bare Git repo."""
    real_root = root.resolve()
    try:
        rel_parts = path.relative_to(real_root).parts
    except ValueError:
        return True
    cur = real_root
    for idx, part in enumerate(rel_parts):
        cur = cur / part
        if cur.is_symlink():
            return False
        is_last = idx == len(rel_parts) - 1
        if (not is_last or cur.is_dir()) and is_git_repo_dir(cur):
            return True
    return False


def is_protected_relpath(
    rel_posix: str,
    extra_protected: list[str],
    *,
    protected_exact: set[str] | None = None,
    protected_subtrees: set[str] | None = None,
) -> bool:
    rel_clean = norm_unicode_rel(rel_posix).strip("/")
    if not rel_clean or rel_clean == ".":
        return True
    rel_low = rel_clean.lower()
    exact_set = (
        {norm_unicode_rel(p).strip("/").lower() for p in HARD_PROTECTED_EXACT_PATHS}
        if protected_exact is None
        else {norm_unicode_rel(p).strip("/").lower() for p in protected_exact}
    )
    subtree_set = (
        {norm_unicode_rel(p).strip("/").lower() for p in HARD_PROTECTED_SUBTREES}
        if protected_subtrees is None
        else {norm_unicode_rel(p).strip("/").lower() for p in protected_subtrees}
    )
    if rel_low in exact_set:
        return True
    for sub in subtree_set:
        if rel_low == sub or rel_low.startswith(f"{sub}/"):
            return True
    parts_low = rel_low.split("/")
    for part in parts_low:
        if part in HARD_PROTECTED_NAMES:
            return True
        for pat in HARD_PROTECTED_GLOBS:
            if fnmatch.fnmatch(part, pat.lower()):
                return True
    prefixes_low = ["/".join(parts_low[: idx + 1]) for idx in range(len(parts_low))]
    for pat in extra_protected:
        pat_clean = norm_unicode_rel(pat).strip("/").lower()
        if not pat_clean:
            continue
        if (
            fnmatch.fnmatch(rel_low, pat_clean)
            or rel_low.startswith(f"{pat_clean}/")
            or fnmatch.fnmatch(parts_low[-1], pat_clean)
            or any(fnmatch.fnmatch(part, pat_clean) for part in parts_low)
            or any(fnmatch.fnmatch(pref, pat_clean) for pref in prefixes_low)
        ):
            return True
    return False


def is_safe_pattern(pattern: str) -> bool:
    if not pattern or pattern.startswith("/") or pattern.startswith("~"):
        return False
    norm_parts = Path(pattern).parts
    if not norm_parts or ".." in norm_parts:
        return False
    if norm_parts[0] in {".", ""}:
        return False
    return True


def _safe_glob(
    real_root: Path,
    pattern: str,
    protected_subtrees: set[str] | None,
) -> list[Path]:
    """Expand a relative glob strictly inside real_root without descending into symlinks, protected subtrees, or nested/bare Git repos."""
    dir_only = pattern.endswith("/") or pattern.endswith(os.sep)
    parts = Path(pattern).parts
    if not parts:
        return []
    subtree_set = (
        {norm_unicode_rel(p).strip("/").lower() for p in HARD_PROTECTED_SUBTREES}
        if protected_subtrees is None
        else {norm_unicode_rel(p).strip("/").lower() for p in protected_subtrees}
    )

    def can_enter_dir(d: Path) -> bool:
        if d == real_root:
            return True
        if d.is_symlink() or not d.is_dir() or is_git_repo_dir(d):
            return False
        try:
            rel = d.relative_to(real_root).as_posix()
        except ValueError:
            return False
        rel_low = norm_unicode_rel(rel).strip("/").lower()
        if not rel_low:
            return False
        if d.name.lower() in HARD_PROTECTED_NAMES:
            return False
        for sub in subtree_set:
            if rel_low == sub or rel_low.startswith(f"{sub}/"):
                return False
        return True

    results: set[Path] = set()

    def add_match(cand: Path) -> None:
        if cand == real_root:
            return
        if dir_only and (cand.is_symlink() or not cand.is_dir()):
            return
        results.add(cand)

    def walk(cur_dir: Path, idx: int) -> None:
        if idx == len(parts):
            add_match(cur_dir)
            return
        if not can_enter_dir(cur_dir):
            return
        part = parts[idx]
        if part == "**":
            # Match zero directory segments
            walk(cur_dir, idx + 1)
            try:
                entries = sorted(cur_dir.iterdir())
            except OSError:
                return
            for entry in entries:
                if idx == len(parts) - 1:
                    add_match(entry)
                if entry.is_dir() and not entry.is_symlink() and can_enter_dir(entry):
                    walk(entry, idx)
            return

        has_wild = any(ch in part for ch in "*?[")
        if not has_wild:
            cand = cur_dir / part
            if cand.exists() or cand.is_symlink():
                if idx == len(parts) - 1:
                    add_match(cand)
                elif cand.is_dir() and not cand.is_symlink() and can_enter_dir(cand):
                    walk(cand, idx + 1)
            return

        try:
            entries = sorted(cur_dir.iterdir())
        except OSError:
            return
        for entry in entries:
            if not fnmatch.fnmatch(entry.name, part):
                continue
            if idx == len(parts) - 1:
                add_match(entry)
            elif entry.is_dir() and not entry.is_symlink() and can_enter_dir(entry):
                walk(entry, idx + 1)

    walk(real_root, 0)
    return sorted(results)


def expand_safe_targets(
    repo_root: Path,
    patterns: list[str],
    protected_patterns: list[str],
    *,
    protected_exact: set[str] | None = None,
    protected_subtrees: set[str] | None = None,
) -> tuple[list[Path], list[str]]:
    """Expand relative patterns strictly inside repo_root, skipping protected, aliased & escaping paths."""
    real_root = repo_root.resolve()
    matched: list[Path] = []
    seen: set[Path] = set()
    warnings: list[str] = []

    for pat in patterns:
        if not isinstance(pat, str) or not is_safe_pattern(pat):
            warnings.append(f"Rejected unsafe cleanup pattern: {pat!r}")
            continue
        has_glob = any(ch in pat for ch in "*?[")
        dir_only = pat.endswith("/") or pat.endswith(os.sep)
        candidates = (
            _safe_glob(real_root, pat, protected_subtrees)
            if has_glob
            else [real_root / pat]
        )
        for cand in candidates:
            if not cand.exists() and not cand.is_symlink():
                continue
            if dir_only and (cand.is_symlink() or not cand.is_dir()):
                continue
            try:
                rel = cand.relative_to(real_root).as_posix()
            except ValueError:
                warnings.append(f"Rejected path outside repo: {cand}")
                continue
            if has_symlink_ancestor(real_root, cand, include_self=False):
                warnings.append(f"Skipped path traversing symlink parent: {rel}")
                continue
            if has_nested_git_repo(real_root, cand):
                warnings.append(f"Skipped nested git repository path: {rel}")
                continue
            if is_protected_relpath(
                rel,
                protected_patterns,
                protected_exact=protected_exact,
                protected_subtrees=protected_subtrees,
            ):
                warnings.append(f"Skipped protected path: {rel}")
                continue
            if cand.is_symlink():
                # Never follow symlink outside repository or pointing at a protected target.
                try:
                    resolved = cand.resolve(strict=False)
                    if resolved == real_root or not resolved.is_relative_to(real_root):
                        warnings.append(f"Skipped symlink escaping repo: {rel}")
                        continue
                    resolved_rel = resolved.relative_to(real_root).as_posix()
                    if is_protected_relpath(
                        resolved_rel,
                        protected_patterns,
                        protected_exact=protected_exact,
                        protected_subtrees=protected_subtrees,
                    ) or has_nested_git_repo(real_root, resolved):
                        warnings.append(f"Skipped symlink targeting protected path: {rel}")
                        continue
                except OSError:
                    warnings.append(f"Skipped unreadable symlink: {rel}")
                    continue
            else:
                resolved = cand.resolve()
                if resolved == real_root or not resolved.is_relative_to(real_root):
                    warnings.append(f"Rejected path outside repo: {rel}")
                    continue
                resolved_rel = resolved.relative_to(real_root).as_posix()
                if is_protected_relpath(
                    resolved_rel,
                    protected_patterns,
                    protected_exact=protected_exact,
                    protected_subtrees=protected_subtrees,
                ) or has_nested_git_repo(real_root, resolved):
                    warnings.append(f"Skipped aliased protected path: {rel}")
                    continue
            if cand not in seen:
                seen.add(cand)
                matched.append(cand)
    return matched, warnings


def plan_deletable_files(
    repo_root: Path,
    target: Path,
    tracked: set[str],
    protected_patterns: list[str],
    *,
    protected_exact: set[str] | None = None,
    protected_subtrees: set[str] | None = None,
    case_insensitive: bool | None = None,
) -> tuple[list[Path], list[Path], list[str]]:
    """Return (files_or_links_to_delete, dirs_to_prune_bottom_up, skipped_notes)."""
    real_root = repo_root.resolve()
    files_to_delete: list[Path] = []
    dirs_to_check: list[Path] = []
    skipped: list[str] = []
    ci = is_repo_case_insensitive(repo_root) if case_insensitive is None else case_insensitive
    tracked_nfc = {norm_unicode_rel(t) for t in tracked}
    tracked_low = {t.lower() for t in tracked_nfc} if ci else set()

    def is_tracked_path(rel_path: str) -> bool:
        nfc = norm_unicode_rel(rel_path)
        return rel_path in tracked or nfc in tracked_nfc or (ci and nfc.lower() in tracked_low)

    def visit(node: Path) -> bool:
        """Return True if node can be fully removed."""
        try:
            rel = node.relative_to(real_root).as_posix()
        except ValueError:
            skipped.append(f"outside-repo:{node}")
            return False

        if has_symlink_ancestor(real_root, node, include_self=False):
            skipped.append(f"symlink-ancestor:{rel}")
            return False

        if is_protected_relpath(
            rel,
            protected_patterns,
            protected_exact=protected_exact,
            protected_subtrees=protected_subtrees,
        ):
            skipped.append(f"protected:{rel}")
            return False

        if node.is_symlink():
            resolved = node.resolve(strict=False)
            if resolved == real_root or not resolved.is_relative_to(real_root):
                skipped.append(f"symlink-escape:{rel}")
                return False
            resolved_rel = resolved.relative_to(real_root).as_posix()
            if is_protected_relpath(
                resolved_rel,
                protected_patterns,
                protected_exact=protected_exact,
                protected_subtrees=protected_subtrees,
            ) or has_nested_git_repo(real_root, resolved):
                skipped.append(f"protected-link-target:{rel}")
                return False
            if is_tracked_path(rel):
                skipped.append(f"tracked:{rel}")
                return False
            files_to_delete.append(node)
            return True

        resolved = node.resolve()
        if resolved == real_root or not resolved.is_relative_to(real_root):
            skipped.append(f"outside-repo:{rel}")
            return False
        resolved_rel = resolved.relative_to(real_root).as_posix()
        if is_protected_relpath(
            resolved_rel,
            protected_patterns,
            protected_exact=protected_exact,
            protected_subtrees=protected_subtrees,
        ):
            skipped.append(f"protected-canonical:{rel}")
            return False
        if has_nested_git_repo(real_root, node) or has_nested_git_repo(real_root, resolved):
            skipped.append(f"nested-git-repo:{rel}")
            return False

        if node.is_file():
            if is_tracked_path(rel) or is_tracked_path(resolved_rel):
                skipped.append(f"tracked:{rel}")
                return False
            files_to_delete.append(node)
            return True

        if node.is_dir():
            if is_tracked_path(rel) or is_tracked_path(resolved_rel):
                skipped.append(f"tracked-dir:{rel}")
                return False
            all_removed = True
            for child in sorted(node.iterdir()):
                if not visit(child):
                    all_removed = False
            if all_removed:
                dirs_to_check.append(node)
            return all_removed

        return False

    visit(target)
    return files_to_delete, dirs_to_check, skipped


@contextlib.contextmanager
def _task_spec_lock(repo_root: Path, slug: str) -> Iterator[None]:
    """Acquire the same per-spec exclusive lock used by taskctl.py (fail closed)."""
    proc = git_raw(repo_root, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
    if proc.returncode != 0:
        raise WorkflowError(f"Cannot resolve git common dir for task lock '{slug}'.")
    raw_common = os.fsdecode(proc.stdout.rstrip(b"\r\n"))
    git_common = Path(raw_common).resolve(strict=False)
    if not raw_common or not git_common.is_dir():
        raise WorkflowError(f"Invalid git common dir for task lock '{slug}'.")
    lock_path = git_common / f"dev-workflow-taskctl-{slug}.lock"

    fcntl_mod = None
    try:
        fcntl_mod = importlib.import_module("fcntl")
    except ImportError:
        fcntl_mod = None

    if fcntl_mod is not None:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise WorkflowError(f"Failed to open task spec lock {lock_path}: {exc}") from exc
        try:
            try:
                fcntl_mod.flock(fd, fcntl_mod.LOCK_EX)
            except OSError as exc:
                raise WorkflowError(f"Failed to acquire task spec lock {lock_path}: {exc}") from exc
            try:
                yield
            finally:
                fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
        finally:
            os.close(fd)
        return

    deadline = time.monotonic() + 30.0
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise WorkflowError(f"Timed out waiting for task spec lock: {lock_path}")
            time.sleep(0.05)
        except OSError as exc:
            raise WorkflowError(f"Failed to acquire task spec lock {lock_path}: {exc}") from exc
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _parse_task_markdown(content: str) -> dict[str, Any]:
    """Minimal strict parser aligned with taskctl.py (skips fenced/indented code blocks & HTML comments)."""
    lines = content.replace("\r\n", "\n").splitlines()
    active: list[tuple[int, str]] = []
    code_lines: set[int] = set()
    in_fence = False
    fence_char = ""
    fence_len = 0
    in_comment = False
    in_indented = False
    prev_blank = True

    for idx, line in enumerate(lines):
        if in_fence:
            stripped = line.lstrip()
            if re.match(r"^" + re.escape(fence_char) + r"{" + str(fence_len) + r",}\s*$", stripped):
                in_fence = False
                in_indented = False
                prev_blank = False
            elif line.strip():
                code_lines.add(idx)
            continue
        if not in_comment:
            if not line.strip():
                prev_blank = True
                continue
            if (prev_blank or in_indented) and (line.startswith("    ") or line.startswith("\t")):
                in_indented = True
                prev_blank = False
                code_lines.add(idx)
                continue
            in_indented = False
            fm = re.match(r"^\s*(`{3,}|~{3,})", line)
            if fm:
                in_fence = True
                fence_char = fm.group(1)[0]
                fence_len = len(fm.group(1))
                prev_blank = False
                continue
            prev_blank = False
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
            active.append((idx, text))

    title = ""
    meta: dict[str, str] = {}
    dup_meta: list[str] = []
    sections: dict[str, list[str]] = {}
    section_ranges: list[tuple[int, str]] = []
    cur_sec: str | None = None
    for idx, text in active:
        st = text.strip()
        if not title and st.startswith("# ") and not st.startswith("## "):
            title = st[2:].strip()
            continue
        if st.startswith("## "):
            h = st[3:].strip()
            cur_sec = h
            section_ranges.append((idx, h))
            sections.setdefault(h, [])
            continue
        if cur_sec is None:
            m = _TASK_META_RE.match(text)
            if m:
                k = m.group(2).strip().lower()
                if k in meta:
                    dup_meta.append(k)
                else:
                    meta[k] = m.group(4).strip()
        else:
            sections[cur_sec].append(text)

    sections_with_code: set[str] = set()
    for r_idx, (start_line, heading) in enumerate(section_ranges):
        end_line = section_ranges[r_idx + 1][0] if r_idx + 1 < len(section_ranges) else len(lines)
        if any(start_line < fl < end_line for fl in code_lines):
            sections_with_code.add(heading)

    total_boxes = 0
    unchecked = 0
    for ln in sections.get("Acceptance Criteria", []):
        cm = _TASK_CHECKBOX_RE.match(ln)
        if cm:
            total_boxes += 1
            if cm.group(2).lower() != "x":
                unchecked += 1

    return {
        "title": title,
        "meta": meta,
        "dup_meta": dup_meta,
        "sections": sections,
        "sections_with_code": sections_with_code,
        "acceptance_total": total_boxes,
        "acceptance_unchecked": unchecked,
    }


def _task_section_valid(doc: dict[str, Any], sec_name: str) -> bool:
    if sec_name not in doc["sections"]:
        return False
    sec_lines = doc["sections"][sec_name]
    has_real = False
    for ln in sec_lines:
        s = ln.strip()
        if not s:
            continue
        cleaned = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?", "", s).strip()
        after_lbl, n_sub = re.subn(r"^(?:\*\*[^*]+?\*\*|__[^_]+?__)\s*[：:]?\s*", "", cleaned, count=1)
        val = after_lbl.strip()
        if re.fullmatch(r"<[^<>]+>", val) or (n_sub > 0 and not val):
            return False
        if val:
            has_real = True
    if not has_real and not (sec_name != "Acceptance Criteria" and sec_name in doc["sections_with_code"]):
        return False
    return True


def _verify_completed_task_spec(spec_dir: Path, slug: str) -> tuple[bool, str | None]:
    """Return (is_strictly_completed, optional_warning). Active non-completed specs return (False, None)."""
    spec_file = spec_dir / "spec.md"
    if not spec_file.is_file() or spec_file.is_symlink():
        return False, None
    try:
        spec_doc = _parse_task_markdown(spec_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return False, None
    status = spec_doc["meta"].get("status", "").lower()
    if status != "completed":
        return False, None

    if spec_doc["dup_meta"] or not spec_doc["title"]:
        return False, f"Skipped completed task '{slug}': invalid spec.md title or duplicate metadata."
    slug_meta = spec_doc["meta"].get("slug", "")
    if slug_meta and slug_meta != slug:
        return False, f"Skipped completed task '{slug}': spec.md slug mismatch ({slug_meta!r})."
    for sec in _TASK_REQUIRED_SPEC_SECTIONS:
        if not _task_section_valid(spec_doc, sec):
            return False, f"Skipped completed task '{slug}': spec.md section '## {sec}' incomplete."
    if spec_doc["acceptance_total"] == 0 or spec_doc["acceptance_unchecked"] > 0:
        return False, f"Skipped completed task '{slug}': spec.md has unchecked acceptance criteria."

    tasks_dir = spec_dir / "tasks"
    if not tasks_dir.is_dir() or tasks_dir.is_symlink():
        return False, f"Skipped completed task '{slug}': missing tasks/ directory."

    task_ids: set[str] = set()
    blocked_map: dict[str, list[str]] = {}
    for entry in sorted(tasks_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith("."):
            continue
        if entry.is_symlink() or not entry.is_file():
            return False, f"Skipped completed task '{slug}': unexpected non-file entry under tasks/{entry.name}."
        fm = _TASK_FILE_RE.fullmatch(entry.name)
        if not fm:
            return False, f"Skipped completed task '{slug}': invalid task filename '{entry.name}'."
        tid_num = int(fm.group(1))
        if tid_num <= 0:
            return False, f"Skipped completed task '{slug}': invalid task ID in '{entry.name}'."
        tid = f"{tid_num:02d}" if tid_num < 100 else str(tid_num)
        if tid in task_ids:
            return False, f"Skipped completed task '{slug}': duplicate task ID '{tid}'."
        try:
            t_doc = _parse_task_markdown(entry.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return False, f"Skipped completed task '{slug}': unreadable task card '{entry.name}'."
        t_meta = t_doc["meta"]
        if t_doc["dup_meta"] or not t_doc["title"]:
            return False, f"Skipped completed task '{slug}': invalid task card '{entry.name}'."
        meta_id = t_meta.get("id", "").strip()
        if not _TASK_ID_RE.fullmatch(meta_id) or int(meta_id) != tid_num:
            return False, f"Skipped completed task '{slug}': task ID mismatch in '{entry.name}'."
        if t_meta.get("status", "").lower() != "done":
            return False, f"Skipped completed task '{slug}': task '{tid}' is not 'done'."
        if t_meta.get("slice type", "").lower() not in _TASK_VALID_SLICE_TYPES:
            return False, f"Skipped completed task '{slug}': invalid Slice Type in '{entry.name}'."
        if "blocked by" not in t_meta:
            return False, f"Skipped completed task '{slug}': missing Blocked by in '{entry.name}'."
        raw_bb = t_meta["blocked by"].strip()
        deps: list[str] = []
        if raw_bb and raw_bb.lower() not in {"none", "n/a", "-", "无"}:
            for part in re.split(r"[,\s]+", raw_bb):
                tok = part.strip().lstrip("#")
                if not tok:
                    continue
                if not _TASK_ID_RE.fullmatch(tok) or int(tok) <= 0:
                    return False, f"Skipped completed task '{slug}': invalid Blocked by token in '{entry.name}'."
                dn = int(tok)
                deps.append(f"{dn:02d}" if dn < 100 else str(dn))
        for sec in _TASK_REQUIRED_CARD_SECTIONS:
            if not _task_section_valid(t_doc, sec):
                return False, f"Skipped completed task '{slug}': task '{entry.name}' section '## {sec}' incomplete."
        if t_doc["acceptance_total"] == 0 or t_doc["acceptance_unchecked"] > 0:
            return False, f"Skipped completed task '{slug}': task '{entry.name}' has unchecked acceptance criteria."
        task_ids.add(tid)
        blocked_map[tid] = deps

    if not task_ids:
        return False, f"Skipped completed task '{slug}': 0 tasks under tasks/."

    for tid, deps in blocked_map.items():
        for dep in deps:
            if dep == tid or dep not in task_ids:
                return False, f"Skipped completed task '{slug}': invalid DAG dependency {tid} -> {dep}."

    color: dict[str, int] = {tid: 0 for tid in task_ids}

    def _has_cycle(u: str) -> bool:
        color[u] = 1
        for dep in blocked_map[u]:
            if color[dep] == 1 or (color[dep] == 0 and _has_cycle(dep)):
                return True
        color[u] = 2
        return False

    for tid in sorted(task_ids):
        if color[tid] == 0 and _has_cycle(tid):
            return False, f"Skipped completed task '{slug}': dependency cycle detected."

    return True, None


def _clean_completed_task_specs(
    repo_root: Path,
    tracked: set[str],
    protected_patterns: list[str],
    *,
    protected_exact: set[str],
    protected_subtrees: set[str],
    case_insensitive: bool,
    dry_run: bool,
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Auto-clean strictly verified 'completed' task directories under .workflow/tasks/ (fail-closed)."""
    real_root = repo_root.resolve()
    tasks_root = real_root / DEFAULT_TASKS_DIR
    cleaned: list[dict[str, Any]] = []
    warnings: list[str] = []
    reclaimed = 0

    if not tasks_root.exists():
        return cleaned, reclaimed, warnings
    if (
        has_symlink_ancestor(real_root, tasks_root, include_self=True)
        or not tasks_root.is_dir()
        or is_git_repo_dir(tasks_root)
    ):
        return cleaned, reclaimed, warnings
    resolved_tasks_root = tasks_root.resolve()
    if resolved_tasks_root == real_root or not resolved_tasks_root.is_relative_to(real_root):
        return cleaned, reclaimed, warnings
    if resolved_tasks_root.relative_to(real_root).as_posix().lower() != DEFAULT_TASKS_DIR.lower():
        return cleaned, reclaimed, warnings

    task_subtrees = {s for s in protected_subtrees if s != DEFAULT_TASKS_DIR.lower()}
    if is_protected_relpath(
        DEFAULT_TASKS_DIR,
        protected_patterns,
        protected_exact=protected_exact,
        protected_subtrees=task_subtrees,
    ):
        return cleaned, reclaimed, warnings

    tracked_nfc = {norm_unicode_rel(p) for p in tracked}
    tracked_low = {p.lower() for p in tracked_nfc} if case_insensitive else set()

    def _is_tracked(rel_posix: str) -> bool:
        nfc = norm_unicode_rel(rel_posix)
        return rel_posix in tracked or nfc in tracked_nfc or (case_insensitive and nfc.lower() in tracked_low)

    for entry in sorted(tasks_root.iterdir(), key=lambda p: p.name):
        slug = entry.name
        if slug.startswith(".") or entry.is_symlink() or not entry.is_dir():
            continue
        if not _TASK_SLUG_RE.fullmatch(slug):
            continue
        rel_spec = f"{DEFAULT_TASKS_DIR}/{slug}"
        if is_protected_relpath(
            rel_spec,
            protected_patterns,
            protected_exact=protected_exact,
            protected_subtrees=task_subtrees,
        ):
            continue

        lock_ctx = contextlib.nullcontext() if dry_run else _task_spec_lock(repo_root, slug)
        try:
            with lock_ctx:
                ok_completed, warn_msg = _verify_completed_task_spec(entry, slug)
                if warn_msg:
                    warnings.append(warn_msg)
                if not ok_completed:
                    continue

                real_spec = entry.resolve()
                if not real_spec.is_relative_to(resolved_tasks_root):
                    warnings.append(f"Skipped completed task '{slug}': resolved path escapes {DEFAULT_TASKS_DIR}.")
                    continue

                files_del: list[Path] = []
                dirs_del: list[Path] = []
                size = 0
                unsafe_reason: str | None = None

                def _walk_preflight(node: Path) -> None:
                    nonlocal size, unsafe_reason
                    if unsafe_reason is not None:
                        return
                    try:
                        rel = node.relative_to(real_root).as_posix()
                    except ValueError:
                        unsafe_reason = f"path escapes repository ({node})"
                        return
                    if is_protected_relpath(
                        rel,
                        protected_patterns,
                        protected_exact=protected_exact,
                        protected_subtrees=task_subtrees,
                    ):
                        unsafe_reason = f"contains protected entry '{rel}'"
                        return
                    if node.is_symlink():
                        if _is_tracked(rel):
                            unsafe_reason = f"contains tracked symlink '{rel}'"
                            return
                        tgt = node.resolve(strict=False)
                        if tgt == real_root or not tgt.is_relative_to(real_root):
                            unsafe_reason = f"contains escaping symlink '{rel}'"
                            return
                        tgt_rel = tgt.relative_to(real_root).as_posix()
                        if is_protected_relpath(
                            tgt_rel,
                            protected_patterns,
                            protected_exact=protected_exact,
                            protected_subtrees=task_subtrees,
                        ) or has_nested_git_repo(real_root, tgt):
                            unsafe_reason = f"contains symlink to protected path '{rel}'"
                            return
                        files_del.append(node)
                        return
                    if node.is_dir():
                        if is_git_repo_dir(node) or _is_tracked(rel):
                            unsafe_reason = f"contains nested Git repo or tracked dir '{rel}'"
                            return
                        res_d = node.resolve()
                        if res_d != real_spec and not res_d.is_relative_to(real_spec):
                            unsafe_reason = f"directory escapes spec root '{rel}'"
                            return
                        for child in sorted(node.iterdir(), key=lambda p: p.name):
                            _walk_preflight(child)
                            if unsafe_reason is not None:
                                return
                        dirs_del.append(node)
                        return
                    if node.is_file():
                        res_f = node.resolve()
                        if not res_f.is_relative_to(real_spec):
                            unsafe_reason = f"file escapes spec root '{rel}'"
                            return
                        if _is_tracked(rel) or _is_tracked(res_f.relative_to(real_root).as_posix()):
                            unsafe_reason = f"contains Git-tracked file '{rel}'"
                            return
                        size += path_size_bytes(node)
                        files_del.append(node)
                        return
                    unsafe_reason = f"unsupported filesystem entry '{rel}'"

                _walk_preflight(entry)
                if unsafe_reason is not None:
                    warnings.append(f"Skipped completed task '{slug}': {unsafe_reason}.")
                    continue

                if not dry_run:
                    for f in files_del:
                        f.unlink(missing_ok=True)
                    for d in dirs_del:
                        try:
                            d.rmdir()
                        except OSError:
                            pass
                cleaned.append({"slug": slug, "path": rel_spec, "bytes": size})
                reclaimed += size
        except WorkflowError as exc:
            warnings.append(f"Skipped completed task '{slug}': {exc}")

    return cleaned, reclaimed, warnings


def execute_safe_cleanup(
    repo_root: Path,
    config: dict[str, Any],
    *,
    force_cache: bool = False,
    dry_run: bool = False,
    skip_shared_runtime: bool = False,
) -> dict[str, Any]:
    cleanup_cfg = config["cleanup"]
    protected_patterns: list[str] = list(cleanup_cfg.get("protected", []))
    protected_exact, protected_subtrees = worktree_protected_paths(repo_root, config)
    protected_subtrees = set(protected_subtrees) | tracked_submodule_paths(repo_root)
    tracked = tracked_files_set(repo_root)
    case_insensitive = is_repo_case_insensitive(repo_root)
    real_root = repo_root.resolve()

    report: dict[str, Any] = {
        "dry_run": dry_run,
        "always_cleaned": [],
        "tasks_cleaned": [],
        "cache_cleaned": [],
        "cache_retained": [],
        "custom_commands_run": [],
        "warnings": [],
        "reclaimed_bytes": 0,
    }

    if skip_shared_runtime:
        # Protect the entire shared .workflow/runtime subtree across always, cache, subpaths, and globs.
        protected_subtrees.add(DEFAULT_RUNTIME_DIR.lower())
        report["warnings"].append(
            "Skipped cleaning shared .workflow/runtime because other active worktree(s) exist."
        )

    seen_entries: set[tuple[Path, str]] = set()

    def _entry_key(p: Path) -> tuple[Path, str]:
        return (p.parent.resolve(strict=False), p.name)

    # 1. Always-clean targets
    raw_always = list(cleanup_cfg.get("always", []))
    if skip_shared_runtime:
        raw_always = [
            p
            for p in raw_always
            if norm_unicode_rel(p).strip("/").lower() != DEFAULT_RUNTIME_DIR.lower()
            and not norm_unicode_rel(p).strip("/").lower().startswith(f"{DEFAULT_RUNTIME_DIR.lower()}/")
        ]

    always_paths, warn_a = expand_safe_targets(
        repo_root,
        raw_always,
        protected_patterns,
        protected_exact=protected_exact,
        protected_subtrees=protected_subtrees,
    )
    report["warnings"].extend(warn_a)
    for target in always_paths:
        rel = target.relative_to(real_root).as_posix()
        files_del, dirs_del, skipped = plan_deletable_files(
            repo_root,
            target,
            tracked,
            protected_patterns,
            protected_exact=protected_exact,
            protected_subtrees=protected_subtrees,
            case_insensitive=case_insensitive,
        )
        if skipped:
            report["warnings"].extend(skipped)
        unique_files: list[Path] = []
        for f in files_del:
            key = _entry_key(f)
            if key not in seen_entries:
                seen_entries.add(key)
                unique_files.append(f)
        effective_dirs = [
            d
            for d in dirs_del
            if not (rel.lower() in PRESERVED_EMPTY_DIRS and d.resolve() == target.resolve())
        ]
        size = sum(path_size_bytes(f) for f in unique_files)
        if not unique_files and not effective_dirs:
            continue
        if not dry_run:
            for f in unique_files:
                f.unlink(missing_ok=True)
            for d in effective_dirs:
                try:
                    d.rmdir()
                except OSError:
                    pass
        report["always_cleaned"].append({"path": rel, "bytes": size})
        report["reclaimed_bytes"] += size

    # 2. Cache targets (threshold / always / manual)
    cache_cfg = cleanup_cfg.get("cache", {})
    cache_mode = cache_cfg.get("mode", "threshold")
    threshold_mb = float(cache_cfg.get("threshold_mb", 2048))
    raw_cache_targets = list(cache_cfg.get("targets", []))
    if skip_shared_runtime:
        raw_cache_targets = [
            p
            for p in raw_cache_targets
            if norm_unicode_rel(p).strip("/").lower() != DEFAULT_RUNTIME_DIR.lower()
            and not norm_unicode_rel(p).strip("/").lower().startswith(f"{DEFAULT_RUNTIME_DIR.lower()}/")
        ]
    cache_paths, warn_c = expand_safe_targets(
        repo_root,
        raw_cache_targets,
        protected_patterns,
        protected_exact=protected_exact,
        protected_subtrees=protected_subtrees,
    )
    report["warnings"].extend(warn_c)

    cache_plans: list[tuple[Path, str, list[Path], list[Path], int]] = []
    total_cache_bytes = 0
    for target in cache_paths:
        rel = target.relative_to(real_root).as_posix()
        files_del, dirs_del, skipped = plan_deletable_files(
            repo_root,
            target,
            tracked,
            protected_patterns,
            protected_exact=protected_exact,
            protected_subtrees=protected_subtrees,
            case_insensitive=case_insensitive,
        )
        if skipped:
            report["warnings"].extend(skipped)
        unique_files = []
        for f in files_del:
            key = _entry_key(f)
            if key not in seen_entries:
                seen_entries.add(key)
                unique_files.append(f)
        effective_dirs = [
            d
            for d in dirs_del
            if not (rel.lower() in PRESERVED_EMPTY_DIRS and d.resolve() == target.resolve())
        ]
        size = sum(path_size_bytes(f) for f in unique_files)
        if unique_files or effective_dirs:
            cache_plans.append((target, rel, unique_files, effective_dirs, size))
            total_cache_bytes += size

    total_cache_mb = total_cache_bytes / (1024 * 1024)
    should_clean_cache = (
        force_cache
        or cache_mode == "always"
        or (cache_mode == "threshold" and total_cache_mb >= threshold_mb)
    )

    for _target, rel, files_del, effective_dirs, size in cache_plans:
        if should_clean_cache:
            if not dry_run:
                for f in files_del:
                    f.unlink(missing_ok=True)
                for d in effective_dirs:
                    try:
                        d.rmdir()
                    except OSError:
                        pass
            report["cache_cleaned"].append({"path": rel, "bytes": size})
            report["reclaimed_bytes"] += size
        else:
            report["cache_retained"].append(
                {
                    "path": rel,
                    "bytes": size,
                    "reason": f"mode={cache_mode}, total={total_cache_mb:.1f}MB < threshold={threshold_mb:.0f}MB",
                }
            )

    # 2.5 Completed task specs under .workflow/tasks/ (active tasks remain hard-protected)
    tasks_cleaned, tasks_reclaimed, tasks_warnings = _clean_completed_task_specs(
        repo_root,
        tracked,
        protected_patterns,
        protected_exact=protected_exact,
        protected_subtrees=protected_subtrees,
        case_insensitive=case_insensitive,
        dry_run=dry_run,
    )
    report["tasks_cleaned"].extend(tasks_cleaned)
    report["reclaimed_bytes"] += tasks_reclaimed
    report["warnings"].extend(tasks_warnings)

    # 3. Custom commands (e.g. go clean -testcache)
    for cmd_str in cleanup_cfg.get("custom_commands", []):
        if not isinstance(cmd_str, str) or not cmd_str.strip():
            continue
        if dry_run:
            report["custom_commands_run"].append({"command": cmd_str, "status": "dry-run"})
        else:
            proc = subprocess.run(
                cmd_str,
                cwd=str(repo_root),
                shell=True,
                text=True,
                capture_output=True,
            )
            if proc.returncode != 0:
                report["warnings"].append(
                    f"Custom cleanup command failed ({cmd_str}): {(proc.stderr or proc.stdout).strip()}"
                )
            else:
                report["custom_commands_run"].append({"command": cmd_str, "status": "ok"})

    return report


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal strict TOML parser fallback for Python 3.9/3.10 (zero third-party deps)."""
    if re.search(r"\r(?!\n)", text):
        raise ValueError("Bare CR ('\\r') is not allowed in TOML")
    text = text.replace("\r\n", "\n")
    n = len(text)
    pos = 0

    def skip_ws_inline() -> None:
        nonlocal pos
        while pos < n and text[pos] in " \t":
            pos += 1

    def skip_comment() -> None:
        nonlocal pos
        pos += 1  # skip '#'
        while pos < n and text[pos] != "\n":
            ch = text[pos]
            if (ord(ch) < 0x20 and ch != "\t") or ord(ch) == 0x7F:
                raise ValueError(f"Control character not allowed in TOML comment: {ord(ch):#x}")
            pos += 1

    def skip_ws_and_comments() -> None:
        nonlocal pos
        while pos < n:
            ch = text[pos]
            if ch in " \t\n":
                pos += 1
            elif ch == "#":
                skip_comment()
            else:
                break

    def parse_basic_string(multiline: bool) -> str:
        nonlocal pos
        delim = '"""' if multiline else '"'
        pos += len(delim)
        if multiline and text.startswith("\n", pos):
            pos += 1
        out: list[str] = []
        escapes = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
        while pos < n:
            if multiline and text.startswith('"""', pos):
                pos += 3
                # TOML allows up to 2 extra quotes right before closing """
                extra = 0
                while pos < n and text[pos] == '"' and extra < 2:
                    out.append('"')
                    pos += 1
                    extra += 1
                return "".join(out)
            ch = text[pos]
            if not multiline and ch == '"':
                pos += 1
                return "".join(out)
            if not multiline and ch == "\n":
                raise ValueError("Unterminated basic string")
            if (ord(ch) < 0x20 and ch not in ("\t\n" if multiline else "\t")) or ord(ch) == 0x7F:
                raise ValueError(f"Unescaped control character in string: {ord(ch):#x}")
            if ch == "\\":
                pos += 1
                if pos >= n:
                    raise ValueError("Unterminated escape sequence")
                esc = text[pos]
                if multiline and esc in " \t\n":
                    while pos < n and text[pos] in " \t":
                        pos += 1
                    if pos < n and text[pos] == "\n":
                        while pos < n and text[pos] in " \t\n":
                            pos += 1
                        continue
                    raise ValueError("Invalid multiline backslash escape")
                if esc in escapes:
                    out.append(escapes[esc])
                    pos += 1
                elif esc == "u" and pos + 5 <= n:
                    hex4 = text[pos + 1 : pos + 5]
                    if not re.fullmatch(r"[0-9a-fA-F]{4}", hex4):
                        raise ValueError(f"Invalid hex escape \\u{hex4}")
                    cp = int(hex4, 16)
                    if 0xD800 <= cp <= 0xDFFF:
                        raise ValueError(f"Invalid surrogate code point \\u{hex4}")
                    out.append(chr(cp))
                    pos += 5
                elif esc == "U" and pos + 9 <= n:
                    hex8 = text[pos + 1 : pos + 9]
                    if not re.fullmatch(r"[0-9a-fA-F]{8}", hex8):
                        raise ValueError(f"Invalid hex escape \\U{hex8}")
                    cp = int(hex8, 16)
                    if 0xD800 <= cp <= 0xDFFF or cp > 0x10FFFF:
                        raise ValueError(f"Invalid Unicode scalar value \\U{hex8}")
                    out.append(chr(cp))
                    pos += 9
                else:
                    raise ValueError(f"Invalid escape \\{esc}")
                continue
            out.append(ch)
            pos += 1
        raise ValueError("Unterminated string")

    def parse_literal_string(multiline: bool) -> str:
        nonlocal pos
        delim = "'''" if multiline else "'"
        pos += len(delim)
        if multiline and text.startswith("\n", pos):
            pos += 1
        start = pos
        if multiline:
            end = text.find("'''", pos)
            if end == -1:
                raise ValueError("Unterminated multiline literal string")
            pos = end + 3
            extra = ""
            while pos < n and text[pos] == "'" and len(extra) < 2:
                extra += "'"
                pos += 1
            lit_val = text[start:end] + extra
            for ch in lit_val:
                if (ord(ch) < 0x20 and ch not in "\t\n") or ord(ch) == 0x7F:
                    raise ValueError(f"Control character not allowed in multiline literal string: {ord(ch):#x}")
            return lit_val
        end = text.find("'", pos)
        nl = text.find("\n", pos)
        if end == -1 or (nl != -1 and nl < end):
            raise ValueError("Unterminated literal string")
        lit_val = text[start:end]
        for ch in lit_val:
            if (ord(ch) < 0x20 and ch != "\t") or ord(ch) == 0x7F:
                raise ValueError(f"Control character not allowed in literal string: {ord(ch):#x}")
        pos = end + 1
        return lit_val

    def parse_key_part() -> str:
        nonlocal pos
        skip_ws_inline()
        if pos >= n:
            raise ValueError("Expected key")
        if text[pos] == '"':
            return parse_basic_string(False)
        if text[pos] == "'":
            return parse_literal_string(False)
        start = pos
        while pos < n and text[pos].isascii() and (text[pos].isalnum() or text[pos] in "_-"):
            pos += 1
        if pos == start:
            raise ValueError(f"Invalid key near position {pos}")
        return text[start:pos]

    def parse_key_path() -> list[str]:
        nonlocal pos
        parts = [parse_key_part()]
        while True:
            skip_ws_inline()
            if pos < n and text[pos] == ".":
                pos += 1
                parts.append(parse_key_part())
            else:
                break
        return parts

    def parse_value() -> Any:
        nonlocal pos
        skip_ws_inline()
        if pos >= n:
            raise ValueError("Expected value")
        if text.startswith('"""', pos):
            return parse_basic_string(True)
        if text.startswith("'''", pos):
            return parse_literal_string(True)
        if text[pos] == '"':
            return parse_basic_string(False)
        if text[pos] == "'":
            return parse_literal_string(False)
        if text[pos] == "[":
            pos += 1
            items: list[Any] = []
            while True:
                skip_ws_and_comments()
                if pos >= n:
                    raise ValueError("Unterminated array")
                if text[pos] == "]":
                    pos += 1
                    return items
                items.append(parse_value())
                skip_ws_and_comments()
                if pos < n and text[pos] == ",":
                    pos += 1
                    continue
                if pos < n and text[pos] == "]":
                    pos += 1
                    return items
                raise ValueError(f"Expected ',' or ']' in array near position {pos}")
        if text[pos] == "{":
            return parse_inline_table()
        start = pos
        while pos < n and text[pos] not in ",]}#\r\n":
            pos += 1
        token = text[start:pos].strip(" \t")
        if not token:
            raise ValueError(f"Empty value near position {pos}")
        return parse_scalar(token)

    def parse_scalar(token: str) -> Any:
        if token == "true":
            return True
        if token == "false":
            return False
        if re.fullmatch(r"0x[0-9a-fA-F](?:_?[0-9a-fA-F])*", token):
            return int(token.replace("_", ""), 16)
        if re.fullmatch(r"0o[0-7](?:_?[0-7])*", token):
            return int(token.replace("_", ""), 8)
        if re.fullmatch(r"0b[01](?:_?[01])*", token):
            return int(token.replace("_", ""), 2)
        if re.fullmatch(r"[+-]?(?:0|[1-9](?:_?[0-9])*)", token):
            return int(token.replace("_", ""), 10)
        if re.fullmatch(r"[+-]?(?:inf|nan)", token):
            return float(token)
        if re.fullmatch(
            r"[+-]?(?:0|[1-9](?:_?[0-9])*)(?:\.[0-9](?:_?[0-9])*(?:[eE][+-]?[0-9](?:_?[0-9])*)?|[eE][+-]?[0-9](?:_?[0-9])*)",
            token,
        ):
            return float(token.replace("_", ""))
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", token):
            datetime.date.fromisoformat(token)
            return ("_toml_date", token)
        if re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?", token):
            base_t = token.split(".", 1)[0]
            datetime.time.fromisoformat(base_t)
            return ("_toml_time", token)
        m_dt = re.fullmatch(
            r"([0-9]{4}-[0-9]{2}-[0-9]{2})[Tt ]([0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.[0-9]+)?(?:[Zz]|([+-])([0-9]{2}):([0-9]{2}))?",
            token,
        )
        if m_dt:
            datetime.date.fromisoformat(m_dt.group(1))
            datetime.time.fromisoformat(m_dt.group(2))
            if m_dt.group(4) is not None:
                if int(m_dt.group(4)) > 23 or int(m_dt.group(5)) > 59:
                    raise ValueError(f"Invalid timezone offset in datetime: {token!r}")
            return ("_toml_datetime", token)
        raise ValueError(f"Invalid TOML scalar value: {token!r}")

    explicit_tables: set[int] = set()
    inline_tables: set[int] = set()
    dotted_tables: set[int] = set()
    aot_lists: set[int] = set()

    def _ensure_table(root_tbl: dict[str, Any], parts: list[str], *, via_dotted: bool = False) -> dict[str, Any]:
        cur: Any = root_tbl
        for part in parts:
            if isinstance(cur, list):
                cur = cur[-1]
            if id(cur) in inline_tables:
                raise ValueError(f"Cannot modify immutable inline table at {part!r}")
            nxt = cur.get(part)
            if nxt is None:
                nxt = {}
                cur[part] = nxt
                if via_dotted:
                    dotted_tables.add(id(nxt))
            elif isinstance(nxt, list):
                if via_dotted or id(nxt) not in aot_lists or not nxt or not isinstance(nxt[-1], dict):
                    raise ValueError(f"Conflicting table path at {part!r}")
                nxt = nxt[-1]
            elif not isinstance(nxt, dict):
                raise ValueError(f"Conflicting key {part!r}: already assigned a non-table value")
            elif via_dotted:
                if id(nxt) in explicit_tables:
                    raise ValueError(f"Cannot extend explicitly defined table {part!r} via dotted key")
                dotted_tables.add(id(nxt))
            cur = nxt
        if id(cur) in inline_tables:
            raise ValueError("Cannot modify immutable inline table")
        return cur

    def _set_nested(tbl: dict[str, Any], parts: list[str], val: Any) -> None:
        if id(tbl) in inline_tables:
            raise ValueError("Cannot modify immutable inline table")
        parent = _ensure_table(tbl, parts[:-1], via_dotted=True) if len(parts) > 1 else tbl
        last = parts[-1]
        if last in parent:
            raise ValueError(f"Duplicate key {last!r}")
        parent[last] = val

    def parse_inline_table() -> dict[str, Any]:
        nonlocal pos
        pos += 1
        tbl: dict[str, Any] = {}
        while True:
            skip_ws_inline()
            if pos >= n:
                raise ValueError("Unterminated inline table")
            if text[pos] == "}":
                pos += 1
                inline_tables.add(id(tbl))
                return tbl
            kpath = parse_key_path()
            skip_ws_inline()
            if pos >= n or text[pos] != "=":
                raise ValueError(f"Expected '=' in inline table near position {pos}")
            pos += 1
            val = parse_value()
            _set_nested(tbl, kpath, val)
            skip_ws_inline()
            if pos < n and text[pos] == ",":
                pos += 1
                skip_ws_inline()
                if pos < n and text[pos] == "}":
                    raise ValueError("Trailing comma is not allowed in TOML inline table")
                continue
            if pos < n and text[pos] == "}":
                pos += 1
                inline_tables.add(id(tbl))
                return tbl
            raise ValueError(f"Expected ',' or '}}' in inline table near position {pos}")

    root: dict[str, Any] = {}
    current_table: dict[str, Any] = root

    while True:
        skip_ws_and_comments()
        if pos >= n:
            break
        if text[pos] == "[":
            is_aot = text.startswith("[[", pos)
            pos += 2 if is_aot else 1
            kpath = parse_key_path()
            skip_ws_inline()
            closing = "]]" if is_aot else "]"
            if not text.startswith(closing, pos):
                raise ValueError(f"Expected {closing!r} near position {pos}")
            pos += len(closing)
            skip_ws_inline()
            if pos < n and text[pos] == "#":
                skip_comment()
            if pos < n and text[pos] != "\n":
                raise ValueError(f"Unexpected trailing characters after table header near position {pos}")
            if is_aot:
                parent = _ensure_table(root, kpath[:-1]) if len(kpath) > 1 else root
                if kpath[-1] not in parent:
                    arr: list[Any] = []
                    parent[kpath[-1]] = arr
                    aot_lists.add(id(arr))
                else:
                    arr = parent[kpath[-1]]
                    if not isinstance(arr, list) or id(arr) not in aot_lists:
                        raise ValueError(f"Conflicting array-of-tables key {kpath[-1]!r}")
                item: dict[str, Any] = {}
                arr.append(item)
                current_table = item
            else:
                parent = _ensure_table(root, kpath[:-1], via_dotted=False) if len(kpath) > 1 else root
                last = kpath[-1]
                if last not in parent:
                    target_tbl: dict[str, Any] = {}
                    parent[last] = target_tbl
                else:
                    existing = parent[last]
                    if not isinstance(existing, dict):
                        raise ValueError(f"Cannot redefine non-table key {kpath!r} as table")
                    if (
                        id(existing) in explicit_tables
                        or id(existing) in dotted_tables
                        or id(existing) in inline_tables
                    ):
                        raise ValueError(f"Duplicate or immutable table header {kpath!r}")
                    target_tbl = existing
                explicit_tables.add(id(target_tbl))
                current_table = target_tbl
            continue

        kpath = parse_key_path()
        skip_ws_inline()
        if pos >= n or text[pos] != "=":
            raise ValueError(f"Expected '=' after key near position {pos}")
        pos += 1
        val = parse_value()
        _set_nested(current_table, kpath, val)
        skip_ws_inline()
        if pos < n and text[pos] == "#":
            skip_comment()
        if pos < n and text[pos] != "\n":
            raise ValueError(f"Unexpected trailing characters after value near position {pos}")

    return root


def _load_toml(text: str) -> dict[str, Any]:
    if sys.version_info >= (3, 11):
        tomllib = importlib.import_module("tomllib")
        return tomllib.loads(text)
    return _parse_toml_fallback(text)


def _count_mise_run_lines(val: Any) -> int:
    if isinstance(val, str):
        return sum(1 for ln in val.splitlines() if ln.strip())
    if isinstance(val, list):
        return sum(_count_mise_run_lines(item) for item in val if isinstance(item, (str, list)))
    return 0


def _iter_mise_task_runs(prefix: str, node: Any) -> list[tuple[str, str, Any]]:
    found: list[tuple[str, str, Any]] = []
    if isinstance(node, (str, list)):
        if prefix:
            found.append((prefix, "run", node))
        return found
    if not isinstance(node, dict):
        return found
    is_task_table = bool(prefix) and any(k in MISE_TASK_META_KEYS for k in node)
    if is_task_table:
        for field in ("run", "run_windows"):
            if field in node:
                found.append((prefix, field, node[field]))
    for key, val in node.items():
        if prefix and (key in MISE_TASK_META_KEYS or key in MISE_TASK_NON_SUBTASK_DICT_KEYS):
            continue
        child_prefix = f"{prefix}.{key}" if prefix else str(key)
        if is_task_table:
            if isinstance(val, dict):
                found.extend(_iter_mise_task_runs(child_prefix, val))
        elif isinstance(val, (str, list, dict)):
            found.extend(_iter_mise_task_runs(child_prefix, val))
    return found


def validate_mise_toml_bytes(raw_bytes: bytes, *, max_lines: int = MAX_MISE_TASK_LINES) -> list[str]:
    """Validate mise.toml syntax and enforce <= max_lines per task run script."""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"Invalid mise.toml: not valid UTF-8 ({exc})."]
    try:
        data = _load_toml(text)
    except Exception as exc:
        return [f"Invalid mise.toml syntax: {exc}"]
    if not isinstance(data, dict):
        return ["Invalid mise.toml: top-level document must be a TOML table."]
    tasks = data.get("tasks")
    if tasks is None:
        return []
    if not isinstance(tasks, dict):
        return ["Invalid mise.toml: [tasks] must be a table."]

    errors: list[str] = []
    for task_name, field_name, run_val in _iter_mise_task_runs("", tasks):
        line_count = _count_mise_run_lines(run_val)
        if line_count > max_lines:
            errors.append(
                f"mise.toml task '{task_name}' ({field_name}) has {line_count} lines "
                f"(limit {max_lines}); move scripts longer than {max_lines} lines into scripts/ "
                "and invoke them in 1-2 lines from mise.toml."
            )
    return errors


def check_mise_toml_in_repo(repo_root: Path) -> tuple[bool, list[str]]:
    """Return (exists, errors) for <repo_root>/mise.toml."""
    real_root = repo_root.resolve()
    mise_path = real_root / "mise.toml"
    if not mise_path.exists() and not mise_path.is_symlink():
        return False, []
    if mise_path.is_symlink():
        return True, ["mise.toml must be a regular file, not a symlink."]
    if not mise_path.is_file():
        return True, ["Expected regular file at mise.toml, found a non-file."]
    try:
        raw = mise_path.read_bytes()
    except OSError as exc:
        return True, [f"Unreadable mise.toml: {exc}"]
    return True, validate_mise_toml_bytes(raw)


def find_root_layout_warnings(repo_root: Path) -> list[str]:
    """Warn about stray root-level shell scripts or deployment files that belong in scripts/ or deploy/."""
    real_root = repo_root.resolve()
    warnings: list[str] = []
    try:
        entries = sorted(real_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return warnings
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            continue
        name = entry.name
        low = name.lower()
        if low.endswith(".sh"):
            warnings.append(
                f"Root-level script '{name}' should live under scripts/ (keep repo root clean)."
            )
            continue
        if low in ROOT_DEPLOY_EXACT_NAMES or any(fnmatch.fnmatch(low, pat) for pat in ROOT_DEPLOY_GLOBS):
            warnings.append(
                f"Root-level deployment file '{name}' should live under deploy/ "
                "(unless required at root by hosting platform)."
            )
    return warnings


def find_agents_md_warnings(repo_root: Path) -> list[str]:
    """Emit a non-blocking soft warning when root AGENTS.md exceeds MAX_AGENTS_MD_LINES."""
    agents_md = repo_root.resolve() / "AGENTS.md"
    if not agents_md.is_file() or agents_md.is_symlink():
        return []
    try:
        line_count = len(agents_md.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return []
    if line_count > MAX_AGENTS_MD_LINES:
        return [
            f"AGENTS.md has {line_count} lines (recommended <= {MAX_AGENTS_MD_LINES}); "
            "codify checkable rules into tests/linters/hooks and keep AGENTS.md thin."
        ]
    return []


def check_diff_hygiene(
    repo: Path,
    base_ref: str,
    protected_patterns: list[str],
    *,
    head_ref: str = "HEAD",
) -> tuple[list[str], list[str]]:
    """Return (hard_errors, warnings) for diff between base_ref and head_ref."""
    errors: list[str] = []
    warnings: list[str] = []

    # Only inspect paths present in candidate tree (ACMRT); pure deletions (e.g. removing leaked .env) are allowed.
    changed_files = [
        os.fsdecode(raw_f)
        for raw_f in git_raw(
            repo, "diff", "--name-only", "--diff-filter=ACMRT", "-z", f"{base_ref}...{head_ref}"
        ).stdout.split(b"\0")
        if raw_f
    ]
    for rel in changed_files:
        parts = rel.split("/")
        parts_low = [p.lower() for p in parts]
        if parts_low[0] == WORKFLOW_DIR_NAME:
            errors.append(f"Temporary workflow file committed in diff: {rel}")
        for part_low in parts_low:
            if any(fnmatch.fnmatch(part_low, pat.lower()) for pat in HARD_PROTECTED_GLOBS):
                errors.append(f"Secret/env file committed in diff: {rel}")
        for pat in protected_patterns:
            pat_low = pat.lower()
            if pat_low not in HARD_PROTECTED_GLOBS and (
                fnmatch.fnmatch(rel.lower(), pat_low) or fnmatch.fnmatch(parts_low[-1], pat_low)
            ):
                warnings.append(f"Protected-pattern file modified in diff: {rel}")

        blob_size = git(repo, "cat-file", "-s", f"{head_ref}:{rel}", check=False)
        if blob_size.returncode == 0 and blob_size.stdout.strip().isdigit():
            size = int(blob_size.stdout.strip())
            if size >= LARGE_FILE_WARN_BYTES:
                warnings.append(f"Large file in diff ({format_bytes(size)}): {rel}")

    # Check for real unresolved git conflict markers in added lines per file (bytes-safe, immune to quoting/diff prefixes).
    # Fast pre-filter across the full diff; only if all 3 marker types appear anywhere, verify per NUL-delimited file path.
    def _scan_conflict_markers(patch_bytes: bytes) -> set[str]:
        found: set[str] = set()
        for raw_line in patch_bytes.splitlines():
            if not raw_line.startswith(b"+") or raw_line.startswith(b"+++"):
                continue
            content = raw_line[1:].rstrip(b"\r")
            if content.startswith(b"<<<<<<< "):
                found.add("start")
            elif content == b"=======":
                found.add("mid")
            elif content.startswith(b">>>>>>> "):
                found.add("end")
            if len(found) == 3:
                break
        return found

    diff_bytes = git_raw(
        repo,
        "-c",
        "core.quotepath=false",
        "-c",
        "diff.noprefix=false",
        "-c",
        "diff.mnemonicPrefix=false",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--unified=0",
        f"{base_ref}...{head_ref}",
    ).stdout
    if {"start", "mid", "end"}.issubset(_scan_conflict_markers(diff_bytes)):
        for rel in changed_files:
            per_file_bytes = git_raw(
                repo,
                "-c",
                "core.quotepath=false",
                "-c",
                "diff.noprefix=false",
                "-c",
                "diff.mnemonicPrefix=false",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--unified=0",
                f"{base_ref}...{head_ref}",
                "--",
                rel,
            ).stdout
            if {"start", "mid", "end"}.issubset(_scan_conflict_markers(per_file_bytes)):
                errors.append(f"Unresolved conflict markers found in {rel}")

    return errors, warnings


def emit_output(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for key, value in payload.items():
        if isinstance(value, (dict, list)):
            print(f"{key}: {json.dumps(value, ensure_ascii=False)}")
        else:
            print(f"{key}: {value}")


# --- Subcommands ---


def cmd_start(args: argparse.Namespace) -> int:
    current_root, main_root = resolve_repo_roots(Path(args.repo).resolve())
    cfg, cfg_path = load_config(current_root, main_root)
    default_branch = cfg["default_branch"]
    remote = cfg["remote"]

    branch = args.branch.strip()
    if branch == default_branch:
        raise WorkflowError(f"Feature branch cannot be named '{default_branch}'.")
    if git(main_root, "check-ref-format", "--branch", branch, check=False).returncode != 0:
        raise WorkflowError(f"Invalid Git branch name: '{branch}'.")
    if branch_exists(main_root, branch):
        raise WorkflowError(f"Branch '{branch}' already exists.")
    if not has_commits(main_root):
        raise WorkflowError(
            f"Repository has no commits yet. Create an initial commit on '{default_branch}' first."
        )

    base_ref, notes = sync_local_default_branch(
        main_root,
        default_branch,
        remote,
        fetch=not args.no_fetch,
        fetch_default_only=True,
    )
    if cfg["main_policy"] == "pr" and remote_exists(main_root, remote):
        if remote_branch_exists(main_root, remote, default_branch):
            base_ref = f"{remote}/{default_branch}"

    mode = args.mode or cfg["workspace_mode"]
    if mode not in VALID_WORKSPACE_MODES:
        raise WorkflowError(f"Invalid mode '{mode}'.")

    # Decide workspace strategy in auto mode:
    # Single task (main worktree is cleanly on default_branch) -> in-place branch;
    # Dirty main worktree or another feature branch currently active -> isolated worktree.
    resolved_mode = mode
    if mode == "auto":
        on_default = current_branch(main_root) == default_branch
        resolved_mode = "branch" if (on_default and is_clean(main_root)) else "worktree"

    stale = merged_stale_branches(main_root, default_branch)
    if stale:
        notes.append(f"Merged branches ready for cleanup: {', '.join(stale)}")
    if cfg_path is None:
        notes.append("No .agents/workflow.json found; using defaults. Run z-init to initialize.")

    base_sha = resolve_base_commit(main_root, base_ref, default_branch, remote)
    # Record repo-local trusted default branch when starting cleanly from that default branch.
    if current_branch(main_root) == default_branch:
        git(main_root, "config", "--local", "devworkflow.defaultBranch", default_branch, check=False)

    if resolved_mode == "branch":
        if not is_clean(main_root):
            raise WorkflowError(
                f"Main worktree ({main_root}) has uncommitted changes; use '--mode worktree' or clean it first."
            )
        git(main_root, "switch", "-c", branch, base_sha)
        workspace_path = main_root
    else:
        wt_root = resolve_worktree_root(main_root, cfg["worktree_root"])
        wt_root.mkdir(parents=True, exist_ok=True)
        slug = slugify_branch(branch)
        candidate = wt_root / slug
        suffix = 2
        while candidate.exists():
            candidate = wt_root / f"{slug}-{suffix}"
            suffix += 1
        git(main_root, "worktree", "add", "-b", branch, str(candidate), base_sha)
        workspace_path = candidate.resolve()

    emit_output(
        {
            "action": "start",
            "branch": branch,
            "base_ref": base_ref,
            "base_sha": base_sha,
            "mode": resolved_mode,
            "main_policy": cfg["main_policy"],
            "workspace": str(workspace_path),
            "notes": notes,
        },
        as_json=args.json,
    )
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    current_root, main_root = resolve_repo_roots(Path(args.repo).resolve())
    cfg, _ = load_config(current_root, main_root)
    default_branch = cfg["default_branch"]
    remote = cfg["remote"]

    branch = current_branch(current_root)
    if not branch or branch == default_branch:
        raise WorkflowError(f"Run 'sync' from a feature branch (currently on '{branch or 'HEAD'}').")
    if not is_clean(current_root):
        raise WorkflowError("Working tree has uncommitted changes. Commit or stash before sync.")

    base_ref, notes = sync_local_default_branch(
        main_root,
        default_branch,
        remote,
        fetch=not args.no_fetch,
        fetch_default_only=True,
    )
    if cfg["main_policy"] == "pr" and remote_exists(main_root, remote):
        if remote_branch_exists(main_root, remote, default_branch):
            base_ref = f"{remote}/{default_branch}"

    base_sha = resolve_base_commit(current_root, base_ref, default_branch, remote)
    old_head = git(current_root, "rev-parse", "HEAD").stdout.strip()
    mb_proc = git(current_root, "merge-base", base_sha, old_head, check=False)
    old_mb = mb_proc.stdout.strip() if mb_proc.returncode == 0 else ""

    # Under squash, if base_sha is already an ancestor of HEAD, no rebase is needed (preserves merge commits intact).
    if cfg["merge_strategy"] == "squash" and is_ancestor(current_root, base_sha, old_head):
        notes.append(f"Branch '{branch}' already contains '{base_ref}'; no rebase needed.")
        emit_output(
            {
                "action": "sync",
                "branch": branch,
                "base_ref": base_ref,
                "head_sha": old_head,
                "notes": notes,
            },
            as_json=args.json,
        )
        return 0

    merge_range = f"{old_mb}..{old_head}" if old_mb else old_head
    merges = [
        ln.strip()
        for ln in git(current_root, "rev-list", "--merges", merge_range).stdout.splitlines()
        if ln.strip()
    ]
    if merges:
        evil_hits: list[str] = []
        for m_sha in merges:
            cc_proc = git_raw(
                current_root, "diff-tree", "--cc", "--no-commit-id", "-r", "--name-only", "-z", m_sha, check=False
            )
            if cc_proc.returncode == 0 and cc_proc.stdout:
                m_files = [os.fsdecode(p) for p in cc_proc.stdout.split(b"\0") if p]
                if m_files:
                    preview = ", ".join(m_files[:5])
                    more = f" (+{len(m_files) - 5} more)" if len(m_files) > 5 else ""
                    evil_hits.append(f"{m_sha[:12]}: {preview}{more}")
        if evil_hits:
            raise WorkflowError(
                f"Refusing to rebase '{branch}': merge commit(s) introduce merge-only changes that Git rebase "
                f"would silently drop ({'; '.join(evil_hits)}). Commit those changes in a regular commit "
                "(or squash/cherry-pick) before running 'workflow.py sync'."
            )

    expected_tree = ""
    if merges and old_mb:
        mt_proc = git(
            current_root,
            "merge-tree",
            "--write-tree",
            f"--merge-base={old_mb}",
            base_sha,
            old_head,
            check=False,
        )
        if mt_proc.returncode == 0 and mt_proc.stdout.strip():
            expected_tree = mt_proc.stdout.strip().splitlines()[0].strip()

    if cfg["merge_strategy"] == "rebase-ff":
        proc = git(current_root, "-c", "rebase.rebaseMerges=false", "rebase", base_sha, check=False)
    else:
        proc = git(current_root, "rebase", base_sha, check=False)
    if proc.returncode != 0:
        raise WorkflowError(
            f"Rebase onto '{base_ref}' paused due to conflicts. Resolve conflicts then run 'git rebase --continue' (or 'git rebase --abort').\n{proc.stderr.strip()}"
        )

    new_head = git(current_root, "rev-parse", "HEAD").stdout.strip()
    if expected_tree:
        new_tree = git(current_root, "rev-parse", "HEAD^{tree}").stdout.strip()
        if new_tree != expected_tree:
            lost_raw = git_raw(current_root, "diff", "--name-only", "-z", new_tree, expected_tree, check=False).stdout
            lost_files = [os.fsdecode(p) for p in lost_raw.split(b"\0") if p]
            git(current_root, "reset", "--hard", old_head)
            preview = ", ".join(lost_files[:10]) if lost_files else "tree mismatch"
            raise WorkflowError(
                f"Safety halt: rebase would have dropped merge-only changes ({preview}); "
                f"rolled back '{branch}' to {old_head[:12]}."
            )
    emit_output(
        {
            "action": "sync",
            "branch": branch,
            "base_ref": base_ref,
            "head_sha": new_head,
            "notes": notes,
        },
        as_json=args.json,
    )
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    current_root, main_root = resolve_repo_roots(Path(args.repo).resolve())
    cfg, _ = load_config(current_root, main_root)
    default_branch = cfg["default_branch"]
    remote = cfg["remote"]

    branch = current_branch(current_root)
    errors: list[str] = []
    warnings: list[str] = []

    if not branch or branch == default_branch:
        errors.append(f"Must be on a feature branch (currently on '{branch or 'HEAD'}').")
    dirty = dirty_entries(current_root)
    if dirty:
        errors.append(f"Working tree is dirty ({len(dirty)} uncommitted item(s)).")

    base_ref = default_branch
    if cfg["main_policy"] == "pr" and remote_exists(main_root, remote):
        if remote_branch_exists(main_root, remote, default_branch):
            base_ref = f"{remote}/{default_branch}"

    ahead = 0
    if branch and branch != default_branch:
        base_sha = resolve_base_commit(current_root, base_ref, default_branch, remote)
        if not is_ancestor(current_root, base_sha, "HEAD"):
            errors.append(
                f"Branch '{branch}' is behind '{base_ref}'. Run 'workflow.py sync' and re-verify before merge."
            )
        ahead = commits_ahead(current_root, base_sha, "HEAD")
        if ahead == 0:
            errors.append(f"Branch '{branch}' has no commits ahead of '{base_ref}'.")
        if cfg["merge_strategy"] == "rebase-ff":
            merge_commits = git(current_root, "rev-list", "--merges", f"{base_sha}..HEAD").stdout.strip()
            if merge_commits:
                errors.append(
                    f"Branch '{branch}' contains merge commit(s) incompatible with linear merge_strategy='rebase-ff'. "
                    "Run 'workflow.py sync' to linearize history."
                )
        diff_errs, diff_warns = check_diff_hygiene(
            current_root, base_sha, list(cfg["cleanup"].get("protected", []))
        )
        errors.extend(diff_errs)
        warnings.extend(diff_warns)

    _, mise_errs = check_mise_toml_in_repo(current_root)
    errors.extend(mise_errs)
    warnings.extend(find_root_layout_warnings(current_root))
    warnings.extend(find_agents_md_warnings(current_root))

    emit_output(
        {
            "action": "check",
            "ok": len(errors) == 0,
            "branch": branch,
            "base_ref": base_ref,
            "commits_ahead": ahead,
            "main_policy": cfg["main_policy"],
            "errors": errors,
            "warnings": warnings,
        },
        as_json=args.json,
    )
    return 0 if not errors else 1


def _github_repo_slug_from_remote(repo: Path, remote: str) -> str | None:
    proc = git(repo, "remote", "get-url", remote, check=False)
    if proc.returncode != 0:
        return None
    url = proc.stdout.strip()
    if not url:
        return None
    patterns = (
        r"^git@([^:/]+):([^/]+/[^/]+?)(?:\.git)?/?$",
        r"^https?://(?:[^@/]+@)?([^:/]+)(?::\d+)?/([^/]+/[^/]+?)(?:\.git)?/?$",
        r"^ssh://(?:[^@/]+@)?([^:/]+)(?::\d+)?/([^/]+/[^/]+?)(?:\.git)?/?$",
    )
    for pat in patterns:
        m = re.match(pat, url)
        if m:
            host, slug = m.group(1).lower(), m.group(2)
            if host == "github.com":
                return slug
            if "." in host:
                return f"{host}/{slug}"
    return None


def trees_equal(repo: Path, commit_a: str, commit_b: str) -> bool:
    """Compare Git tree OIDs directly (immune to diff.ignoreSubmodules / textconv filters)."""
    ta = git(repo, "rev-parse", f"{commit_a}^{{tree}}", check=False)
    tb = git(repo, "rev-parse", f"{commit_b}^{{tree}}", check=False)
    return ta.returncode == 0 and tb.returncode == 0 and ta.stdout.strip() == tb.stdout.strip()


def is_valid_commit_oid(repo: Path, oid: str) -> bool:
    """Return True only if oid is a full 40/64-char hex SHA resolving to a local Git commit object."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid.lower()):
        return False
    proc = git(repo, "cat-file", "-t", oid, check=False)
    return proc.returncode == 0 and proc.stdout.strip() == "commit"


def verify_clean_checkout(checkout: Path, expected: str) -> None:
    if not (checkout / ".git").exists() or git(checkout, "rev-parse", "HEAD").stdout.strip() != expected:
        raise WorkflowError(f"Expected {expected} checked out at {checkout}.")
    status = git_raw(checkout, "--no-optional-locks", "status", "--porcelain=v1", "-z",
                     "--untracked-files=all", "--ignore-submodules=none")
    if status.stdout:
        raise WorkflowError(f"Candidate checkout has pending changes: {checkout}")


def verify_required_submodule(repo: Path, sha: str, path: str, verified: dict[str, str]) -> None:
    """Follow gitlinks across repository boundaries and verify each actual checkout."""
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise WorkflowError(f"Expected a repo-relative submodule path: {path!r}")
    checkout = repo
    local_parts = []
    for index, part in enumerate(parts):
        local_parts.append(part)
        local_path = "/".join(local_parts)
        entry = git_raw(checkout, "--literal-pathspecs", "ls-tree", "-z", sha, "--", local_path).stdout
        metadata, _, raw_path = entry.partition(b"\t")
        if raw_path == os.fsencode(local_path) + b"\0":
            if metadata.startswith(b"040000 tree ") and index < len(parts) - 1:
                continue
            if metadata.startswith(b"160000 commit "):
                sha = metadata.split()[2].decode("ascii")
                checkout = checkout / local_path
                key = "/".join(parts[:index + 1])
                if key not in verified:
                    verify_clean_checkout(checkout, sha)
                    verified[key] = sha
                local_parts = []
                continue
        raise WorkflowError(f"Required path is not a submodule in the candidate: {path!r}")


def cmd_verify_candidate(args: argparse.Namespace) -> int:
    """Bind a review or test run to its exact checkout, including the gitlinks it needs."""
    overrides = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")
    active = [key for key in overrides if key in os.environ]
    if active:
        raise WorkflowError(f"Unset {', '.join(active)} to verify the checkout selected by --repo.")
    start = Path(args.repo).resolve()
    repo = Path(os.fsdecode(git_raw(start, "rev-parse", "--show-toplevel").stdout.rstrip(b"\n")))
    base, sha = args.base.lower(), args.sha.lower()
    if not all(is_valid_commit_oid(repo, oid) for oid in (base, sha)):
        raise WorkflowError("--base and --sha must be full commit object IDs.")
    if not is_ancestor(repo, base, sha):
        raise WorkflowError("Review base is not an ancestor of the candidate.")

    # With rename detection disabled the raw diff is a sequence of (header, literal path) pairs.
    delta = git_raw(repo, "diff-tree", "-r", "--no-commit-id", "--raw", "--no-abbrev",
                    "--no-renames", "--ignore-submodules=none", "-z", base, sha).stdout.split(b"\0")
    gitlinks = {}
    for header, path in zip(delta[::2], delta[1::2]):
        _, mode, _, new_oid, _ = header.split()
        if mode == b"160000":
            gitlinks[os.fsdecode(path)] = new_oid.decode("ascii")
    verify_clean_checkout(repo, sha)
    for path, oid in gitlinks.items():
        verify_clean_checkout(repo / path, oid)
    for path in args.require_submodule:
        if path not in gitlinks:
            verify_required_submodule(repo, sha, path, gitlinks)
    emit_output({"action": "verify-candidate", "ok": True, "base": base, "sha": sha,
                 "submodules": gitlinks}, as_json=args.json)
    return 0


def detect_remote_pr_merged(
    main_root: Path,
    branch: str,
    default_branch: str,
    remote: str,
    *,
    confirm_pr_merged: bool,
    branch_sha: str | None = None,
    dry_run: bool = False,
    no_fetch: bool = False,
) -> str | None:
    """Return merge proof string if branch is proven merged into remote/default_branch, else None."""
    rem_default_ref = f"refs/remotes/{remote}/{default_branch}"
    rem_default_sha = ""
    if dry_run and not no_fetch:
        ls_proc = git(
            main_root, "ls-remote", "--heads", remote, f"refs/heads/{default_branch}", check=False
        )
        if ls_proc.returncode != 0:
            raise WorkflowError(
                f"Failed to query remote '{remote}' for '{default_branch}' during dry-run: {ls_proc.stderr.strip()}"
            )
        if not ls_proc.stdout.strip():
            # Remote default branch does not exist on remote -> do NOT trust stale cached tracking ref.
            if confirm_pr_merged:
                return "user-confirmed"
            return None
        cand_sha = ls_proc.stdout.strip().split()[0]
        cached_sha = ""
        if remote_branch_exists(main_root, remote, default_branch):
            cached_sha = git(main_root, "rev-parse", f"{rem_default_ref}^{{commit}}").stdout.strip()
        if is_valid_commit_oid(main_root, cand_sha):
            rem_default_sha = cand_sha
        elif cand_sha != cached_sha:
            # Remote default branch moved to an unfetched commit: do NOT trust stale cached tracking ref.
            if confirm_pr_merged:
                return "user-confirmed"
            return None
    if not rem_default_sha:
        if not remote_branch_exists(main_root, remote, default_branch):
            return None
        rem_default_sha = git(main_root, "rev-parse", f"{rem_default_ref}^{{commit}}").stdout.strip()
    local_branch_sha = (
        branch_sha
        or git(main_root, "rev-parse", f"refs/heads/{branch}^{{commit}}").stdout.strip()
    )
    if is_ancestor(main_root, local_branch_sha, rem_default_sha):
        return "ancestor"
    if trees_equal(main_root, local_branch_sha, rem_default_sha):
        return "tree-match"
    if shutil.which("gh"):
        gh_cmd = [
            "gh",
            "pr",
            "list",
            "--head",
            branch,
            "--base",
            default_branch,
            "--state",
            "merged",
            "--limit",
            "20",
            "--json",
            "number,headRefOid,mergeCommit,baseRefName,headRefName",
        ]
        repo_slug = _github_repo_slug_from_remote(main_root, remote)
        if repo_slug:
            gh_cmd.extend(["--repo", repo_slug])
        proc = run_cmd(gh_cmd, cwd=main_root, check=False)
        if proc.returncode == 0:
            try:
                prs = json.loads(proc.stdout or "[]")
                if isinstance(prs, list):
                    for pr in prs:
                        if not isinstance(pr, dict):
                            continue
                        pr_head_oid = str(pr.get("headRefOid") or "").strip()
                        if pr_head_oid != local_branch_sha:
                            continue
                        pr_base = str(pr.get("baseRefName") or "").strip()
                        if pr_base and pr_base != default_branch:
                            continue
                        pr_head_name = str(pr.get("headRefName") or "").strip()
                        if pr_head_name and pr_head_name != branch:
                            continue
                        merge_commit = pr.get("mergeCommit")
                        merge_oid = (
                            str(merge_commit.get("oid") or "").strip()
                            if isinstance(merge_commit, dict)
                            else ""
                        )
                        if (
                            merge_oid
                            and is_valid_commit_oid(main_root, merge_oid)
                            and is_ancestor(main_root, merge_oid, rem_default_sha)
                        ):
                            return f"gh-pr-#{pr.get('number')}"
            except json.JSONDecodeError:
                pass
    if confirm_pr_merged:
        return "user-confirmed"
    return None


def cmd_pr(args: argparse.Namespace) -> int:
    current_root, main_root = resolve_repo_roots(Path(args.repo).resolve())
    cfg, _ = load_config(current_root, main_root)
    default_branch = cfg["default_branch"]
    remote = cfg["remote"]

    branch = current_branch(current_root)
    if not branch or branch == default_branch:
        raise WorkflowError(f"Run 'pr' from a feature branch (currently on '{branch or 'HEAD'}').")
    if not remote_exists(main_root, remote):
        raise WorkflowError(f"Remote '{remote}' is not configured.")
    if not is_clean(current_root):
        raise WorkflowError("Working tree is dirty. Commit changes before pushing PR.")

    remote_ref = f"refs/remotes/{remote}/{branch}"
    known_remote_sha = ""
    if remote_branch_exists(current_root, remote, branch):
        known_remote_sha = git(current_root, "rev-parse", remote_ref).stdout.strip()

    base_ref, _ = sync_local_default_branch(
        main_root,
        default_branch,
        remote,
        fetch=not args.no_fetch,
        fetch_default_only=True,
    )
    if remote_branch_exists(main_root, remote, default_branch):
        base_ref = f"{remote}/{default_branch}"
    base_sha = resolve_base_commit(current_root, base_ref, default_branch, remote)
    if not is_ancestor(current_root, base_sha, "HEAD"):
        raise WorkflowError(
            f"Branch '{branch}' is behind '{base_ref}'. Run 'workflow.py sync' and re-verify first."
        )
    if commits_ahead(current_root, base_sha, "HEAD") == 0:
        raise WorkflowError(f"Branch '{branch}' has no commits ahead of '{base_ref}'.")

    diff_errs, diff_warns = check_diff_hygiene(
        current_root, base_sha, list(cfg["cleanup"].get("protected", []))
    )
    _, mise_errs = check_mise_toml_in_repo(current_root)
    diff_errs.extend(mise_errs)
    if diff_errs:
        raise WorkflowError("Diff hygiene check failed:\n- " + "\n- ".join(diff_errs))

    if args.force_with_lease:
        push_proc = git(
            current_root,
            "push",
            f"--force-with-lease=refs/heads/{branch}:{known_remote_sha}",
            "-u",
            remote,
            f"refs/heads/{branch}:refs/heads/{branch}",
            check=False,
        )
        if push_proc.returncode != 0:
            expected_label = known_remote_sha[:12] if known_remote_sha else "<absent>"
            raise WorkflowError(
                f"Safe force-push rejected for '{remote}/{branch}' (expected remote tip {expected_label}). "
                f"Remote branch may contain unmerged collaborator commits; fetch and inspect '{remote}/{branch}' first.\n"
                f"{push_proc.stderr.strip()}"
            )
        push_mode = "force-with-lease"
    else:
        if known_remote_sha and not is_ancestor(current_root, known_remote_sha, "HEAD"):
            raise WorkflowError(
                f"Branch '{branch}' has diverged from '{remote}/{branch}' ({known_remote_sha[:12]}), "
                "likely after rebasing via 'workflow.py sync'. Confirm no collaborator commits will be "
                f"overwritten, then re-run 'workflow.py pr --force-with-lease'."
            )
        push_proc = git(
            current_root, "push", "-u", remote, f"refs/heads/{branch}:refs/heads/{branch}", check=False
        )
        if push_proc.returncode != 0:
            raise WorkflowError(
                f"Push to '{remote}/{branch}' rejected (non-fast-forward or remote error). "
                f"Fetch and inspect '{remote}/{branch}'; if you intentionally rebased without unmerged remote commits, "
                f"re-run 'workflow.py pr --force-with-lease'.\n{push_proc.stderr.strip()}"
            )
        push_mode = "fast-forward"

    pr_url: str | None = None
    pr_status = "pushed"
    if shutil.which("gh"):
        repo_slug = _github_repo_slug_from_remote(main_root, remote)
        list_cmd = [
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--head",
            branch,
            "--base",
            default_branch,
            "--limit",
            "20",
            "--json",
            "number,url,state,headRefName,baseRefName,isCrossRepository,headRepository,headRepositoryOwner",
        ]
        if repo_slug:
            list_cmd.extend(["--repo", repo_slug])
        target_owner_repo = ""
        if repo_slug:
            slug_parts = repo_slug.strip("/").split("/")
            if len(slug_parts) >= 2:
                target_owner_repo = f"{slug_parts[-2]}/{slug_parts[-1]}".lower()
        existing_open: dict[str, Any] | None = None
        listed = run_cmd(list_cmd, cwd=current_root, check=False)
        if listed.returncode == 0:
            try:
                prs = json.loads(listed.stdout or "[]")
                if isinstance(prs, list):
                    for item in prs:
                        if not isinstance(item, dict):
                            continue
                        st = str(item.get("state") or "").upper()
                        h_name = str(item.get("headRefName") or "")
                        b_name = str(item.get("baseRefName") or "")
                        if st != "OPEN" or h_name != branch or b_name != default_branch:
                            continue
                        if item.get("isCrossRepository") is True:
                            continue
                        head_repo = item.get("headRepository")
                        head_owner = item.get("headRepositoryOwner")
                        if target_owner_repo and isinstance(head_repo, dict):
                            hr_nwo = str(head_repo.get("nameWithOwner") or "").strip().lower()
                            if not hr_nwo and isinstance(head_owner, dict):
                                owner_login = str(head_owner.get("login") or "").strip()
                                repo_name = str(head_repo.get("name") or "").strip()
                                if owner_login and repo_name:
                                    hr_nwo = f"{owner_login}/{repo_name}".lower()
                            if hr_nwo and hr_nwo != target_owner_repo:
                                continue
                        existing_open = item
                        break
            except json.JSONDecodeError:
                pass
        if existing_open is not None:
            pr_url = str(existing_open.get("url") or "") or None
            pr_num = str(existing_open.get("number") or "")
            if (args.title is not None or args.body is not None) and (pr_num or pr_url):
                edit_cmd = ["gh", "pr", "edit", pr_num or str(pr_url)]
                if repo_slug:
                    edit_cmd.extend(["--repo", repo_slug])
                if args.title is not None:
                    edit_cmd.extend(["--title", args.title])
                if args.body is not None:
                    edit_cmd.extend(["--body", args.body])
                run_cmd(edit_cmd, cwd=current_root, check=True)
            pr_status = "updated (OPEN)"
        else:
            title = args.title or git(current_root, "log", "-1", "--format=%s").stdout.strip()
            body = args.body or ""
            gh_args = [
                "gh",
                "pr",
                "create",
                "--base",
                default_branch,
                "--head",
                branch,
                "--title",
                title,
                "--body",
                body,
            ]
            if repo_slug:
                gh_args.extend(["--repo", repo_slug])
            if args.draft:
                gh_args.append("--draft")
            created = run_cmd(gh_args, cwd=current_root, check=True)
            pr_url = created.stdout.strip().splitlines()[-1] if created.stdout.strip() else None
            pr_status = "created"

    emit_output(
        {
            "action": "pr",
            "branch": branch,
            "base": default_branch,
            "remote": remote,
            "push_mode": push_mode,
            "status": pr_status,
            "pr_url": pr_url,
            "warnings": diff_warns,
        },
        as_json=args.json,
    )
    return 0


def _matches_user_protected_file(rel_posix: str, extra_protected: list[str]) -> bool:
    """Return True if rel_posix matches hard-protected names/globs (.env*, AGENTS.md, CLAUDE.md, .agents, .githooks) or cleanup.protected."""
    rel_low = norm_unicode_rel(rel_posix).strip("/").lower()
    if not rel_low or rel_low == ".":
        return False
    parts_low = rel_low.split("/")
    for part in parts_low:
        if part in HARD_PROTECTED_NAMES:
            return True
        if any(fnmatch.fnmatch(part, pat.lower()) for pat in HARD_PROTECTED_GLOBS):
            return True
    prefixes_low = ["/".join(parts_low[: idx + 1]) for idx in range(len(parts_low))]
    for pat in extra_protected:
        pat_clean = norm_unicode_rel(pat).strip("/").lower()
        if not pat_clean:
            continue
        if (
            fnmatch.fnmatch(rel_low, pat_clean)
            or rel_low.startswith(f"{pat_clean}/")
            or fnmatch.fnmatch(parts_low[-1], pat_clean)
            or any(fnmatch.fnmatch(part, pat_clean) for part in parts_low)
            or any(fnmatch.fnmatch(pref, pat_clean) for pref in prefixes_low)
        ):
            return True
    return False


def _find_untracked_protected_files(branch_wt: Path, cfg: dict[str, Any]) -> list[str]:
    """Find untracked or gitignored protected files (e.g. .env*) that worktree removal would destroy."""
    real_wt = branch_wt.resolve()
    tracked = tracked_files_set(branch_wt)
    ci = is_repo_case_insensitive(branch_wt)
    tracked_nfc = {norm_unicode_rel(t) for t in tracked}
    tracked_low = {t.lower() for t in tracked_nfc} if ci else set()
    extra_protected = list(cfg["cleanup"].get("protected", []))
    found: list[str] = []

    def is_tracked_path(rel_path: str) -> bool:
        nfc = norm_unicode_rel(rel_path)
        return rel_path in tracked or nfc in tracked_nfc or (ci and nfc.lower() in tracked_low)

    for dirpath, dirnames, filenames in os.walk(real_wt, followlinks=False):
        cur_dir = Path(dirpath)
        if cur_dir == real_wt:
            dirnames[:] = [d for d in sorted(dirnames) if d != ".git"]
        else:
            dirnames.sort()
        for name in sorted(filenames):
            if cur_dir == real_wt and name.lower() == ".git":
                continue
            p = cur_dir / name
            rel = p.relative_to(real_wt).as_posix()
            if not is_tracked_path(rel) and _matches_user_protected_file(rel, extra_protected):
                found.append(rel)
        for name in list(dirnames):
            p = cur_dir / name
            if p.is_symlink():
                rel = p.relative_to(real_wt).as_posix()
                if not is_tracked_path(rel) and _matches_user_protected_file(rel, extra_protected):
                    found.append(rel)
    return found


def _find_untracked_nested_git_repos(branch_wt: Path) -> list[str]:
    """Find untracked nested normal or bare Git repositories inside branch_wt that worktree removal would destroy."""
    real_wt = branch_wt.resolve()
    tracked_subs = {norm_unicode_rel(p).strip("/") for p in tracked_submodule_paths(branch_wt)}
    ci = is_repo_case_insensitive(branch_wt)
    tracked_subs_low = {p.lower() for p in tracked_subs} if ci else set()
    found: list[str] = []

    for dirpath, dirnames, _ in os.walk(real_wt, followlinks=False):
        cur_dir = Path(dirpath)
        keep: list[str] = []
        for name in sorted(dirnames):
            if cur_dir == real_wt and name == ".git":
                continue
            child = cur_dir / name
            if child.is_symlink():
                continue
            if is_git_repo_dir(child):
                rel = norm_unicode_rel(child.relative_to(real_wt).as_posix()).strip("/")
                is_tracked_sub = rel in tracked_subs or (ci and rel.lower() in tracked_subs_low)
                if not is_tracked_sub:
                    found.append(rel)
                continue
            keep.append(name)
        dirnames[:] = keep
    return found


def _glob_parts_match(path_parts: tuple[str, ...], pat_parts: tuple[str, ...]) -> bool:
    """Match normalized lowercase POSIX path segments against glob segments (supporting '**')."""
    memo: dict[tuple[int, int], bool] = {}

    def dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if j == len(pat_parts):
            res = i == len(path_parts)
        elif pat_parts[j] == "**":
            res = dp(i, j + 1) or (i < len(path_parts) and dp(i + 1, j))
        elif i == len(path_parts):
            res = False
        else:
            res = fnmatch.fnmatchcase(path_parts[i], pat_parts[j]) and dp(i + 1, j + 1)
        memo[key] = res
        return res

    return dp(0, 0)


def _find_unapproved_ignored_files(branch_wt: Path, cfg: dict[str, Any]) -> list[str]:
    """Find gitignored files in branch_wt outside cleanable artifact allowlists (prevents data loss on worktree removal)."""
    proc = git_raw(branch_wt, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", check=False)
    if proc.returncode != 0:
        raise WorkflowError(
            f"Safety halt: failed to enumerate ignored files in worktree ({branch_wt}): "
            f"{os.fsdecode(proc.stderr).strip()}"
        )
    cleanup_cfg = cfg["cleanup"]
    allow_patterns: list[str] = [
        f"{DEFAULT_RUNTIME_DIR}/",
        f"{DEFAULT_CACHE_DIR}/",
        *cleanup_cfg.get("always", []),
        *cleanup_cfg.get("cache", {}).get("targets", []),
    ]
    # Reclaim standard Node dependency directories on secondary worktree removal without deleting main's node_modules.
    if any(
        (branch_wt / marker).is_file()
        for marker in ("package.json", "pnpm-workspace.yaml", "yarn.lock", "package-lock.json")
    ):
        allow_patterns.append("**/node_modules/")

    ci = is_repo_case_insensitive(branch_wt)
    parsed_pats: list[tuple[tuple[str, ...], bool]] = []
    for raw_pat in allow_patterns:
        pat_str = str(raw_pat)
        if not is_safe_pattern(pat_str):
            continue
        dir_only = pat_str.endswith("/") or pat_str.endswith(os.sep)
        norm_pat = norm_unicode_rel(pat_str).strip("/")
        if ci:
            norm_pat = norm_pat.lower()
        segs = tuple(p for p in norm_pat.split("/") if p)
        if segs:
            parsed_pats.append((segs, dir_only))

    extra_protected = list(cleanup_cfg.get("protected", []))
    unapproved: list[str] = []
    for raw_p in proc.stdout.split(b"\0"):
        if not raw_p:
            continue
        rel = norm_unicode_rel(os.fsdecode(raw_p)).strip("/")
        if not rel:
            continue
        if _matches_user_protected_file(rel, extra_protected):
            unapproved.append(rel)
            continue
        rel_cmp = rel.lower() if ci else rel
        parts_cmp = tuple(p for p in rel_cmp.split("/") if p)
        allowed = False
        for pat_parts, dir_only in parsed_pats:
            max_idx = len(parts_cmp) - 1 if dir_only else len(parts_cmp)
            for idx in range(1, max_idx + 1):
                if _glob_parts_match(parts_cmp[:idx], pat_parts):
                    allowed = True
                    break
            if allowed:
                break
        if not allowed:
            unapproved.append(rel)
    return unapproved


def _find_nonempty_submodule_paths(branch_wt: Path) -> list[str]:
    """Return tracked submodule paths that are initialized OR contain any local files inside branch_wt."""
    real_wt = branch_wt.resolve()
    blocking: list[str] = []
    for sub in sorted(tracked_submodule_paths(branch_wt)):
        sub_path = real_wt / sub
        if sub_path.is_symlink():
            blocking.append(sub)
            continue
        if not sub_path.exists():
            continue
        if not sub_path.is_dir():
            blocking.append(sub)
            continue
        marker = sub_path / ".git"
        if marker.exists() or marker.is_symlink():
            blocking.append(sub)
            continue
        try:
            if any(sub_path.iterdir()):
                blocking.append(sub)
        except OSError:
            blocking.append(sub)
    return blocking


def _assert_managed_worktree(main_root: Path, branch_wt: Path, cfg: dict[str, Any]) -> None:
    """Ensure a secondary worktree lives strictly inside the managed project-local worktree_root and is removable."""
    real_main = main_root.resolve()
    resolved_wt = branch_wt.resolve()
    if resolved_wt == real_main:
        raise WorkflowError("Refusing to remove the main worktree.")
    managed_root = resolve_worktree_root(main_root, cfg["worktree_root"]).resolve()
    if (
        resolved_wt == managed_root
        or not resolved_wt.is_relative_to(managed_root)
        or has_symlink_ancestor(real_main, branch_wt, include_self=True)
    ):
        raise WorkflowError(
            f"Refusing to manage or remove worktree outside project-local root ({managed_root}): {branch_wt}. "
            "Remove legacy external worktrees manually via 'git worktree remove <path>' before finishing."
        )
    for wt in list_worktrees(main_root):
        other = Path(wt["path"]).resolve()
        if other == resolved_wt and wt.get("locked"):
            raise WorkflowError(
                f"Refusing to remove locked worktree ({branch_wt}); unlock it via 'git worktree unlock {branch_wt}' before finishing."
            )
        if other != resolved_wt and other.is_relative_to(resolved_wt):
            raise WorkflowError(
                f"Refusing to remove worktree ({branch_wt}): contains nested active worktree ({other})."
            )
    nonempty_subs = _find_nonempty_submodule_paths(branch_wt)
    if nonempty_subs:
        raise WorkflowError(
            f"Refusing to remove worktree ({branch_wt}): submodule path(s) are initialized or contain local files: "
            + ", ".join(nonempty_subs)
            + ". Move local files out and run 'git submodule deinit' before finishing."
        )
    nested_repos = _find_untracked_nested_git_repos(branch_wt)
    if nested_repos:
        raise WorkflowError(
            f"Refusing to remove worktree ({branch_wt}): contains untracked nested Git repository: "
            + ", ".join(nested_repos)
        )
    protected_hits = _find_untracked_protected_files(branch_wt, cfg)
    if protected_hits:
        raise WorkflowError(
            f"Refusing to remove worktree ({branch_wt}): untracked/ignored protected file(s) would be lost: "
            + ", ".join(protected_hits)
        )
    unapproved_ignored = _find_unapproved_ignored_files(branch_wt, cfg)
    if unapproved_ignored:
        preview = ", ".join(unapproved_ignored[:10])
        more = f" (+{len(unapproved_ignored) - 10} more)" if len(unapproved_ignored) > 10 else ""
        raise WorkflowError(
            f"Refusing to remove worktree ({branch_wt}): non-artifact gitignored file(s) would be lost: "
            f"{preview}{more}. Move them out or add build artifact patterns to cleanup.always/cache.targets."
        )


def _delete_verified_branch(main_root: Path, branch: str, expected_sha: str) -> None:
    """Atomically delete refs/heads/<branch> ONLY if it still points to expected_sha."""
    if find_branch_worktree(main_root, branch) is not None:
        raise WorkflowError(
            f"Safety halt: branch '{branch}' is still checked out in an active worktree; branch retained."
        )
    proc = git(main_root, "update-ref", "-d", f"refs/heads/{branch}", expected_sha, check=False)
    if proc.returncode != 0:
        raise WorkflowError(
            f"Safety halt: branch '{branch}' moved away from verified commit {expected_sha[:12]}; branch retained.\n"
            f"{proc.stderr.strip()}"
        )
    git(main_root, "config", "--remove-section", f"branch.{branch}", check=False)


def _remove_verified_worktree(main_root: Path, branch_wt: Path, cfg: dict[str, Any]) -> None:
    """Safely remove a merged secondary worktree without using destructive force blindly."""
    _assert_managed_worktree(main_root, branch_wt, cfg)
    tracked = tracked_files_set(branch_wt)
    case_insensitive = is_repo_case_insensitive(branch_wt)
    protected = list(cfg["cleanup"].get("protected", []))
    wt_exact, wt_subtrees = worktree_protected_paths(branch_wt, cfg)
    for rel_sub in (DEFAULT_RUNTIME_DIR, DEFAULT_CACHE_DIR):
        sub_dir = branch_wt / rel_sub
        if (
            sub_dir.exists()
            and not sub_dir.is_symlink()
            and not has_symlink_ancestor(branch_wt.resolve(), sub_dir, include_self=True)
        ):
            files_del, dirs_del, _ = plan_deletable_files(
                branch_wt,
                sub_dir,
                tracked,
                protected,
                protected_exact=wt_exact,
                protected_subtrees=wt_subtrees,
                case_insensitive=case_insensitive,
            )
            for f in files_del:
                f.unlink(missing_ok=True)
            for d in dirs_del:
                try:
                    d.rmdir()
                except OSError:
                    pass
    wf_dir = branch_wt / WORKFLOW_DIR_NAME
    if wf_dir.is_dir() and not wf_dir.is_symlink():
        try:
            wf_dir.rmdir()
        except OSError:
            pass
    if not is_clean(branch_wt, ignore_untracked_workflow=False):
        raise WorkflowError(
            f"Refusing to remove worktree ({branch_wt}): unexpected uncommitted files present."
        )
    # Git refuses non-forced removal whenever .gitmodules/submodule entries exist even after deinit.
    # Safe here because _assert_managed_worktree already verified unlocked, zero initialized submodules,
    # zero untracked nested repos, zero protected files, and zero unapproved ignored files.
    has_deinit_submodule_meta = bool(tracked_submodule_paths(branch_wt)) or (
        branch_wt / ".gitmodules"
    ).exists()
    remove_args = ["worktree", "remove"]
    if has_deinit_submodule_meta:
        remove_args.append("--force")
    remove_args.append(str(branch_wt))
    git(main_root, *remove_args)
    git(main_root, "worktree", "prune")


def cmd_finish(args: argparse.Namespace) -> int:
    current_root, main_root = resolve_repo_roots(Path(args.repo).resolve())
    # Trust main worktree's workflow.json so a candidate branch cannot alter its own merge policy or cleanup commands.
    cfg, _ = load_config(current_root, main_root, prefer_main=True)
    default_branch = cfg["default_branch"]
    remote = cfg["remote"]
    policy = cfg["main_policy"]
    strategy = args.strategy or cfg["merge_strategy"]

    if strategy not in VALID_MERGE_STRATEGIES:
        raise WorkflowError(f"Invalid merge strategy: {strategy}")

    branch = args.branch or current_branch(current_root)
    if not branch or branch == default_branch:
        raise WorkflowError(
            f"Specify a feature branch via '--branch <name>' or run inside the feature branch (currently on '{branch or 'HEAD'}')."
        )
    if not branch_exists(main_root, branch):
        raise WorkflowError(f"Branch '{branch}' does not exist.")

    branch_wt = find_branch_worktree(main_root, branch)
    main_cur = current_branch(main_root)
    if (
        (branch_wt is None or branch_wt.resolve() != main_root.resolve())
        and main_cur != default_branch
    ):
        raise WorkflowError(
            f"Main worktree ({main_root}) is currently checked out on '{main_cur or 'detached HEAD'}', "
            f"not '{default_branch}'. Refusing to switch another active workspace; switch main worktree to '{default_branch}' first."
        )
    if branch_wt is not None and branch_wt.resolve() != main_root.resolve():
        _assert_managed_worktree(main_root, branch_wt, cfg)
    if branch_wt is not None and not is_clean(branch_wt):
        raise WorkflowError(
            f"Feature worktree ({branch_wt}) has uncommitted changes. Commit or discard them first."
        )
    if not is_clean(main_root):
        raise WorkflowError(
            f"Main worktree ({main_root}) has uncommitted changes. Clean or stash them before finishing."
        )

    other_active_wts = [
        wt
        for wt in list_worktrees(main_root)
        if Path(wt["path"]).resolve() != main_root.resolve()
        and (branch_wt is None or Path(wt["path"]).resolve() != branch_wt.resolve())
    ]
    skip_shared_runtime = len(other_active_wts) > 0

    worktree_removed: str | None = None
    worktree_reclaimed_bytes = 0
    merged_sha: str | None = None
    proof = ""
    notes: list[str] = []

    branch_ref = f"refs/heads/{branch}"
    default_ref = f"refs/heads/{default_branch}"
    branch_sha = git(main_root, "rev-parse", f"{branch_ref}^{{commit}}").stdout.strip()

    if policy == "pr":
        if not remote_exists(main_root, remote):
            raise WorkflowError(
                f"main_policy=pr requires remote '{remote}', but no such remote exists."
            )
        if not args.no_fetch and not args.dry_run:
            # Fetch ONLY default_branch so other active feature branches keep their lease baselines intact.
            git(
                main_root,
                "fetch",
                remote,
                f"+refs/heads/{default_branch}:refs/remotes/{remote}/{default_branch}",
            )
        proof_hit = detect_remote_pr_merged(
            main_root,
            branch,
            default_branch,
            remote,
            confirm_pr_merged=args.confirm_pr_merged,
            branch_sha=branch_sha,
            dry_run=args.dry_run,
            no_fetch=args.no_fetch,
        )
        if not proof_hit:
            raise WorkflowError(
                f"main_policy=pr: branch '{branch}' is NOT proven merged into '{remote}/{default_branch}'. "
                "Push and merge the PR first (workflow.py pr), then re-run 'workflow.py finish'."
            )
        proof = proof_hit
        if args.dry_run:
            cleanup_report = execute_safe_cleanup(
                main_root,
                cfg,
                force_cache=args.clean_cache,
                dry_run=True,
                skip_shared_runtime=skip_shared_runtime,
            )
            emit_output(
                {
                    "action": "finish",
                    "dry_run": True,
                    "main_policy": policy,
                    "branch": branch,
                    "proof": proof,
                    "would_remove_worktree": str(branch_wt)
                    if branch_wt and branch_wt != main_root
                    else None,
                    "cleanup": cleanup_report,
                },
                as_json=args.json,
            )
            return 0

        if branch_wt is not None and branch_wt == main_root:
            git(main_root, "switch", default_branch)
        elif current_branch(main_root) != default_branch:
            git(main_root, "switch", default_branch)

        rem_default_ref = f"refs/remotes/{remote}/{default_branch}"
        rem_default_sha = git(main_root, "rev-parse", f"{rem_default_ref}^{{commit}}").stdout.strip()
        git(
            main_root,
            "merge",
            "--ff-only",
            rem_default_sha,
            env={"GIT_WORKFLOW_SKIP_POST_MERGE": "1"},
        )
        merged_sha = git(main_root, "rev-parse", f"{default_ref}^{{commit}}").stdout.strip()

        if branch_wt is not None and branch_wt != main_root:
            worktree_reclaimed_bytes = path_size_bytes(branch_wt)
            _remove_verified_worktree(main_root, branch_wt, cfg)
            worktree_removed = str(branch_wt)
        _delete_verified_branch(main_root, branch, branch_sha)
        if not args.no_fetch and remote_branch_exists(main_root, remote, branch):
            # Prune ONLY this finished branch's tracking ref if gone on remote (never touch other branches' leases).
            ls_done = git(
                main_root, "ls-remote", "--heads", remote, f"refs/heads/{branch}", check=False
            )
            if ls_done.returncode == 0 and not ls_done.stdout.strip():
                git(main_root, "update-ref", "-d", f"refs/remotes/{remote}/{branch}", check=False)

    else:
        # main_policy == "local": verify linear base & clean diff using pinned OIDs, merge, verify tree, remove branch/worktree.
        default_sha = git(main_root, "rev-parse", f"{default_ref}^{{commit}}").stdout.strip()
        already_merged_proof = ""
        if branch_sha != default_sha:
            if is_ancestor(main_root, branch_sha, default_sha):
                already_merged_proof = "ff-ancestor-already-merged"
            elif strategy == "squash" and trees_equal(main_root, branch_sha, default_sha):
                already_merged_proof = "squash-tree-match-already-merged"
        else:
            # Equal OID retry after an interrupted fast-forward: confirm via reflog that this branch
            # previously advanced from a strict ancestor AND default_branch advanced to this exact OID.
            b_log = git(main_root, "log", "-g", "--format=%H", branch_ref, check=False)
            d_log = git(main_root, "log", "-g", "--format=%H", default_ref, check=False)
            b_oids = [ln.strip() for ln in b_log.stdout.splitlines() if ln.strip()] if b_log.returncode == 0 else []
            d_oids = [ln.strip() for ln in d_log.stdout.splitlines() if ln.strip()] if d_log.returncode == 0 else []
            branch_had_own_commit = any(
                oid != branch_sha and is_valid_commit_oid(main_root, oid) and is_ancestor(main_root, oid, branch_sha)
                for oid in b_oids
            )
            default_advanced_to_sha = len(d_oids) >= 2 and d_oids[0] == default_sha and any(
                oid != default_sha and is_valid_commit_oid(main_root, oid) and is_ancestor(main_root, oid, default_sha)
                for oid in d_oids[1:]
            )
            if branch_had_own_commit and default_advanced_to_sha:
                already_merged_proof = "ff-ancestor-already-merged"

        ahead = 0
        commit_msg = args.message
        if not already_merged_proof:
            if not is_ancestor(main_root, default_sha, branch_sha):
                raise WorkflowError(
                    f"Branch '{branch}' is behind '{default_branch}'. Run 'workflow.py sync' and re-verify before finish."
                )
            ahead = commits_ahead(main_root, default_sha, branch_sha)
            if ahead == 0:
                raise WorkflowError(f"Branch '{branch}' has no commits ahead of '{default_branch}'.")
            if strategy == "rebase-ff":
                merge_commits = git(main_root, "rev-list", "--merges", f"{default_sha}..{branch_sha}").stdout.strip()
                if merge_commits:
                    raise WorkflowError(
                        f"Branch '{branch}' contains merge commit(s) incompatible with linear merge_strategy='rebase-ff'. "
                        "Run 'workflow.py sync' to linearize history."
                    )

            check_root = branch_wt if branch_wt is not None else main_root
            diff_errs, diff_warns = check_diff_hygiene(
                check_root,
                default_sha,
                list(cfg["cleanup"].get("protected", [])),
                head_ref=branch_sha,
            )
            # Enforce mise.toml <= 2-line task rule against the exact commit being merged.
            ls_mise = git_raw(main_root, "ls-tree", "-z", branch_sha, "--", "mise.toml", check=False)
            if ls_mise.returncode != 0:
                diff_errs.append(
                    f"Failed to inspect mise.toml at {branch_sha[:12]}: {os.fsdecode(ls_mise.stderr).strip()}"
                )
            elif ls_mise.stdout:
                entry = ls_mise.stdout.split(b"\0")[0]
                if b"\t" not in entry:
                    diff_errs.append(f"Unexpected ls-tree output for mise.toml at {branch_sha[:12]}.")
                else:
                    meta_parts = os.fsdecode(entry.split(b"\t", 1)[0]).split()
                    mise_mode = meta_parts[0] if meta_parts else ""
                    mise_oid = meta_parts[2] if len(meta_parts) >= 3 else ""
                    if mise_mode == "120000":
                        diff_errs.append("mise.toml must be a regular file, not a symlink.")
                    elif mise_mode not in {"100644", "100755"} or not mise_oid:
                        diff_errs.append(f"Expected regular file at mise.toml (got git mode {mise_mode!r}).")
                    else:
                        blob_proc = git_raw(main_root, "cat-file", "blob", mise_oid, check=False)
                        if blob_proc.returncode != 0:
                            diff_errs.append(
                                f"Failed to read mise.toml blob {mise_oid[:12]}: {os.fsdecode(blob_proc.stderr).strip()}"
                            )
                        else:
                            diff_errs.extend(validate_mise_toml_bytes(blob_proc.stdout))
            notes.extend(diff_warns)
            if diff_errs:
                raise WorkflowError("Diff hygiene check failed:\n- " + "\n- ".join(diff_errs))

            if strategy == "squash" and not commit_msg:
                if ahead == 1:
                    commit_msg = git(main_root, "log", "-1", "--format=%B", branch_sha).stdout.strip()
                else:
                    raise WorkflowError(
                        f"Branch '{branch}' has {ahead} commits; provide '--message \"<summary>\"' for squash merge."
                    )

        if args.dry_run:
            cleanup_report = execute_safe_cleanup(
                main_root,
                cfg,
                force_cache=args.clean_cache,
                dry_run=True,
                skip_shared_runtime=skip_shared_runtime,
            )
            emit_output(
                {
                    "action": "finish",
                    "dry_run": True,
                    "main_policy": policy,
                    "strategy": strategy,
                    "branch": branch,
                    "commits_ahead": ahead,
                    "proof": already_merged_proof or None,
                    "would_remove_worktree": str(branch_wt)
                    if branch_wt and branch_wt != main_root
                    else None,
                    "cleanup": cleanup_report,
                },
                as_json=args.json,
            )
            return 0

        if current_branch(main_root) != default_branch:
            git(main_root, "switch", default_branch)

        if already_merged_proof:
            merged_sha = default_sha
            proof = already_merged_proof
        else:
            merge_env = {
                "GIT_WORKFLOW_MERGE": "1",
                "GIT_WORKFLOW_SKIP_POST_MERGE": "1",
            }
            if strategy == "squash":
                git(main_root, "merge", "--squash", branch_sha, env=merge_env)
                staged_tree = git(main_root, "write-tree").stdout.strip()
                head_tree = git(main_root, "rev-parse", "HEAD^{tree}").stdout.strip()
                if staged_tree == head_tree:
                    raise WorkflowError(
                        f"Squash merge of '{branch}' produced an empty diff; aborting branch deletion."
                    )
                git(main_root, "commit", "-m", commit_msg, env=merge_env)
                merged_sha = git(main_root, "rev-parse", f"{default_ref}^{{commit}}").stdout.strip()
                # INVARIANT: prove exact tree OID equivalence before deleting branch/worktree.
                if not trees_equal(main_root, branch_sha, merged_sha):
                    raise WorkflowError(
                        f"Safety halt: '{default_branch}' tree does not match '{branch}' after squash; branch retained."
                    )
                proof = "squash-tree-match"
            else:
                git(main_root, "merge", "--ff-only", branch_sha, env=merge_env)
                merged_sha = git(main_root, "rev-parse", f"{default_ref}^{{commit}}").stdout.strip()
                if not is_ancestor(main_root, branch_sha, merged_sha):
                    raise WorkflowError(
                        f"Safety halt: '{branch}' is not an ancestor of '{default_branch}'; branch retained."
                    )
                proof = "ff-ancestor"

        if branch_wt is not None and branch_wt != main_root:
            worktree_reclaimed_bytes = path_size_bytes(branch_wt)
            _remove_verified_worktree(main_root, branch_wt, cfg)
            worktree_removed = str(branch_wt)

        # Atomically delete refs/heads/<branch> ONLY if it still equals the proven-merged OID.
        _delete_verified_branch(main_root, branch, branch_sha)

        if not args.keep_remote and remote_exists(main_root, remote):
            has_local_tracking = remote_branch_exists(main_root, remote, branch)
            expected_remote_sha = ""
            can_delete_remote = False
            if not args.no_fetch:
                ls_proc = git(
                    main_root, "ls-remote", "--heads", remote, f"refs/heads/{branch}", check=False
                )
                if ls_proc.returncode != 0:
                    notes.append(
                        f"Warning: could not verify remote branch '{remote}/{branch}' before delete: "
                        f"{ls_proc.stderr.strip()}"
                    )
                elif not ls_proc.stdout.strip():
                    if has_local_tracking:
                        git(main_root, "update-ref", "-d", f"refs/remotes/{remote}/{branch}", check=False)
                else:
                    expected_remote_sha = ls_proc.stdout.strip().split()[0]
                    can_delete_remote = True
            elif has_local_tracking:
                expected_remote_sha = git(
                    main_root, "rev-parse", f"refs/remotes/{remote}/{branch}^{{commit}}"
                ).stdout.strip()
                can_delete_remote = True
            else:
                notes.append(
                    f"Skipped remote branch cleanup for '{remote}/{branch}' "
                    "(--no-fetch and no local tracking ref)."
                )

            if can_delete_remote:
                if not is_valid_commit_oid(main_root, expected_remote_sha) or not is_ancestor(
                    main_root, expected_remote_sha, branch_sha
                ):
                    notes.append(
                        f"Warning: retained remote branch '{remote}/{branch}' because remote tip "
                        f"{expected_remote_sha[:12]} is not included in merged branch '{branch}' ({branch_sha[:12]})."
                    )
                else:
                    proc = git(
                        main_root,
                        "push",
                        f"--force-with-lease=refs/heads/{branch}:{expected_remote_sha}",
                        remote,
                        f":refs/heads/{branch}",
                        check=False,
                    )
                    if proc.returncode != 0:
                        notes.append(
                            f"Warning: could not delete remote branch '{remote}/{branch}' "
                            f"(remote may have new commits): {proc.stderr.strip()}"
                        )
                    elif has_local_tracking:
                        git(main_root, "update-ref", "-d", f"refs/remotes/{remote}/{branch}", check=False)

    cleanup_report = execute_safe_cleanup(
        main_root,
        cfg,
        force_cache=args.clean_cache,
        dry_run=False,
        skip_shared_runtime=skip_shared_runtime,
    )
    total_reclaimed = worktree_reclaimed_bytes + cleanup_report["reclaimed_bytes"]

    if worktree_removed and current_root == Path(worktree_removed):
        notes.append(f"Removed active worktree; switch working directory to {main_root}")

    emit_output(
        {
            "action": "finish",
            "main_policy": policy,
            "strategy": strategy if policy == "local" else "pr",
            "branch_deleted": branch,
            "merged_sha": merged_sha,
            "proof": proof,
            "worktree_removed": worktree_removed,
            "worktree_reclaimed": format_bytes(worktree_reclaimed_bytes),
            "cleanup": cleanup_report,
            "total_reclaimed_bytes": total_reclaimed,
            "total_reclaimed": format_bytes(total_reclaimed),
            "main_worktree": str(main_root),
            "notes": notes,
        },
        as_json=args.json,
    )
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    current_root, main_root = resolve_repo_roots(Path(args.repo).resolve())
    cfg, _ = load_config(current_root, main_root, prefer_main=True)
    default_branch = cfg["default_branch"]

    pruned_branches: list[str] = []
    pruned_worktrees: list[str] = []
    wt_reclaimed = 0
    notes: list[str] = []

    if args.prune_branches:
        for branch in merged_stale_branches(main_root, default_branch):
            wt = find_branch_worktree(main_root, branch)
            if wt is not None:
                notes.append(
                    f"Skipped '{branch}': currently checked out in worktree {wt} (use 'workflow.py finish --branch {branch}')."
                )
                continue
            if not args.dry_run:
                git(main_root, "branch", "-d", branch)
            pruned_branches.append(branch)

    other_wts = [
        wt for wt in list_worktrees(main_root) if Path(wt["path"]).resolve() != main_root.resolve()
    ]
    cleanup_report = execute_safe_cleanup(
        main_root,
        cfg,
        force_cache=args.clean_cache,
        dry_run=args.dry_run,
        skip_shared_runtime=len(other_wts) > 0,
    )
    total_reclaimed = wt_reclaimed + cleanup_report["reclaimed_bytes"]

    emit_output(
        {
            "action": "cleanup",
            "dry_run": args.dry_run,
            "pruned_branches": pruned_branches,
            "pruned_worktrees": pruned_worktrees,
            "cleanup": cleanup_report,
            "total_reclaimed_bytes": total_reclaimed,
            "total_reclaimed": format_bytes(total_reclaimed),
            "notes": notes,
        },
        as_json=args.json,
    )
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    current_root, main_root = resolve_repo_roots(Path(args.repo).resolve())
    cfg, cfg_path = load_config(current_root, main_root, strict_worktree_root=False)
    default_branch = cfg["default_branch"]

    issues: list[str] = []
    warnings: list[str] = []

    if cfg_path is None:
        issues.append("Missing .agents/workflow.json (run z-init).")

    try:
        resolve_worktree_root(main_root, cfg.get("worktree_root"))
    except WorkflowError as exc:
        issues.append(str(exc))

    if has_commits(main_root) and not branch_exists(main_root, default_branch):
        remote_name = cfg["remote"]
        if not (remote_exists(main_root, remote_name) and remote_branch_exists(main_root, remote_name, default_branch)):
            issues.append(
                f"Configured default_branch '{default_branch}' does not exist locally or on remote '{remote_name}'."
            )

    hooks_path = git(current_root, "config", "--get", "core.hooksPath", check=False).stdout.strip()
    if hooks_path != ".githooks":
        issues.append(f"core.hooksPath is {hooks_path!r} (expected '.githooks').")
    else:
        for name in ("pre-commit", "pre-push", "post-merge"):
            hp = current_root / ".githooks" / name
            if not hp.is_file():
                issues.append(f"Missing hook: .githooks/{name}")
            elif not os.access(hp, os.X_OK):
                issues.append(f"Hook not executable: .githooks/{name}")

    gitignore = current_root / ".gitignore"
    has_workflow_ignore = False
    if gitignore.is_file():
        lines = [ln.strip() for ln in gitignore.read_text(encoding="utf-8").splitlines()]
        has_workflow_ignore = any(
            ln in {".workflow", ".workflow/", "/.workflow", "/.workflow/"} for ln in lines
        )
    if not has_workflow_ignore:
        issues.append(".gitignore does not list '.workflow/'.")

    strict_docs = bool(getattr(args, "strict", False))
    doc_target = issues if strict_docs else warnings

    mise_exists, mise_errs = check_mise_toml_in_repo(current_root)
    if not mise_exists:
        doc_target.append("Missing mise.toml (manage project toolchain & <= 2-line tasks in mise.toml).")
    else:
        issues.extend(mise_errs)

    warnings.extend(find_root_layout_warnings(current_root))
    warnings.extend(find_agents_md_warnings(current_root))

    if not (current_root / "docs" / "README.md").is_file():
        doc_target.append("Missing docs/README.md (run z-init to initialize docs skeleton).")
    if not (current_root / "docs" / "rules").is_dir():
        doc_target.append("Missing docs/rules/ directory.")

    verify_candidates = (
        current_root / "docs" / "agents" / "verify.md",
        current_root / ".agents" / "verify.md",
    )
    verify_path = next((p for p in verify_candidates if p.is_file()), None)
    if verify_path is None:
        doc_target.append("Missing verify.md (docs/agents/verify.md or .agents/verify.md).")
    elif strict_docs:
        verify_rel = verify_path.relative_to(current_root).as_posix()
        try:
            verify_text = verify_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            issues.append(f"Unreadable verify.md ({verify_rel}): {exc}")
        else:
            if not verify_text.strip():
                issues.append(f"Empty verify.md ({verify_rel}).")

    stale = merged_stale_branches(main_root, default_branch)
    if stale:
        warnings.append(f"Merged stale branches: {', '.join(stale)}")

    dry_cleanup = execute_safe_cleanup(main_root, cfg, force_cache=False, dry_run=True)

    emit_output(
        {
            "action": "doctor",
            "ok": len(issues) == 0,
            "strict": strict_docs,
            "repo": str(main_root),
            "current_branch": current_branch(current_root),
            "config_path": str(cfg_path) if cfg_path else None,
            "main_policy": cfg["main_policy"],
            "merge_strategy": cfg["merge_strategy"],
            "workspace_mode": cfg["workspace_mode"],
            "worktree_root": cfg["worktree_root"],
            "worktrees": list_worktrees(main_root),
            "stale_merged_branches": stale,
            "reclaimable_preview": {
                "always_cleaned": dry_cleanup["always_cleaned"],
                "tasks_cleaned": dry_cleanup["tasks_cleaned"],
                "cache_cleaned": dry_cleanup["cache_cleaned"],
                "cache_retained": dry_cleanup["cache_retained"],
                "reclaimable": format_bytes(dry_cleanup["reclaimed_bytes"]),
            },
            "issues": issues,
            "warnings": warnings,
        },
        as_json=args.json,
    )
    return 0 if not issues else 1


def build_parser() -> argparse.ArgumentParser:
    # Accept --repo and --json both before and after the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=argparse.SUPPRESS, help="Path inside the target Git repository.")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")

    parser = argparse.ArgumentParser(
        prog="workflow.py",
        description="Branch/worktree iteration & safe cleanup workflow CLI.",
    )
    parser.add_argument("--repo", default=".", help="Path inside the target Git repository.")
    parser.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")

    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", parents=[common], help="Start a short-lived branch or isolated worktree.")
    p_start.add_argument("branch", help="Feature branch name (e.g. feat/login).")
    p_start.add_argument("--mode", choices=sorted(VALID_WORKSPACE_MODES), default=None)
    p_start.add_argument("--no-fetch", action="store_true")
    p_start.set_defaults(func=cmd_start)

    p_sync = sub.add_parser("sync", parents=[common], help="Rebase current feature branch onto latest base.")
    p_sync.add_argument("--no-fetch", action="store_true")
    p_sync.set_defaults(func=cmd_sync)

    p_check = sub.add_parser("check", parents=[common], help="Verify branch is clean, synced, and diff-hygienic.")
    p_check.set_defaults(func=cmd_check)

    candidate = sub.add_parser("verify-candidate", parents=[common],
                               help="Read-only check of the exact revision used for acceptance.")
    candidate.add_argument("--base", required=True, help="Full baseline commit SHA.")
    candidate.add_argument("--sha", required=True, help="Full candidate commit SHA.")
    candidate.add_argument("--require-submodule", action="append", default=[], metavar="PATH",
                           help="Also verify this unchanged, repo-relative submodule (repeatable).")
    candidate.set_defaults(func=cmd_verify_candidate)

    p_pr = sub.add_parser("pr", parents=[common], help="Push branch and open/update PR (for main_policy=pr).")
    p_pr.add_argument("--title", default=None)
    p_pr.add_argument("--body", default=None)
    p_pr.add_argument("--draft", action="store_true")
    p_pr.add_argument(
        "--force-with-lease",
        action="store_true",
        help="Safely force-push a rebased PR branch using the workspace's known remote tip.",
    )
    p_pr.add_argument("--no-fetch", action="store_true")
    p_pr.set_defaults(func=cmd_pr)

    p_finish = sub.add_parser(
        "finish",
        parents=[common],
        help="Merge (local mode) or verify PR merge (pr mode), delete branch/worktree, and clean artifacts.",
    )
    p_finish.add_argument("--branch", default=None, help="Branch name (defaults to current branch).")
    p_finish.add_argument("--message", "-m", default=None, help="Commit message for squash merge.")
    p_finish.add_argument("--strategy", choices=sorted(VALID_MERGE_STRATEGIES), default=None)
    p_finish.add_argument("--keep-remote", action="store_true")
    p_finish.add_argument("--clean-cache", action="store_true")
    p_finish.add_argument("--confirm-pr-merged", action="store_true")
    p_finish.add_argument("--no-fetch", action="store_true")
    p_finish.add_argument("--dry-run", action="store_true")
    p_finish.set_defaults(func=cmd_finish)

    p_cleanup = sub.add_parser("cleanup", parents=[common], help="Safely clean configured artifacts and stale branches.")
    p_cleanup.add_argument("--clean-cache", action="store_true")
    p_cleanup.add_argument("--prune-branches", action="store_true")
    p_cleanup.add_argument("--dry-run", action="store_true")
    p_cleanup.set_defaults(func=cmd_cleanup)

    p_doctor = sub.add_parser("doctor", parents=[common], help="Check workflow configuration, hooks, and disk usage.")
    p_doctor.add_argument(
        "--strict",
        action="store_true",
        help="Treat missing docs/README.md, docs/rules/, or missing/empty verify.md as errors.",
    )
    p_doctor.set_defaults(func=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except WorkflowError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
