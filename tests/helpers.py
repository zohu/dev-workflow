"""Shared temporary Git sandbox helpers for dev-workflow tests."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
T3_TEAM_DIR = REPO_ROOT / "hosts" / "t3" / "z-team"
WORKFLOW_SCRIPT = REPO_ROOT / "skills" / "z-git" / "scripts" / "workflow.py"
BOOTSTRAP_SCRIPT = REPO_ROOT / "skills" / "z-init" / "scripts" / "bootstrap.py"
TEST_RUNTIME_ROOT = REPO_ROOT / ".workflow" / "runtime" / "tests-tmp"


def make_sandbox(prefix: str) -> Path:
    TEST_RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    path = TEST_RUNTIME_ROOT / f"{prefix}-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=False)
    return path


def cleanup_sandbox(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    if TEST_RUNTIME_ROOT.exists():
        try:
            TEST_RUNTIME_ROOT.rmdir()
        except OSError:
            pass


def run_git(
    cwd: Path,
    *args: str,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    merged.setdefault("GIT_AUTHOR_NAME", "Test User")
    merged.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    merged.setdefault("GIT_COMMITTER_NAME", "Test User")
    merged.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env:
        merged.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        env=merged,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr or proc.stdout}")
    return proc


def run_bootstrap(
    *args: str,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    proc = subprocess.run(
        [sys.executable, "-B", str(BOOTSTRAP_SCRIPT), *args],
        text=True,
        capture_output=True,
        env=merged,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"bootstrap.py {' '.join(args)} failed ({proc.returncode}): {proc.stderr or proc.stdout}")
    return proc


def run_workflow(
    repo: Path,
    *args: str,
    check: bool = True,
    as_json: bool = True,
    env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None]:
    cmd = [sys.executable, "-B", str(WORKFLOW_SCRIPT), "--repo", str(repo)]
    if as_json:
        cmd.append("--json")
    cmd.extend(args)
    merged = os.environ.copy()
    merged.setdefault("GIT_AUTHOR_NAME", "Test User")
    merged.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    merged.setdefault("GIT_COMMITTER_NAME", "Test User")
    merged.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env:
        merged.update(env)
    proc = subprocess.run(cmd, cwd=str(repo), text=True, capture_output=True, env=merged)
    if check and proc.returncode != 0:
        raise AssertionError(f"workflow.py {' '.join(args)} failed ({proc.returncode}): {proc.stderr or proc.stdout}")
    parsed = None
    if as_json and proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = None
    return proc, parsed


def init_bootstrapped_repo(
    sandbox: Path,
    *,
    name: str = "app",
    main_policy: str = "local",
    merge_strategy: str = "squash",
    workspace_mode: str = "auto",
    cache_threshold_mb: int = 2048,
    with_remote: bool = False,
    stack_files: list[str] | None = None,
) -> tuple[Path, Path, Path | None]:
    """Create a bootstrapped repo with initial commit on main.

    Returns (repo_dir, worktree_root, bare_remote_dir_or_none).
    """
    repo = sandbox / name
    repo.mkdir(parents=True)

    run_git(repo, "init", "-b", "main")
    run_git(repo, "config", "user.name", "Test User")
    run_git(repo, "config", "user.email", "test@example.com")

    for fname in stack_files or []:
        p = repo / fname
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# stack marker\n", encoding="utf-8")

    (repo / "README.md").write_text("# Sample App\n", encoding="utf-8")

    run_bootstrap(
        str(repo),
        "--main-policy",
        main_policy,
        "--merge-strategy",
        merge_strategy,
        "--workspace-mode",
        workspace_mode,
        "--cache-threshold-mb",
        str(cache_threshold_mb),
    )

    wt_root = repo / ".workflow" / "worktrees"

    gi_path = repo / ".gitignore"
    gi_path.write_text(
        gi_path.read_text(encoding="utf-8") + "\n.env\n.env.*\ndist/\ntarget/\n",
        encoding="utf-8",
    )

    run_git(repo, "add", "-A")
    # Initial commit on unborn main should succeed without escape hatch!
    run_git(repo, "commit", "-m", "chore: initial commit")

    remote_dir = None
    if with_remote:
        remote_dir = sandbox / f"{name}-origin.git"
        run_git(sandbox, "init", "--bare", "-b", "main", str(remote_dir))
        run_git(repo, "remote", "add", "origin", str(remote_dir))
        run_git(repo, "push", "-u", "origin", "main", env={"ALLOW_MAIN_PUSH": "1"})

    return repo, wt_root, remote_dir
