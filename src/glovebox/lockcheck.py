"""Dependency lockfile drift checks against a repository base reference."""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass
class LockDriftItem:
    path: str
    status: Literal["unchanged", "modified", "added", "deleted"]
    base_sha256: str | None
    current_sha256: str | None


@dataclass
class LockCheckReport:
    passed: bool
    mode: str
    base_ref: str
    checked_files: list[LockDriftItem]
    summary: str


def _sha256(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def run_lock_check(
    repo_dir: Path,
    files: list[str],
    base_ref: str = "main",
    mode: Literal["strict", "warn"] = "strict",
) -> LockCheckReport:
    """Compare current lockfile bytes to ``base_ref`` without requiring tracked files."""
    if mode not in ("strict", "warn"):
        raise ValueError("mode must be 'strict' or 'warn'")
    root = Path(repo_dir).resolve()
    results: list[LockDriftItem] = []

    for relative_path in files:
        base_result = subprocess.run(
            ["git", "show", f"{base_ref}:{relative_path}"],
            cwd=root,
            capture_output=True,
            check=False,
        )
        base_data = base_result.stdout if base_result.returncode == 0 else None
        current_path = root / relative_path
        try:
            current_data = current_path.read_bytes() if current_path.is_file() else None
        except OSError:
            current_data = None

        base_hash = _sha256(base_data)
        current_hash = _sha256(current_data)
        if base_hash == current_hash:
            status: Literal["unchanged", "modified", "added", "deleted"] = "unchanged"
        elif base_data is None:
            status = "added"
        elif current_data is None:
            status = "deleted"
        else:
            status = "modified"
        results.append(LockDriftItem(relative_path, status, base_hash, current_hash))

    drift = [item for item in results if item.status != "unchanged"]
    if drift:
        details = ", ".join(f"{item.path} ({item.status})" for item in drift)
        summary = f"Detected lockfile drift in {len(drift)} of {len(results)} file(s): {details}"
    else:
        summary = f"No lockfile drift across {len(results)} file(s) from {base_ref}"
    return LockCheckReport(
        passed=mode == "warn" or not drift,
        mode=mode,
        base_ref=base_ref,
        checked_files=results,
        summary=summary,
    )
