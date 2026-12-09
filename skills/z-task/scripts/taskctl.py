#!/usr/bin/env python3
"""Deterministic local Spec & Task-Graph (DAG) workflow CLI for dev-workflow."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import fnmatch
import importlib
import json
import os
import re
import subprocess
import time
import unicodedata
from pathlib import Path
from typing import Any, Iterator

SPECS_REL_ROOT = ".workflow/tasks"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
TASK_FILE_RE = re.compile(r"^(\d{2,4})-([a-z0-9][a-z0-9-]{0,63})\.md$")
TASK_ID_RE = re.compile(r"^\d{1,4}$")

VALID_SPEC_STATUSES = {"draft", "ready", "in-progress", "completed"}
VALID_TASK_STATUSES = {"ready", "in-progress", "blocked", "done"}
VALID_SLICE_TYPES = {"vertical", "prefactor", "expand", "migrate", "contract", "research"}

HARD_PROTECTED_NAMES = {".git", ".agents", ".githooks", "agents.md", "claude.md"}
HARD_PROTECTED_GLOBS = (".env", ".env.*")

REQUIRED_SPEC_SECTIONS = (
    "Problem Statement",
    "Solution",
    "Implementation Decisions",
    "Invariants & Test Seams",
    "Acceptance Criteria",
    "Out of Scope",
)
REQUIRED_TASK_SECTIONS = (
    "What to Build",
    "Acceptance Criteria",
)

META_LINE_RE = re.compile(r"^(\s*[-*+]\s+\*\*([^*:]+?):\*\*)([ \t]*)(.*?)\s*$")
CHECKBOX_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+\[)([ xX])(\]\s+)(.*)$")
MUTATING_COMMANDS = {"init", "add-task", "claim", "done", "block", "reopen", "ready-spec", "complete-spec"}


class TaskError(RuntimeError):
    """Expected validation or state-machine error."""


def resolve_repo_root(start: Path) -> Path:
    """Resolve the main worktree root for Git repos (so all worktrees share .workflow/tasks/), or start dir if non-Git."""
    resolved = start.expanduser().resolve()
    if not resolved.exists():
        raise TaskError(f"Repository path does not exist: {resolved}")
    cwd = str(resolved if resolved.is_dir() else resolved.parent)
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=cwd,
        capture_output=True,
    )
    if proc.returncode == 0:
        top = os.fsdecode(proc.stdout.rstrip(b"\r\n"))
        if top:
            current_root = Path(top).resolve()
            wt_proc = subprocess.run(
                ["git", "worktree", "list", "--porcelain", "-z"],
                cwd=str(current_root),
                capture_output=True,
            )
            if wt_proc.returncode == 0:
                tokens = [os.fsdecode(tok) for tok in wt_proc.stdout.split(b"\0")]
            else:
                wt_fb = subprocess.run(
                    ["git", "worktree", "list", "--porcelain"],
                    cwd=str(current_root),
                    capture_output=True,
                )
                tokens = (
                    [os.fsdecode(tok) for tok in wt_fb.stdout.splitlines()]
                    if wt_fb.returncode == 0
                    else []
                )
            first_wt: dict[str, Any] = {}
            for tok in tokens:
                if tok == "":
                    if first_wt:
                        break
                    continue
                if tok.startswith("worktree "):
                    first_wt["path"] = tok[len("worktree ") :]
                elif tok == "bare":
                    first_wt["bare"] = True
            if first_wt.get("path") and not first_wt.get("bare"):
                return Path(first_wt["path"]).resolve()
            return current_root
    if not resolved.is_dir():
        raise TaskError(f"Repository root must be a directory: {resolved}")
    return resolved


def validate_slug(slug: str, *, label: str = "slug") -> str:
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        raise TaskError(
            f"Invalid {label} {slug!r}: must match ^[a-z0-9][a-z0-9-]{{0,63}}$ (lowercase letters, digits, hyphens)."
        )
    return slug


def normalize_task_id(raw_id: str) -> str:
    cleaned = raw_id.strip()
    if not TASK_ID_RE.fullmatch(cleaned):
        raise TaskError(f"Invalid task id {raw_id!r}: expected numeric id like '01'.")
    num = int(cleaned)
    if num <= 0:
        raise TaskError(f"Invalid task id {raw_id!r}: must be >= 1.")
    return f"{num:02d}" if num < 100 else str(num)


def assert_safe_repo_path(repo_root: Path, rel_path: str) -> Path:
    real_root = repo_root.resolve()
    rel = Path(rel_path)
    if rel.is_absolute() or not rel.parts or ".." in rel.parts or rel.parts[0] in {".", ""}:
        raise TaskError(f"Unsafe repository path: {rel_path!r}")
    cur = real_root
    for idx, part in enumerate(rel.parts):
        cur = cur / part
        if cur.is_symlink():
            raise TaskError(f"Refusing to traverse or write through symlink: {rel_path}")
        if idx < len(rel.parts) - 1 and cur.exists() and not cur.is_dir():
            raise TaskError(f"Parent path is not a directory: {cur}")
    target = (real_root / rel).resolve(strict=False)
    if target == real_root or not target.is_relative_to(real_root):
        raise TaskError(f"Resolved path escapes repository: {rel_path!r}")
    return real_root / rel


def resolve_git_common_dir(repo_root: Path) -> Path | None:
    proc = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=str(repo_root),
        capture_output=True,
    )
    if proc.returncode == 0:
        raw = os.fsdecode(proc.stdout.rstrip(b"\r\n"))
        if raw:
            p = Path(raw).resolve(strict=False)
            if p.is_dir():
                return p
    return None


@contextlib.contextmanager
def _spec_lock(repo_root: Path, slug: str) -> Iterator[None]:
    """Serialize mutating read-validate-write operations per spec across concurrent processes/worktrees (fail closed)."""
    validate_slug(slug, label="spec slug")
    git_common = resolve_git_common_dir(repo_root)
    if git_common is not None:
        lock_path = git_common / f"dev-workflow-taskctl-{slug}.lock"
    else:
        lock_path = assert_safe_repo_path(repo_root, f".workflow/runtime/locks/taskctl-{slug}.lock")
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise TaskError(f"Failed to prepare spec lock directory {lock_path.parent}: {exc}") from exc

    fcntl_mod = None
    try:
        fcntl_mod = importlib.import_module("fcntl")
    except ImportError:
        fcntl_mod = None

    if fcntl_mod is not None:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise TaskError(f"Failed to open spec lock {lock_path}: {exc}") from exc
        try:
            try:
                fcntl_mod.flock(fd, fcntl_mod.LOCK_EX)
            except OSError as exc:
                raise TaskError(f"Failed to acquire spec lock {lock_path}: {exc}") from exc
            try:
                yield
            finally:
                fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
        finally:
            os.close(fd)
        return

    # Fallback atomic lockfile spin for non-POSIX platforms without fcntl.
    deadline = time.monotonic() + 30.0
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TaskError(f"Timed out waiting for spec lock: {lock_path}")
            time.sleep(0.05)
        except OSError as exc:
            raise TaskError(f"Failed to acquire spec lock {lock_path}: {exc}") from exc
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _scan_markdown_structure(content: str) -> tuple[list[tuple[int, str, list[int]]], set[int]]:
    """Return (active lines with raw char maps, 0-based line indices of non-empty lines inside fenced/indented code blocks)."""
    lines = content.splitlines()
    active: list[tuple[int, str, list[int]]] = []
    code_content_lines: set[int] = set()
    in_fence = False
    fence_char = ""
    fence_len = 0
    in_comment = False
    in_indented_code = False
    prev_blank = True

    for idx, line in enumerate(lines):
        if in_fence:
            stripped = line.lstrip()
            if re.match(r"^" + re.escape(fence_char) + r"{" + str(fence_len) + r",}\s*$", stripped):
                in_fence = False
                in_indented_code = False
                prev_blank = False
            elif line.strip():
                code_content_lines.add(idx)
            continue
        if not in_comment:
            if not line.strip():
                prev_blank = True
                continue
            if (prev_blank or in_indented_code) and (line.startswith("    ") or line.startswith("\t")):
                in_indented_code = True
                prev_blank = False
                code_content_lines.add(idx)
                continue
            in_indented_code = False
            fence_m = re.match(r"^\s*(`{3,}|~{3,})", line)
            if fence_m:
                in_fence = True
                fence_char = fence_m.group(1)[0]
                fence_len = len(fence_m.group(1))
                prev_blank = False
                continue
            prev_blank = False
        pos = 0
        chunks: list[str] = []
        char_map: list[int] = []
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
                    char_map.extend(range(pos, len(line)))
                    pos = len(line)
                else:
                    chunks.append(line[pos:start])
                    char_map.extend(range(pos, start))
                    in_comment = True
                    pos = start + 4
        text = "".join(chunks)
        if text.strip():
            active.append((idx, text, char_map))
    return active, code_content_lines


def _scan_active_markdown_lines(content: str) -> list[tuple[int, str, list[int]]]:
    """Return (0-based line index, active text, raw char index map) skipping code blocks & HTML comments."""
    active, _ = _scan_markdown_structure(content)
    return active


def parse_markdown_doc(content: str) -> dict[str, Any]:
    """Parse title, bold bullet metadata, H2 sections (active lines), fenced-code presence, and acceptance checkboxes."""
    active_lines, fenced_content_lines = _scan_markdown_structure(content)
    title = ""
    meta: dict[str, str] = {}
    duplicate_meta: list[str] = []
    sections: dict[str, list[str]] = {}
    section_order: list[str] = []
    section_ranges: list[tuple[int, str]] = []
    current_section: str | None = None

    for idx, text, _cmap in active_lines:
        stripped = text.strip()
        if not title and stripped.startswith("# ") and not stripped.startswith("## "):
            title = stripped[2:].strip()
            continue
        if stripped.startswith("## "):
            heading = stripped[3:].strip()
            current_section = heading
            section_ranges.append((idx, heading))
            if heading not in sections:
                sections[heading] = []
                section_order.append(heading)
            continue
        if current_section is None:
            m = META_LINE_RE.match(text)
            if m:
                key = m.group(2).strip().lower()
                if key in meta:
                    if key not in duplicate_meta:
                        duplicate_meta.append(key)
                else:
                    meta[key] = m.group(4).strip()
        else:
            sections[current_section].append(text)

    sections_with_code: set[str] = set()
    for r_idx, (start_line, heading) in enumerate(section_ranges):
        end_line = section_ranges[r_idx + 1][0] if r_idx + 1 < len(section_ranges) else len(content.splitlines())
        if any(start_line < fl < end_line for fl in fenced_content_lines):
            sections_with_code.add(heading)

    acc_lines = sections.get("Acceptance Criteria", [])
    total_checks = 0
    done_checks = 0
    unchecked_items: list[str] = []
    for ln in acc_lines:
        cm = CHECKBOX_RE.match(ln)
        if cm:
            total_checks += 1
            if cm.group(2).lower() == "x":
                done_checks += 1
            else:
                unchecked_items.append(cm.group(4).strip())

    return {
        "title": title,
        "meta": meta,
        "duplicate_meta": duplicate_meta,
        "sections": sections,
        "sections_with_code": sections_with_code,
        "section_order": section_order,
        "acceptance_total": total_checks,
        "acceptance_done": done_checks,
        "acceptance_unchecked": unchecked_items,
    }


def _strip_line_prefixes(line: str) -> tuple[str, bool]:
    s = line.strip()
    cleaned = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?", "", s).strip()
    after_label, n_sub = re.subn(r"^(?:\*\*[^*]+?\*\*|__[^_]+?__)\s*[：:]?\s*", "", cleaned, count=1)
    return after_label.strip(), n_sub > 0


def _has_real_content(section_lines: list[str]) -> bool:
    for ln in section_lines:
        if not ln.strip():
            continue
        cleaned, _ = _strip_line_prefixes(ln)
        if cleaned and not re.fullmatch(r"<[^<>]+>", cleaned):
            return True
    return False


def _find_placeholder_lines(section_lines: list[str]) -> list[str]:
    placeholders: list[str] = []
    for ln in section_lines:
        s = ln.strip()
        if not s:
            continue
        cleaned, had_label = _strip_line_prefixes(s)
        if re.fullmatch(r"<[^<>]+>", cleaned) or (had_label and not cleaned):
            placeholders.append(s)
    return placeholders


def _parse_blocked_by(raw: str) -> tuple[list[str], list[str]]:
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in {"none", "n/a", "-", "无"}:
        return [], []
    ids: list[str] = []
    errors: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,\s]+", cleaned):
        tok = part.strip().lstrip("#")
        if not tok:
            continue
        if not TASK_ID_RE.fullmatch(tok):
            errors.append(f"Invalid blocked_by reference {part!r}; expected numeric task IDs (e.g. '01, 02') or 'none'.")
            continue
        norm = normalize_task_id(tok)
        if norm not in seen:
            seen.add(norm)
            ids.append(norm)
    return ids, errors


def _read_text_with_nl(path: Path) -> tuple[str, str]:
    raw = path.read_bytes()
    nl = "\r\n" if b"\r\n" in raw else "\n"
    return raw.decode("utf-8").replace("\r\n", "\n"), nl


def _write_text_with_nl(path: Path, text: str, nl: str) -> None:
    normalized = text.rstrip("\n") + "\n"
    path.write_bytes(normalized.replace("\n", nl).encode("utf-8"))


def _assert_writable_path(path: Path) -> None:
    if path.is_symlink():
        raise TaskError(f"Refusing to write through symlink: {path}")
    if path.exists():
        if not path.is_file():
            raise TaskError(f"Expected regular file at {path}, found a non-file.")
        if not os.access(path, os.W_OK):
            raise TaskError(f"Target file is not writable: {path}")
        return
    cur = path.parent
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    if not cur.is_dir() or not os.access(cur, os.W_OK | os.X_OK):
        raise TaskError(f"Parent directory is not writable for {path}")


def _commit_planned_writes(writes: list[tuple[Path, str, str]]) -> None:
    """Pre-flight writability of all planned targets, then commit with best-effort rollback on OSError."""
    for path, _text, _nl in writes:
        _assert_writable_path(path)

    backups: list[tuple[Path, bytes | None]] = []
    try:
        for path, text, nl in writes:
            prev = path.read_bytes() if path.exists() else None
            backups.append((path, prev))
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_text_with_nl(path, text, nl)
    except OSError as exc:
        for bpath, prev in reversed(backups):
            try:
                if prev is None:
                    bpath.unlink(missing_ok=True)
                else:
                    bpath.write_bytes(prev)
            except OSError:
                pass
        raise TaskError(f"Failed writing planned state atomically: {exc}") from exc


def _update_meta_field(content: str, field_label: str, new_value: str) -> str:
    """Update a top-level bold bullet metadata value in-place using raw char spans, preserving HTML comments."""
    lines = content.splitlines()
    active_map = {idx: (text, cmap) for idx, text, cmap in _scan_active_markdown_lines(content)}
    target_key = field_label.lower()
    first_h2: int | None = None

    for idx, raw_line in enumerate(lines):
        item = active_map.get(idx)
        if item is None:
            continue
        active_text, cmap = item
        if active_text.strip().startswith("## "):
            first_h2 = idx
            break
        m = META_LINE_RE.match(active_text)
        if m and m.group(2).strip().lower() == target_key:
            val_text = m.group(4)
            if val_text:
                raw_start = cmap[m.start(4)]
                raw_end = cmap[m.end(4) - 1] + 1
                lines[idx] = raw_line[:raw_start] + new_value + raw_line[raw_end:]
            else:
                prefix_end = cmap[m.end(1) - 1] + 1
                if prefix_end < len(raw_line) and raw_line[prefix_end] in " \t":
                    lines[idx] = (
                        raw_line[: prefix_end + 1]
                        + new_value
                        + (" " if prefix_end + 1 < len(raw_line) and raw_line[prefix_end + 1] not in " \t" else "")
                        + raw_line[prefix_end + 1 :]
                    )
                else:
                    lines[idx] = raw_line[:prefix_end] + " " + new_value + raw_line[prefix_end:]
            return "\n".join(lines) + "\n"

    insert_at = first_h2 if first_h2 is not None else len(lines)
    while insert_at > 0 and lines[insert_at - 1].strip() == "":
        insert_at -= 1
    lines.insert(insert_at, f"- **{field_label}:** {new_value}")
    return "\n".join(lines) + "\n"


def _check_all_acceptance_boxes(content: str) -> str:
    """Mark all active checkboxes under ## Acceptance Criteria as checked [x] using exact raw char spans."""
    lines = content.splitlines()
    active_map = {idx: (text, cmap) for idx, text, cmap in _scan_active_markdown_lines(content)}
    in_acceptance = False
    for idx, line in enumerate(lines):
        item = active_map.get(idx)
        if item is None:
            continue
        active_text, cmap = item
        stripped = active_text.strip()
        if stripped.startswith("## "):
            in_acceptance = stripped[3:].strip() == "Acceptance Criteria"
            continue
        if in_acceptance:
            cm = CHECKBOX_RE.match(active_text)
            if cm and cm.group(2) == " ":
                raw_col = cmap[cm.start(2)]
                lines[idx] = line[:raw_col] + "x" + line[raw_col + 1 :]
    return "\n".join(lines) + "\n"


def _spec_paths(repo_root: Path, slug: str) -> tuple[Path, Path, Path]:
    validate_slug(slug, label="spec slug")
    spec_dir = assert_safe_repo_path(repo_root, f"{SPECS_REL_ROOT}/{slug}")
    spec_file = assert_safe_repo_path(repo_root, f"{SPECS_REL_ROOT}/{slug}/spec.md")
    tasks_dir = assert_safe_repo_path(repo_root, f"{SPECS_REL_ROOT}/{slug}/tasks")
    return spec_dir, spec_file, tasks_dir


def load_spec_and_tasks(
    repo_root: Path,
    slug: str,
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Load and validate spec.md plus all task files and DAG invariants."""
    spec_dir, spec_file, tasks_dir = _spec_paths(repo_root, slug)
    errors: list[str] = []
    warnings: list[str] = []

    if not spec_dir.is_dir():
        raise TaskError(f"Spec directory does not exist: {SPECS_REL_ROOT}/{slug}")
    if not spec_file.is_file():
        raise TaskError(f"Spec file does not exist: {SPECS_REL_ROOT}/{slug}/spec.md")

    spec_text, _ = _read_text_with_nl(spec_file)
    spec_doc = parse_markdown_doc(spec_text)
    spec_meta = spec_doc["meta"]
    spec_status = spec_meta.get("status", "").lower()
    spec_slug_meta = spec_meta.get("slug", "")

    for dup_key in spec_doc["duplicate_meta"]:
        errors.append(f"spec.md has duplicate metadata field '{dup_key}'.")
    if not spec_doc["title"]:
        errors.append("spec.md is missing top-level '# Spec: <title>' heading.")
    if spec_slug_meta and spec_slug_meta != slug:
        errors.append(f"spec.md Slug metadata {spec_slug_meta!r} does not match directory slug {slug!r}.")
    if spec_status not in VALID_SPEC_STATUSES:
        errors.append(
            f"spec.md has invalid Status {spec_status!r} (expected one of {sorted(VALID_SPEC_STATUSES)})."
        )

    enforce_filled = strict or spec_status in {"ready", "in-progress", "completed"}
    for sec in REQUIRED_SPEC_SECTIONS:
        if sec not in spec_doc["sections"]:
            errors.append(f"spec.md is missing required section '## {sec}'.")
        elif not _has_real_content(spec_doc["sections"][sec]) and not (
            sec != "Acceptance Criteria" and sec in spec_doc["sections_with_code"]
        ):
            msg = f"spec.md section '## {sec}' has no substantive content (still placeholder or empty)."
            if enforce_filled:
                errors.append(msg)
            else:
                warnings.append(msg)
        else:
            rem_placeholders = _find_placeholder_lines(spec_doc["sections"][sec])
            if rem_placeholders:
                msg = (
                    f"spec.md section '## {sec}' still contains unfilled placeholder line(s): "
                    + "; ".join(rem_placeholders)
                )
                if enforce_filled:
                    errors.append(msg)
                else:
                    warnings.append(msg)

    if "Acceptance Criteria" in spec_doc["sections"] and spec_doc["acceptance_total"] == 0:
        msg = "spec.md '## Acceptance Criteria' must contain at least one '- [ ]' checklist item."
        if enforce_filled:
            errors.append(msg)
        else:
            warnings.append(msg)

    # Load all task files under tasks/
    tasks: dict[str, dict[str, Any]] = {}
    task_order: list[str] = []
    if tasks_dir.exists():
        if not tasks_dir.is_dir():
            errors.append(f"Expected directory at {SPECS_REL_ROOT}/{slug}/tasks, found a non-directory.")
        else:
            for entry in sorted(tasks_dir.iterdir(), key=lambda p: p.name):
                if entry.name.startswith("."):
                    continue
                rel = f"{SPECS_REL_ROOT}/{slug}/tasks/{entry.name}"
                assert_safe_repo_path(repo_root, rel)
                if not entry.is_file():
                    errors.append(f"Unexpected non-file entry under tasks/: {entry.name}")
                    continue
                if entry.suffix != ".md":
                    warnings.append(f"Ignoring non-markdown file under tasks/: {entry.name}")
                    continue
                fm = TASK_FILE_RE.fullmatch(entry.name)
                if not fm:
                    errors.append(
                        f"Invalid task filename {entry.name!r}: expected '<NN>-<slice-slug>.md' (e.g. '01-auth-flow.md')."
                    )
                    continue
                file_id = normalize_task_id(fm.group(1))
                file_slug = fm.group(2)
                if file_id in tasks:
                    errors.append(f"Duplicate task ID {file_id!r} (conflict with {entry.name}).")
                    continue

                t_text, _ = _read_text_with_nl(entry)
                t_doc = parse_markdown_doc(t_text)
                for dup_key in t_doc["duplicate_meta"]:
                    errors.append(f"Task {entry.name}: duplicate metadata field '{dup_key}'.")
                t_meta = t_doc["meta"]
                meta_id_raw = t_meta.get("id", "")
                if meta_id_raw:
                    try:
                        meta_id = normalize_task_id(meta_id_raw)
                        if meta_id != file_id:
                            errors.append(f"Task {entry.name}: ID metadata {meta_id!r} != filename ID {file_id!r}.")
                    except TaskError as exc:
                        errors.append(f"Task {entry.name}: {exc}")
                else:
                    errors.append(f"Task {entry.name}: missing '- **ID:** {file_id}' metadata.")

                t_status = t_meta.get("status", "").lower()
                if t_status not in VALID_TASK_STATUSES:
                    errors.append(
                        f"Task {entry.name}: invalid Status {t_status!r} (expected one of {sorted(VALID_TASK_STATUSES)})."
                    )

                slice_type = t_meta.get("slice type", "").lower()
                if slice_type not in VALID_SLICE_TYPES:
                    errors.append(
                        f"Task {entry.name}: invalid Slice Type {slice_type!r} (expected one of {sorted(VALID_SLICE_TYPES)})."
                    )

                if "blocked by" not in t_meta:
                    errors.append(f"Task {entry.name}: missing '- **Blocked by:** none' metadata.")
                    blocked_by: list[str] = []
                else:
                    blocked_by, bb_errs = _parse_blocked_by(t_meta["blocked by"])
                    for err in bb_errs:
                        errors.append(f"Task {entry.name}: {err}")

                if not t_doc["title"]:
                    errors.append(f"Task {entry.name}: missing top-level '# {file_id}: <title>' heading.")

                for sec in REQUIRED_TASK_SECTIONS:
                    if sec not in t_doc["sections"]:
                        errors.append(f"Task {entry.name}: missing required section '## {sec}'.")
                    elif not _has_real_content(t_doc["sections"][sec]) and not (
                        sec != "Acceptance Criteria" and sec in t_doc["sections_with_code"]
                    ):
                        errors.append(f"Task {entry.name}: section '## {sec}' has no substantive content.")
                    else:
                        t_ph = _find_placeholder_lines(t_doc["sections"][sec])
                        if t_ph:
                            errors.append(
                                f"Task {entry.name}: section '## {sec}' still contains unfilled placeholder line(s): "
                                + "; ".join(t_ph)
                            )

                if "Acceptance Criteria" in t_doc["sections"] and t_doc["acceptance_total"] == 0:
                    errors.append(
                        f"Task {entry.name}: '## Acceptance Criteria' must contain at least one '- [ ]' item."
                    )

                if t_status == "done" and t_doc["acceptance_unchecked"]:
                    errors.append(
                        f"Task {entry.name}: marked 'done' while {len(t_doc['acceptance_unchecked'])} "
                        "acceptance criterion item(s) remain unchecked."
                    )

                tasks[file_id] = {
                    "id": file_id,
                    "slug": file_slug,
                    "file": rel,
                    "path": entry,
                    "title": t_doc["title"],
                    "status": t_status,
                    "slice_type": slice_type,
                    "blocked_by": blocked_by,
                    "acceptance_total": t_doc["acceptance_total"],
                    "acceptance_done": t_doc["acceptance_done"],
                    "acceptance_unchecked": t_doc["acceptance_unchecked"],
                }
                task_order.append(file_id)

    # Validate DAG references, cycles, and cross-task state invariants.
    for tid in task_order:
        task = tasks[tid]
        for dep in task["blocked_by"]:
            if dep == tid:
                errors.append(f"Task {tid}: self-dependency is forbidden.")
            elif dep not in tasks:
                errors.append(f"Task {tid}: dangling blocked_by reference '{dep}' (task does not exist).")

    # 3-color DFS cycle detection (0=unvisited, 1=visiting, 2=done)
    color: dict[str, int] = {tid: 0 for tid in task_order}
    stack: list[str] = []

    def dfs(u: str) -> None:
        color[u] = 1
        stack.append(u)
        for dep in tasks[u]["blocked_by"]:
            if dep not in tasks or dep == u:
                continue
            if color[dep] == 1:
                cycle_start = stack.index(dep)
                cycle_path = " -> ".join(stack[cycle_start:] + [dep])
                errors.append(f"Dependency cycle detected: {cycle_path}")
            elif color[dep] == 0:
                dfs(dep)
        stack.pop()
        color[u] = 2

    for tid in task_order:
        if color[tid] == 0:
            dfs(tid)

    # State consistency: in-progress/done task cannot have non-done blockers.
    for tid in task_order:
        task = tasks[tid]
        if task["status"] in {"in-progress", "done"}:
            unmet = [dep for dep in task["blocked_by"] if dep in tasks and tasks[dep]["status"] != "done"]
            if unmet:
                errors.append(
                    f"Task {tid} is '{task['status']}' while prerequisite task(s) {unmet} are not 'done'."
                )

    if spec_status in {"draft", "ready"}:
        active = [tid for tid in task_order if tasks[tid]["status"] in {"in-progress", "done"}]
        if active:
            errors.append(
                f"spec.md is marked {spec_status!r} while task(s) {active} are already in-progress/done."
            )

    if spec_status == "completed":
        if not task_order:
            errors.append("spec.md is marked 'completed' but has no tasks under tasks/.")
        else:
            not_done = [tid for tid in task_order if tasks[tid]["status"] != "done"]
            if not_done:
                errors.append(f"spec.md is marked 'completed' while task(s) {not_done} are not 'done'.")
        if spec_doc["acceptance_unchecked"]:
            errors.append(
                f"spec.md is marked 'completed' while {len(spec_doc['acceptance_unchecked'])} "
                "spec acceptance item(s) remain unchecked."
            )

    return {
        "slug": slug,
        "spec_file": f"{SPECS_REL_ROOT}/{slug}/spec.md",
        "spec_path": spec_file,
        "tasks_dir": tasks_dir,
        "spec_title": spec_doc["title"],
        "spec_status": spec_status,
        "spec_acceptance_total": spec_doc["acceptance_total"],
        "spec_acceptance_done": spec_doc["acceptance_done"],
        "spec_acceptance_unchecked": spec_doc["acceptance_unchecked"],
        "tasks": tasks,
        "task_order": task_order,
        "errors": errors,
        "warnings": warnings,
    }


def compute_frontier(state: dict[str, Any]) -> dict[str, Any]:
    tasks: dict[str, dict[str, Any]] = state["tasks"]
    order: list[str] = state["task_order"]

    ready_frontier: list[dict[str, Any]] = []
    waiting_on_deps: list[dict[str, Any]] = []
    in_progress: list[dict[str, Any]] = []
    blocked_manual: list[dict[str, Any]] = []
    done: list[dict[str, Any]] = []

    def summary(t: dict[str, Any], unmet: list[str] | None = None) -> dict[str, Any]:
        item = {
            "id": t["id"],
            "title": t["title"],
            "file": t["file"],
            "status": t["status"],
            "slice_type": t["slice_type"],
            "blocked_by": t["blocked_by"],
        }
        if unmet is not None:
            item["unmet_blockers"] = unmet
        return item

    spec_claimable = state.get("spec_status") in {"ready", "in-progress"}
    waiting_on_spec: list[dict[str, Any]] = []

    for tid in order:
        t = tasks[tid]
        st = t["status"]
        unmet = [dep for dep in t["blocked_by"] if dep in tasks and tasks[dep]["status"] != "done"]
        if st == "done":
            done.append(summary(t))
        elif st == "in-progress":
            in_progress.append(summary(t))
        elif st == "blocked":
            blocked_manual.append(summary(t, unmet))
        elif st == "ready":
            if unmet:
                waiting_on_deps.append(summary(t, unmet))
            elif not spec_claimable:
                waiting_on_spec.append(summary(t))
            else:
                ready_frontier.append(summary(t))

    return {
        "ready_frontier": ready_frontier,
        "in_progress": in_progress,
        "waiting_on_deps": waiting_on_deps,
        "waiting_on_spec": waiting_on_spec,
        "blocked": blocked_manual,
        "done": done,
        "counts": {
            "total": len(order),
            "ready_frontier": len(ready_frontier),
            "in_progress": len(in_progress),
            "waiting_on_deps": len(waiting_on_deps),
            "waiting_on_spec": len(waiting_on_spec),
            "blocked": len(blocked_manual),
            "done": len(done),
        },
    }


def emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for key, val in payload.items():
        if isinstance(val, (dict, list)):
            print(f"{key}: {json.dumps(val, ensure_ascii=False)}")
        else:
            print(f"{key}: {val}")


def cmd_init(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    slug = validate_slug(args.slug, label="spec slug")
    spec_dir, spec_file, tasks_dir = _spec_paths(repo, slug)

    if spec_file.exists():
        raise TaskError(f"Spec already exists: {SPECS_REL_ROOT}/{slug}/spec.md")
    if spec_dir.exists() and not spec_dir.is_dir():
        raise TaskError(f"Expected directory at {SPECS_REL_ROOT}/{slug}, found a non-directory.")
    if tasks_dir.exists() and not tasks_dir.is_dir():
        raise TaskError(f"Expected directory at {SPECS_REL_ROOT}/{slug}/tasks, found a non-directory.")

    title = (args.title or slug.replace("-", " ").title()).strip()
    spec_content = (
        f"# Spec: {title}\n\n"
        f"- **Slug:** {slug}\n"
        "- **Status:** draft\n\n"
        "## Problem Statement\n\n"
        "<Describe the user-facing problem and motivation.>\n\n"
        "## Solution\n\n"
        "<Describe the desired external behavior and solution.>\n\n"
        "## Implementation Decisions\n\n"
        "- <Key architectural/interface/schema decisions; avoid volatile file paths or raw code dumps.>\n\n"
        "## Invariants & Test Seams\n\n"
        "- **Invariants:** <Core business/data invariants; link z-inv if high-risk.>\n"
        "- **Test Seams:** <Highest behavior-level seam(s) to test; prefer existing seams.>\n\n"
        "## Acceptance Criteria\n\n"
        "- [ ] <Executable verification command from docs/agents/verify.md and expected result>\n\n"
        "## Out of Scope\n\n"
        "- <Explicitly excluded scope for this spec.>\n"
    )
    _assert_writable_path(spec_file)
    _assert_writable_path(tasks_dir / ".probe")
    _commit_planned_writes([(spec_file, spec_content, "\n")])
    tasks_dir.mkdir(parents=True, exist_ok=True)

    emit(
        {
            "ok": True,
            "action": "init",
            "slug": slug,
            "spec_file": f"{SPECS_REL_ROOT}/{slug}/spec.md",
            "tasks_dir": f"{SPECS_REL_ROOT}/{slug}/tasks",
        },
        as_json=args.json,
    )
    return 0


def cmd_add_task(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    state = load_spec_and_tasks(repo, args.slug, strict=False)
    if state["errors"]:
        raise TaskError("Spec validation failed before adding task:\n- " + "\n- ".join(state["errors"]))

    task_slug = validate_slug(args.task_slug, label="task slug")
    slice_type = args.slice_type.lower()
    if slice_type not in VALID_SLICE_TYPES:
        raise TaskError(f"Invalid --slice-type {slice_type!r}; expected one of {sorted(VALID_SLICE_TYPES)}.")

    existing_nums = [int(tid) for tid in state["task_order"]]
    next_num = (max(existing_nums) + 1) if existing_nums else 1
    if next_num > 9999:
        raise TaskError("Maximum task ID (9999) reached for this spec.")
    tid = f"{next_num:02d}" if next_num < 100 else str(next_num)

    blocked_by, bb_errs = _parse_blocked_by(args.blocked_by or "none")
    if bb_errs:
        raise TaskError("; ".join(bb_errs))
    for dep in blocked_by:
        if dep == tid:
            raise TaskError(f"Task {tid} cannot block on itself.")
        if dep not in state["tasks"]:
            raise TaskError(f"Prerequisite task '{dep}' does not exist under {SPECS_REL_ROOT}/{args.slug}/tasks/.")

    rel_task = f"{SPECS_REL_ROOT}/{args.slug}/tasks/{tid}-{task_slug}.md"
    task_path = assert_safe_repo_path(repo, rel_task)
    if task_path.exists():
        raise TaskError(f"Task file already exists: {rel_task}")

    title = args.title.strip()
    if not title:
        raise TaskError("--title must be non-empty.")
    what_body = (args.what or f"Deliver end-to-end {title}.").strip()
    accept_items = [a.strip() for a in (args.accept or []) if a.strip()]
    if not accept_items:
        accept_items = [f"Verify {title} passes relevant commands from docs/agents/verify.md."]
    blocked_str = ", ".join(blocked_by) if blocked_by else "none"

    content = (
        f"# {tid}: {title}\n\n"
        f"- **ID:** {tid}\n"
        "- **Status:** ready\n"
        f"- **Slice Type:** {slice_type}\n"
        f"- **Blocked by:** {blocked_str}\n\n"
        "## What to Build\n\n"
        f"{what_body}\n\n"
        "## Acceptance Criteria\n\n"
        + "\n".join(f"- [ ] {item}" for item in accept_items)
        + "\n"
    )
    planned_writes: list[tuple[Path, str, str]] = [(task_path, content, "\n")]
    if state["spec_status"] == "completed":
        s_text, s_nl = _read_text_with_nl(state["spec_path"])
        planned_writes.insert(
            0, (state["spec_path"], _update_meta_field(s_text, "Status", "in-progress"), s_nl)
        )
    _commit_planned_writes(planned_writes)

    emit(
        {
            "ok": True,
            "action": "add-task",
            "slug": args.slug,
            "id": tid,
            "file": rel_task,
            "slice_type": slice_type,
            "blocked_by": blocked_by,
        },
        as_json=args.json,
    )
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    state = load_spec_and_tasks(repo, args.slug, strict=args.strict)
    ok = len(state["errors"]) == 0
    emit(
        {
            "ok": ok,
            "action": "validate",
            "slug": state["slug"],
            "strict": bool(args.strict),
            "spec_status": state["spec_status"],
            "task_count": len(state["task_order"]),
            "errors": state["errors"],
            "warnings": state["warnings"],
        },
        as_json=args.json,
    )
    return 0 if ok else 1


def cmd_frontier(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    state = load_spec_and_tasks(repo, args.slug, strict=False)
    if state["errors"]:
        raise TaskError("Spec/task validation failed:\n- " + "\n- ".join(state["errors"]))
    fr = compute_frontier(state)
    emit(
        {
            "ok": True,
            "action": "frontier",
            "slug": state["slug"],
            "spec_file": state["spec_file"],
            "spec_status": state["spec_status"],
            **fr,
        },
        as_json=args.json,
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    state = load_spec_and_tasks(repo, args.slug, strict=False)
    if state["errors"]:
        raise TaskError("Spec/task validation failed:\n- " + "\n- ".join(state["errors"]))
    fr = compute_frontier(state)
    total = fr["counts"]["total"]
    done_cnt = fr["counts"]["done"]
    pct = round((done_cnt / total) * 100, 1) if total else 0.0
    emit(
        {
            "ok": True,
            "action": "status",
            "slug": state["slug"],
            "spec_title": state["spec_title"],
            "spec_status": state["spec_status"],
            "progress_percent": pct,
            "counts": fr["counts"],
            "ready_frontier": fr["ready_frontier"],
            "in_progress": fr["in_progress"],
            "blocked": fr["blocked"],
            "warnings": state["warnings"],
        },
        as_json=args.json,
    )
    return 0


def _get_task_or_raise(state: dict[str, Any], raw_id: str) -> dict[str, Any]:
    tid = normalize_task_id(raw_id)
    task = state["tasks"].get(tid)
    if task is None:
        raise TaskError(f"Task '{tid}' not found under {SPECS_REL_ROOT}/{state['slug']}/tasks/.")
    return task


def _downstream_dependents(state: dict[str, Any], tid: str) -> list[dict[str, Any]]:
    return [
        state["tasks"][other]
        for other in state["task_order"]
        if tid in state["tasks"][other]["blocked_by"]
    ]


def cmd_claim(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    state = load_spec_and_tasks(repo, args.slug, strict=False)
    if state["errors"]:
        raise TaskError("Spec/task validation failed:\n- " + "\n- ".join(state["errors"]))
    if state["spec_status"] not in {"ready", "in-progress"}:
        raise TaskError(
            f"Cannot claim task while spec.md status is {state['spec_status']!r}; "
            "run 'taskctl.py ready-spec' to lock the spec first."
        )
    task = _get_task_or_raise(state, args.task_id)
    if task["status"] != "ready":
        raise TaskError(
            f"Cannot claim task {task['id']}: current status is {task['status']!r} (must be 'ready')."
        )
    unmet = [dep for dep in task["blocked_by"] if state["tasks"][dep]["status"] != "done"]
    if unmet:
        raise TaskError(
            f"Cannot claim task {task['id']}: prerequisite task(s) {unmet} are not 'done'."
        )

    text, nl = _read_text_with_nl(task["path"])
    updated = _update_meta_field(text, "Status", "in-progress")
    planned_writes: list[tuple[Path, str, str]] = [(task["path"], updated, nl)]
    spec_promoted = False
    if state["spec_status"] == "ready":
        s_text, s_nl = _read_text_with_nl(state["spec_path"])
        planned_writes.insert(
            0, (state["spec_path"], _update_meta_field(s_text, "Status", "in-progress"), s_nl)
        )
        spec_promoted = True
    _commit_planned_writes(planned_writes)

    emit(
        {
            "ok": True,
            "action": "claim",
            "slug": state["slug"],
            "id": task["id"],
            "file": task["file"],
            "status": "in-progress",
            "spec_promoted_to_in_progress": spec_promoted,
        },
        as_json=args.json,
    )
    return 0


def cmd_done(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    state = load_spec_and_tasks(repo, args.slug, strict=False)
    if state["errors"]:
        raise TaskError("Spec/task validation failed:\n- " + "\n- ".join(state["errors"]))
    if state["spec_status"] not in {"ready", "in-progress", "completed"}:
        raise TaskError(
            f"Cannot complete task while spec.md status is {state['spec_status']!r}; "
            "run 'taskctl.py ready-spec' to lock the spec first."
        )
    task = _get_task_or_raise(state, args.task_id)
    if task["status"] == "done":
        emit(
            {
                "ok": True,
                "action": "done",
                "slug": state["slug"],
                "id": task["id"],
                "file": task["file"],
                "status": "done",
                "changed": False,
            },
            as_json=args.json,
        )
        return 0
    if task["status"] not in {"in-progress", "ready"}:
        raise TaskError(
            f"Cannot complete task {task['id']}: current status is {task['status']!r} (reopen first if blocked)."
        )
    unmet = [dep for dep in task["blocked_by"] if state["tasks"][dep]["status"] != "done"]
    if unmet:
        raise TaskError(
            f"Cannot complete task {task['id']}: prerequisite task(s) {unmet} are not 'done'."
        )
    if task["acceptance_unchecked"] and not args.check_all:
        raise TaskError(
            f"Cannot mark task {task['id']} done: {len(task['acceptance_unchecked'])} unchecked acceptance item(s). "
            "Check them in the task file or pass --check-all after verifying every criterion."
        )

    text, nl = _read_text_with_nl(task["path"])
    if args.check_all:
        text = _check_all_acceptance_boxes(text)
    updated = _update_meta_field(text, "Status", "done")
    post_doc = parse_markdown_doc(updated)
    if post_doc["acceptance_unchecked"]:
        raise TaskError(
            f"Safety halt: {len(post_doc['acceptance_unchecked'])} acceptance item(s) in task {task['id']} "
            "could not be checked cleanly; task unchanged."
        )
    planned_writes: list[tuple[Path, str, str]] = [(task["path"], updated, nl)]
    if state["spec_status"] == "ready":
        s_text, s_nl = _read_text_with_nl(state["spec_path"])
        planned_writes.insert(
            0, (state["spec_path"], _update_meta_field(s_text, "Status", "in-progress"), s_nl)
        )
    _commit_planned_writes(planned_writes)

    new_state = load_spec_and_tasks(repo, args.slug, strict=False)
    fr = compute_frontier(new_state)
    emit(
        {
            "ok": True,
            "action": "done",
            "slug": state["slug"],
            "id": task["id"],
            "file": task["file"],
            "status": "done",
            "changed": True,
            "next_frontier": fr["ready_frontier"],
            "all_tasks_done": fr["counts"]["total"] > 0 and fr["counts"]["done"] == fr["counts"]["total"],
        },
        as_json=args.json,
    )
    return 0


def cmd_block(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    state = load_spec_and_tasks(repo, args.slug, strict=False)
    if state["errors"]:
        raise TaskError("Spec/task validation failed:\n- " + "\n- ".join(state["errors"]))
    task = _get_task_or_raise(state, args.task_id)
    active_down = [
        d["id"] for d in _downstream_dependents(state, task["id"]) if d["status"] in {"in-progress", "done"}
    ]
    if active_down:
        raise TaskError(
            f"Cannot block task {task['id']}: downstream dependent task(s) {active_down} are already in-progress/done."
        )

    text, nl = _read_text_with_nl(task["path"])
    updated = _update_meta_field(text, "Status", "blocked")
    if args.reason and args.reason.strip():
        reason_line = f"- **Blocked reason:** {args.reason.strip()}"
        has_notes = "Notes" in parse_markdown_doc(updated)["sections"]
        updated = (
            updated.rstrip("\n") + "\n" + reason_line + "\n"
            if has_notes
            else updated.rstrip("\n") + "\n\n## Notes\n\n" + reason_line + "\n"
        )
    planned_writes: list[tuple[Path, str, str]] = [(task["path"], updated, nl)]
    if state["spec_status"] == "completed":
        s_text, s_nl = _read_text_with_nl(state["spec_path"])
        planned_writes.insert(
            0, (state["spec_path"], _update_meta_field(s_text, "Status", "in-progress"), s_nl)
        )
    _commit_planned_writes(planned_writes)

    emit(
        {
            "ok": True,
            "action": "block",
            "slug": state["slug"],
            "id": task["id"],
            "file": task["file"],
            "status": "blocked",
        },
        as_json=args.json,
    )
    return 0


def cmd_reopen(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    state = load_spec_and_tasks(repo, args.slug, strict=False)
    if state["errors"]:
        raise TaskError("Spec/task validation failed:\n- " + "\n- ".join(state["errors"]))
    task = _get_task_or_raise(state, args.task_id)
    active_down = [
        d["id"] for d in _downstream_dependents(state, task["id"]) if d["status"] in {"in-progress", "done"}
    ]
    if active_down:
        raise TaskError(
            f"Cannot reopen task {task['id']}: downstream dependent task(s) {active_down} are already in-progress/done. Reopen them first."
        )

    text, nl = _read_text_with_nl(task["path"])
    updated = _update_meta_field(text, "Status", "ready")
    planned_writes: list[tuple[Path, str, str]] = [(task["path"], updated, nl)]
    if state["spec_status"] == "completed":
        s_text, s_nl = _read_text_with_nl(state["spec_path"])
        planned_writes.insert(
            0, (state["spec_path"], _update_meta_field(s_text, "Status", "in-progress"), s_nl)
        )
    _commit_planned_writes(planned_writes)

    emit(
        {
            "ok": True,
            "action": "reopen",
            "slug": state["slug"],
            "id": task["id"],
            "file": task["file"],
            "status": "ready",
        },
        as_json=args.json,
    )
    return 0


def cmd_ready_spec(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    state = load_spec_and_tasks(repo, args.slug, strict=True)
    if state["errors"]:
        raise TaskError("Cannot mark spec ready; fix validation errors first:\n- " + "\n- ".join(state["errors"]))
    if state["spec_status"] not in {"draft", "ready"}:
        raise TaskError(
            f"Cannot transition spec.md from {state['spec_status']!r} back to 'ready'."
        )
    active_tasks = [
        tid for tid in state["task_order"] if state["tasks"][tid]["status"] in {"in-progress", "done"}
    ]
    if active_tasks:
        raise TaskError(
            f"Cannot mark spec ready while task(s) {active_tasks} are already in-progress/done."
        )
    text, nl = _read_text_with_nl(state["spec_path"])
    _commit_planned_writes([(state["spec_path"], _update_meta_field(text, "Status", "ready"), nl)])
    emit(
        {
            "ok": True,
            "action": "ready-spec",
            "slug": state["slug"],
            "spec_file": state["spec_file"],
            "spec_status": "ready",
        },
        as_json=args.json,
    )
    return 0


def cmd_complete_spec(args: argparse.Namespace) -> int:
    repo = resolve_repo_root(Path(args.repo))
    state = load_spec_and_tasks(repo, args.slug, strict=True)
    if state["errors"]:
        raise TaskError("Cannot complete spec; fix validation errors first:\n- " + "\n- ".join(state["errors"]))
    if state["spec_status"] not in {"ready", "in-progress", "completed"}:
        raise TaskError(
            f"Cannot complete spec from status {state['spec_status']!r}; mark spec ready first."
        )
    if not state["task_order"]:
        raise TaskError("Cannot complete spec with 0 tasks under tasks/.")
    not_done = [tid for tid in state["task_order"] if state["tasks"][tid]["status"] != "done"]
    if not_done:
        raise TaskError(f"Cannot complete spec: task(s) {not_done} are not 'done'.")
    if state["spec_acceptance_unchecked"] and not args.check_all:
        raise TaskError(
            f"Cannot complete spec: {len(state['spec_acceptance_unchecked'])} unchecked acceptance item(s) in spec.md. "
            "Check them or pass --check-all after verifying."
        )

    text, nl = _read_text_with_nl(state["spec_path"])
    if args.check_all:
        text = _check_all_acceptance_boxes(text)
    updated = _update_meta_field(text, "Status", "completed")
    post_doc = parse_markdown_doc(updated)
    if post_doc["acceptance_unchecked"]:
        raise TaskError(
            f"Safety halt: {len(post_doc['acceptance_unchecked'])} acceptance item(s) in spec.md "
            "could not be checked cleanly; spec unchanged."
        )
    _commit_planned_writes([(state["spec_path"], updated, nl)])

    emit(
        {
            "ok": True,
            "action": "complete-spec",
            "slug": state["slug"],
            "spec_file": state["spec_file"],
            "spec_status": "completed",
        },
        as_json=args.json,
    )
    return 0


def _norm_nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _is_git_repo_dir(path: Path) -> bool:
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


def _git_tracked_state(repo_root: Path) -> tuple[set[str], set[str], bool]:
    """Return (tracked_nfc, tracked_low, case_insensitive); fail closed if repo is Git and git ls-files fails."""
    if resolve_git_common_dir(repo_root) is None:
        return set(), set(), False
    ls = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--stage", "-z"],
        capture_output=True,
    )
    if ls.returncode != 0:
        detail = os.fsdecode(ls.stderr or ls.stdout).strip()
        raise TaskError(f"Refusing cleanup because git ls-files failed (fail-closed): {detail}")
    head_ok = (
        subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", "HEAD"],
            capture_output=True,
        ).returncode
        == 0
    )
    tracked: set[str] = set()
    for raw_item in (ls.stdout or b"").split(b"\0"):
        if raw_item and b"\t" in raw_item:
            _meta, raw_path = raw_item.split(b"\t", 1)
            item = os.fsdecode(raw_path)
            tracked.add(_norm_nfc(item))
    if head_ok:
        ht = subprocess.run(
            ["git", "-C", str(repo_root), "ls-tree", "-r", "-z", "HEAD"],
            capture_output=True,
        )
        if ht.returncode != 0:
            detail = os.fsdecode(ht.stderr or ht.stdout).strip()
            raise TaskError(f"Refusing cleanup because git ls-tree HEAD failed (fail-closed): {detail}")
        for raw_item in (ht.stdout or b"").split(b"\0"):
            if raw_item and b"\t" in raw_item:
                _meta, raw_path = raw_item.split(b"\t", 1)
                item = os.fsdecode(raw_path)
                tracked.add(_norm_nfc(item))
    ci_proc = subprocess.run(
        ["git", "-C", str(repo_root), "config", "--bool", "--get", "core.ignorecase"],
        capture_output=True,
        text=True,
    )
    ci = ci_proc.returncode == 0 and ci_proc.stdout.strip().lower() == "true"
    if not ci and (repo_root / ".git").exists() and (repo_root / ".GIT").exists():
        try:
            ci = os.path.samefile(repo_root / ".git", repo_root / ".GIT")
        except OSError:
            ci = False
    tracked_low = {p.lower() for p in tracked} if ci else set()
    return tracked, tracked_low, ci


def _is_hard_protected_name(name: str) -> bool:
    low = _norm_nfc(name).lower()
    if low in HARD_PROTECTED_NAMES:
        return True
    return any(fnmatch.fnmatch(low, pat) for pat in HARD_PROTECTED_GLOBS)


def _safe_clean_spec_dir(
    repo_root: Path,
    slug: str,
    *,
    force: bool,
    dry_run: bool,
) -> dict[str, Any]:
    spec_dir, _spec_file, _tasks_dir = _spec_paths(repo_root, slug)
    rel_spec_dir = f"{SPECS_REL_ROOT}/{slug}"
    if not spec_dir.exists():
        raise TaskError(f"Spec directory does not exist: {rel_spec_dir}")
    if spec_dir.is_symlink() or not spec_dir.is_dir():
        raise TaskError(f"Expected regular directory at {rel_spec_dir}.")

    if not force:
        state = load_spec_and_tasks(repo_root, slug, strict=True)
        if state["errors"]:
            raise TaskError(
                f"Refusing to clean '{slug}': spec/task validation failed ({'; '.join(state['errors'])})."
            )
        if state["spec_status"] != "completed":
            raise TaskError(
                f"Refusing to clean '{slug}': spec status is {state['spec_status']!r} "
                "(complete the spec first or pass --force for this slug)."
            )
        if not state["task_order"] or any(state["tasks"][tid]["status"] != "done" for tid in state["task_order"]):
            raise TaskError(f"Refusing to clean '{slug}': not all tasks are 'done'.")
        if state["spec_acceptance_unchecked"]:
            raise TaskError(f"Refusing to clean '{slug}': unchecked spec acceptance items remain.")

    tracked_nfc, tracked_low, ci = _git_tracked_state(repo_root)
    real_root = repo_root.resolve()
    real_spec_dir = spec_dir.resolve()
    if real_spec_dir == real_root or not real_spec_dir.is_relative_to(real_root):
        raise TaskError(f"Refusing to clean path escaping repository: {rel_spec_dir}")

    def _is_tracked(rel_posix: str) -> bool:
        nfc = _norm_nfc(rel_posix)
        return nfc in tracked_nfc or (ci and nfc.lower() in tracked_low)

    files_to_delete: list[Path] = []
    dirs_to_delete: list[Path] = []
    total_bytes = 0

    def _preflight(node: Path) -> None:
        nonlocal total_bytes
        if node.is_symlink():
            rel = node.relative_to(real_root).as_posix()
            if _is_hard_protected_name(node.name) or _is_tracked(rel):
                raise TaskError(f"Refusing to clean protected or tracked entry: {rel}")
            target = node.resolve(strict=False)
            if target == real_root or not target.is_relative_to(real_root):
                raise TaskError(f"Refusing to clean symlink escaping repository: {rel}")
            files_to_delete.append(node)
            return
        if node.is_dir():
            rel = node.relative_to(real_root).as_posix()
            if _is_hard_protected_name(node.name) or _is_git_repo_dir(node) or _is_tracked(rel):
                raise TaskError(f"Refusing to clean protected directory or nested Git repo: {rel}")
            resolved = node.resolve()
            if resolved != real_spec_dir and not resolved.is_relative_to(real_spec_dir):
                raise TaskError(f"Refusing to traverse path escaping spec directory: {rel}")
            for child in sorted(node.iterdir(), key=lambda p: p.name):
                _preflight(child)
            dirs_to_delete.append(node)
            return
        if node.is_file():
            rel = node.relative_to(real_root).as_posix()
            resolved = node.resolve()
            if not resolved.is_relative_to(real_spec_dir):
                raise TaskError(f"Refusing to clean file escaping spec directory: {rel}")
            if _is_hard_protected_name(node.name) or _is_tracked(rel):
                raise TaskError(f"Refusing to clean protected or Git-tracked file: {rel}")
            try:
                total_bytes += node.lstat().st_size
            except OSError as exc:
                raise TaskError(f"Cannot stat file before cleanup {rel}: {exc}") from exc
            files_to_delete.append(node)
            return
        raise TaskError(f"Refusing to clean unsupported filesystem entry: {node}")

    _preflight(spec_dir)

    if not dry_run:
        for d in dirs_to_delete:
            if not os.access(d, os.W_OK | os.X_OK):
                raise TaskError(f"Directory is not writable for cleanup: {d}")
        if not os.access(spec_dir.parent, os.W_OK | os.X_OK):
            raise TaskError(f"Parent directory is not writable for cleanup: {spec_dir.parent}")
        try:
            for f in files_to_delete:
                f.unlink()
            for d in dirs_to_delete:
                d.rmdir()
        except OSError as exc:
            raise TaskError(f"Failed cleaning {rel_spec_dir}: {exc}") from exc

    return {
        "slug": slug,
        "path": rel_spec_dir,
        "bytes": total_bytes,
        "files_removed": len(files_to_delete),
    }


def cmd_clean(args: argparse.Namespace) -> int:
    if args.all and args.slug:
        raise TaskError("Cannot specify both <slug> and --all.")
    if not args.all and not args.slug:
        raise TaskError("Provide either <slug> or --all.")
    if args.all and args.force:
        raise TaskError("Refusing --force with --all; clean an incomplete spec individually with '<slug> --force'.")

    repo = resolve_repo_root(Path(args.repo))
    cleaned: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    reclaimed = 0

    if args.slug:
        slug = validate_slug(args.slug, label="spec slug")
        ctx = contextlib.nullcontext() if args.dry_run else _spec_lock(repo, slug)
        with ctx:
            item = _safe_clean_spec_dir(repo, slug, force=bool(args.force), dry_run=bool(args.dry_run))
        cleaned.append(item)
        reclaimed += item["bytes"]
    else:
        tasks_root = assert_safe_repo_path(repo, SPECS_REL_ROOT)
        if tasks_root.exists():
            if not tasks_root.is_dir():
                raise TaskError(f"Expected directory at {SPECS_REL_ROOT}, found a non-directory.")
            for entry in sorted(tasks_root.iterdir(), key=lambda p: p.name):
                name = entry.name
                if name.startswith("."):
                    continue
                if entry.is_symlink() or not entry.is_dir():
                    skipped.append({"slug": name, "reason": "not a regular spec directory"})
                    continue
                if not SLUG_RE.fullmatch(name):
                    skipped.append({"slug": name, "reason": "invalid spec slug directory name"})
                    continue
                ctx = contextlib.nullcontext() if args.dry_run else _spec_lock(repo, name)
                try:
                    with ctx:
                        item = _safe_clean_spec_dir(repo, name, force=False, dry_run=bool(args.dry_run))
                    cleaned.append(item)
                    reclaimed += item["bytes"]
                except TaskError as exc:
                    skipped.append({"slug": name, "reason": str(exc)})

    emit(
        {
            "ok": True,
            "action": "clean",
            "dry_run": bool(args.dry_run),
            "cleaned": cleaned,
            "skipped": skipped,
            "reclaimed_bytes": reclaimed,
        },
        as_json=args.json,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=argparse.SUPPRESS, help="Target Git repository path.")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")

    parser = argparse.ArgumentParser(
        prog="taskctl.py",
        description="Deterministic Spec & Task-Graph (DAG) CLI for .workflow/tasks/<slug>/.",
    )
    parser.add_argument("--repo", default=".", help="Target Git repository path.")
    parser.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", parents=[common], help="Initialize .workflow/tasks/<slug>/spec.md and tasks/.")
    p_init.add_argument("slug", help="Feature slug (lowercase alphanumeric + hyphens).")
    p_init.add_argument("--title", default=None, help="Human-readable spec title.")
    p_init.set_defaults(func=cmd_init)

    p_add = sub.add_parser("add-task", parents=[common], help="Create next numbered task card under tasks/.")
    p_add.add_argument("slug", help="Feature spec slug.")
    p_add.add_argument("task_slug", help="Short task slug (lowercase alphanumeric + hyphens).")
    p_add.add_argument("--title", required=True, help="Task title.")
    p_add.add_argument("--blocked-by", default="none", help="Comma-separated prerequisite task IDs or 'none'.")
    p_add.add_argument("--slice-type", default="vertical", choices=sorted(VALID_SLICE_TYPES))
    p_add.add_argument("--what", default=None, help="End-to-end behavior description.")
    p_add.add_argument("--accept", action="append", default=None, help="Acceptance criterion (repeatable).")
    p_add.set_defaults(func=cmd_add_task)

    p_val = sub.add_parser("validate", parents=[common], help="Validate spec sections, task metadata, and DAG invariants.")
    p_val.add_argument("slug", help="Feature spec slug.")
    p_val.add_argument("--strict", action="store_true", help="Require all spec sections filled (no placeholders).")
    p_val.set_defaults(func=cmd_validate)

    p_fr = sub.add_parser("frontier", parents=[common], help="Compute ready unblocked task frontier.")
    p_fr.add_argument("slug", help="Feature spec slug.")
    p_fr.set_defaults(func=cmd_frontier)

    p_st = sub.add_parser("status", parents=[common], help="Show overall spec and task progress.")
    p_st.add_argument("slug", help="Feature spec slug.")
    p_st.set_defaults(func=cmd_status)

    p_cl = sub.add_parser("claim", parents=[common], help="Claim an unblocked ready task (ready -> in-progress).")
    p_cl.add_argument("slug", help="Feature spec slug.")
    p_cl.add_argument("task_id", help="Numeric task ID (e.g. 01).")
    p_cl.set_defaults(func=cmd_claim)

    p_dn = sub.add_parser("done", parents=[common], help="Mark a task done after verifying acceptance criteria.")
    p_dn.add_argument("slug", help="Feature spec slug.")
    p_dn.add_argument("task_id", help="Numeric task ID (e.g. 01).")
    p_dn.add_argument("--check-all", action="store_true", help="Check all acceptance checkboxes before marking done.")
    p_dn.set_defaults(func=cmd_done)

    p_bl = sub.add_parser("block", parents=[common], help="Mark a task blocked with optional reason.")
    p_bl.add_argument("slug", help="Feature spec slug.")
    p_bl.add_argument("task_id", help="Numeric task ID (e.g. 01).")
    p_bl.add_argument("--reason", default=None, help="Reason the task is blocked.")
    p_bl.set_defaults(func=cmd_block)

    p_ro = sub.add_parser("reopen", parents=[common], help="Reopen a task back to ready (if no downstream is active).")
    p_ro.add_argument("slug", help="Feature spec slug.")
    p_ro.add_argument("task_id", help="Numeric task ID (e.g. 01).")
    p_ro.set_defaults(func=cmd_reopen)

    p_rs = sub.add_parser("ready-spec", parents=[common], help="Strictly validate spec.md and mark it ready.")
    p_rs.add_argument("slug", help="Feature spec slug.")
    p_rs.set_defaults(func=cmd_ready_spec)

    p_cs = sub.add_parser("complete-spec", parents=[common], help="Verify all tasks done and mark spec completed.")
    p_cs.add_argument("slug", help="Feature spec slug.")
    p_cs.add_argument("--check-all", action="store_true", help="Check all spec acceptance boxes before completing.")
    p_cs.set_defaults(func=cmd_complete_spec)

    p_cln = sub.add_parser("clean", parents=[common], help="Safely remove completed task spec directories under .workflow/tasks/.")
    p_cln.add_argument("slug", nargs="?", default=None, help="Specific feature spec slug to clean.")
    p_cln.add_argument("--all", action="store_true", help="Clean all validated 'completed' specs under .workflow/tasks/.")
    p_cln.add_argument("--force", action="store_true", help="Allow cleaning an incomplete single spec (forbidden with --all).")
    p_cln.add_argument("--dry-run", action="store_true", help="Preview what would be cleaned without deleting anything.")
    p_cln.set_defaults(func=cmd_clean)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command in MUTATING_COMMANDS:
            repo = resolve_repo_root(Path(args.repo))
            slug = validate_slug(args.slug, label="spec slug")
            with _spec_lock(repo, slug):
                return args.func(args)
        return args.func(args)
    except TaskError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
