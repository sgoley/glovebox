"""Hash-chained append-only audit log primitives.

Each audit line carries ``seq``, ``prev_hash`` and ``entry_hash`` so that any
tampering, deletion, or reordering of entries breaks verification of the chain.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GENESIS_HASH = "0" * 64

__all__ = [
    "GENESIS_HASH",
    "AuditChainVerdict",
    "append_chained_audit_entry",
    "compute_entry_hash",
    "read_audit_chain_head",
    "verify_audit_chain",
]


@dataclass(frozen=True)
class AuditChainVerdict:
    passed: bool
    entry_count: int
    chain_root: str
    errors: list[str] = field(default_factory=list)


def compute_entry_hash(entry: Mapping[str, Any]) -> str:
    """SHA-256 over the canonical JSON of an entry, excluding ``entry_hash``."""

    payload = dict(entry)
    payload.pop("entry_hash", None)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def append_chained_audit_entry(
    audit_log_path: str | Path, record: Mapping[str, Any]
) -> dict[str, Any]:
    """Append one hash-chained entry to the audit log and return it."""

    audit_log_path = Path(audit_log_path)
    audit_log_path.parent.mkdir(parents=True, exist_ok=True)

    prev_seq = 0
    prev_hash = GENESIS_HASH
    if audit_log_path.exists():
        lines = [
            line
            for line in audit_log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if lines:
            last_raw_line = lines[-1]
            try:
                last = json.loads(last_raw_line)
            except json.JSONDecodeError:
                last = {}
            if not isinstance(last, dict):
                last = {}
            prev_seq = int(last.get("seq", len(lines)))
            prev_hash = str(
                last.get("entry_hash")
                or hashlib.sha256(last_raw_line.encode("utf-8")).hexdigest()
            )

    entry = dict(record)
    entry["seq"] = prev_seq + 1
    entry["prev_hash"] = prev_hash
    entry["entry_hash"] = compute_entry_hash(entry)

    with audit_log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
    return entry


def read_audit_chain_head(audit_log_path: str | Path) -> tuple[str | None, int]:
    """Return the current chain head hash and entry count, or ``(None, 0)``."""

    audit_log_path = Path(audit_log_path)
    if not audit_log_path.exists():
        return None, 0
    lines = [
        line
        for line in audit_log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not lines:
        return None, 0
    last_raw_line = lines[-1]
    try:
        last = json.loads(last_raw_line)
    except json.JSONDecodeError:
        last = None
    if isinstance(last, dict) and last.get("entry_hash"):
        return str(last["entry_hash"]), len(lines)
    return hashlib.sha256(last_raw_line.encode("utf-8")).hexdigest(), len(lines)


def verify_audit_chain(
    audit_log_path: str | Path,
    *,
    expected_root: str | None = None,
    expected_count: int | None = None,
) -> AuditChainVerdict:
    """Verify the integrity of a hash-chained audit log, failing closed."""

    audit_log_path = Path(audit_log_path)
    errors: list[str] = []
    if not audit_log_path.exists():
        return AuditChainVerdict(
            passed=False,
            entry_count=0,
            chain_root=GENESIS_HASH,
            errors=[f"Audit log file not found: {audit_log_path}"],
        )

    lines = audit_log_path.read_text(encoding="utf-8").splitlines()
    count = 0
    expected_prev = GENESIS_HASH
    last_hash = GENESIS_HASH
    idx = 0
    for raw_line in lines:
        if not raw_line.strip():
            continue
        idx += 1
        try:
            entry = json.loads(raw_line)
        except json.JSONDecodeError:
            errors.append(f"Line {idx}: corrupted JSON entry")
            last_hash = hashlib.sha256(raw_line.encode("utf-8")).hexdigest()
            expected_prev = last_hash
            count += 1
            continue
        if not isinstance(entry, dict):
            errors.append(f"Line {idx}: entry is not a JSON object")
            count += 1
            continue
        if entry.get("seq") != idx:
            errors.append(
                f"Line {idx}: sequence mismatch (expected seq {idx}, "
                f"found {entry.get('seq')!r}) — entries dropped, reordered, or forged"
            )
        if entry.get("prev_hash") != expected_prev:
            errors.append(
                f"Line {idx}: prev_hash mismatch — chain continuity broken"
            )
        expected_entry_hash = compute_entry_hash(entry)
        if entry.get("entry_hash") != expected_entry_hash:
            errors.append(f"Line {idx}: entry_hash mismatch — entry tampered")
        last_hash = str(entry.get("entry_hash") or expected_entry_hash)
        expected_prev = last_hash
        count += 1

    chain_root = last_hash if count else GENESIS_HASH
    if expected_count is not None and count != expected_count:
        errors.append(
            f"Entry count mismatch: expected {expected_count}, found {count}"
        )
    if expected_root is not None and chain_root != expected_root:
        errors.append(
            f"Chain root mismatch: expected {expected_root}, found {chain_root}"
        )
    return AuditChainVerdict(
        passed=not errors, entry_count=count, chain_root=chain_root, errors=errors
    )
