"""Patch-scope verification for workspace changes crossing session boundaries."""

from __future__ import annotations

import fnmatch
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    ".github/workflows/**",
    ".git/hooks/**",
    "glovebox.yaml",
    "docker/**",
)


@dataclass(frozen=True)
class BridgeAirlockVerdict:
    passed: bool
    changed_paths: list[str]
    protected_violations: list[str] = field(default_factory=list)
    outside_writable_paths: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _normalize_rel_path(raw: str, *, strip_diff_prefix: bool = False) -> str:
    """Normalize a workspace-relative POSIX path and reject escape attempts."""
    value = raw.strip().replace("\\", "/")
    if value.startswith("/workspace/"):
        value = value[len("/workspace/") :]
    while value.startswith("./"):
        value = value[2:]
    parts = [part for part in value.split("/") if part and part != "."]
    if strip_diff_prefix and len(parts) > 1 and parts[0] in {"a", "b"}:
        parts = parts[1:]
    if not parts:
        raise ValueError("path is empty")
    if value.startswith("/") or (len(value) >= 2 and value[1] == ":"):
        raise ValueError(f"absolute path is not workspace-relative: {raw!r}")
    if ".." in parts:
        raise ValueError(f"path traversal is not allowed: {raw!r}")
    return "/".join(parts)


def _glob_match(path: str, pattern: str) -> bool:
    """Match a normalized path against a glob, with ``**`` crossing directories."""
    normalized_pattern = pattern.strip().replace("\\", "/")
    if normalized_pattern.startswith("/workspace/"):
        normalized_pattern = normalized_pattern[len("/workspace/") :]
    while normalized_pattern.startswith("./"):
        normalized_pattern = normalized_pattern[2:]
    normalized_pattern = normalized_pattern.strip("/")
    if not normalized_pattern:
        return False
    if not any(char in normalized_pattern for char in "*?["):
        return path == normalized_pattern or path.startswith(normalized_pattern + "/")

    pattern_parts = tuple(part for part in normalized_pattern.split("/") if part)
    path_parts = tuple(part for part in path.split("/") if part)

    @cache
    def match(pattern_index: int, path_index: int) -> bool:
        if pattern_index == len(pattern_parts):
            return path_index == len(path_parts)
        pattern_part = pattern_parts[pattern_index]
        if pattern_part == "**":
            return match(pattern_index + 1, path_index) or (
                path_index < len(path_parts) and match(pattern_index, path_index + 1)
            )
        return (
            path_index < len(path_parts)
            and fnmatch.fnmatchcase(path_parts[path_index], pattern_part)
            and match(pattern_index + 1, path_index + 1)
        )

    return match(0, 0)

def _unquote(value: str) -> str:
    value = value.strip()
    if not value:
        return value
    if not value.startswith('"'):
        return value
    try:
        parts = shlex.split(value)
    except ValueError:
        return value.strip('"')
    return parts[0] if parts else ""


def _diff_paths_from_header(line: str) -> list[str]:
    try:
        parts = shlex.split(line)
    except ValueError:
        parts = line.split()
    paths: list[str] = []
    if len(parts) >= 4 and parts[0] == "diff" and parts[1] == "--git":
        paths.extend([parts[2], parts[3]])
    return paths


def extract_patch_paths(patch_text: str) -> list[str]:
    """Extract sorted unique workspace-relative file paths from a git unified diff."""
    found: set[str] = set()
    for line in patch_text.splitlines():
        raw_paths: list[str] = []
        strip_diff_prefix = False
        if line.startswith("diff --git "):
            raw_paths = _diff_paths_from_header(line)
            strip_diff_prefix = True
        elif line.startswith(("--- ", "+++ ")):
            candidate = _unquote(line[4:])
            if candidate != "/dev/null":
                raw_paths = [candidate]
                strip_diff_prefix = True
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            raw_paths = [_unquote(line.split(" ", 2)[2])]
        for raw_path in raw_paths:
            normalized = _normalize_rel_path(raw_path, strip_diff_prefix=strip_diff_prefix)
            found.add(normalized)
    return sorted(found)


def _looks_like_diff(value: str) -> bool:
    return "\n" in value or value.startswith(("diff --git ", "--- "))


def _normalize_writable_path(raw: str) -> str:
    value = raw.strip().replace("\\", "/")
    if value in {"/workspace", ".", "**"}:
        return "**"
    if value.startswith("/workspace/"):
        value = value[len("/workspace/") :]
    while value.startswith("./"):
        value = value[2:]
    return value.strip("/")


def verify_patch_scope(
    changed_paths_or_patch: Sequence[str] | str | Path,
    *,
    writable_paths: Sequence[str] | None = None,
    protected_paths: Sequence[str] | None = None,
    allow_protected_paths: Sequence[str] | None = None,
    use_default_protected: bool = True,
) -> BridgeAirlockVerdict:
    """Verify changed paths stay inside writable scope and outside protected scope."""
    errors: list[str] = []
    changed_paths: list[str] = []

    if isinstance(changed_paths_or_patch, Path):
        try:
            patch_text = changed_paths_or_patch.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"Could not read patch file {changed_paths_or_patch}: {exc}")
        else:
            try:
                changed_paths = extract_patch_paths(patch_text)
            except ValueError as exc:
                errors.append(f"Unsafe patch path: {exc}")
    elif isinstance(changed_paths_or_patch, str):
        if _looks_like_diff(changed_paths_or_patch):
            try:
                changed_paths = extract_patch_paths(changed_paths_or_patch)
            except ValueError as exc:
                errors.append(f"Unsafe patch path: {exc}")
        else:
            try:
                changed_paths = [_normalize_rel_path(changed_paths_or_patch)]
            except ValueError as exc:
                errors.append(str(exc))
    else:
        normalized: list[str] = []
        for raw_path in changed_paths_or_patch:
            try:
                normalized.append(_normalize_rel_path(raw_path))
            except ValueError as exc:
                errors.append(str(exc))
        changed_paths = sorted(set(normalized))

    active_protected = tuple(protected_paths or ())
    if use_default_protected:
        active_protected = DEFAULT_PROTECTED_PATHS + active_protected
    allow_overrides = tuple(allow_protected_paths or ())

    protected_violations = sorted(
        {
            path
            for path in changed_paths
            if any(_glob_match(path, pattern) for pattern in active_protected)
            and not any(_glob_match(path, pattern) for pattern in allow_overrides)
        }
    )

    normalized_writable = [_normalize_writable_path(path) for path in writable_paths or ()]
    normalized_writable = [path for path in normalized_writable if path]
    whole_workspace = not normalized_writable or "**" in normalized_writable
    outside_writable_paths: list[str] = []
    if not whole_workspace:
        outside_writable_paths = sorted(
            {
                path
                for path in changed_paths
                if not any(_glob_match(path, pattern) for pattern in normalized_writable)
            }
        )

    if protected_violations:
        errors.append(
            "Patch touches protected paths: " + ", ".join(protected_violations)
        )
    if outside_writable_paths:
        errors.append(
            "Patch touches paths outside writable scope: " + ", ".join(outside_writable_paths)
        )

    passed = not (protected_violations or outside_writable_paths or errors)
    return BridgeAirlockVerdict(
        passed=passed,
        changed_paths=changed_paths,
        protected_violations=protected_violations,
        outside_writable_paths=outside_writable_paths,
        errors=errors,
    )


__all__ = [
    "DEFAULT_PROTECTED_PATHS",
    "BridgeAirlockVerdict",
    "extract_patch_paths",
    "verify_patch_scope",
]
