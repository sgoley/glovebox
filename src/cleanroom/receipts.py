"""Fingerprint-backed execution and verification receipts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal


def _fingerprint(data):
    clean = dict(data)
    clean.pop("sha256_fingerprint", None)
    return hashlib.sha256(
        json.dumps(clean, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


@dataclass
class ExecutionReceipt:
    receipt_id: str
    invocation_id: str
    tool_name: str
    gate_type: str
    status: Literal["passed", "failed", "skipped"]
    target_assets: list[str] = field(default_factory=list)
    summary: str = ""
    artifact_paths: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    timestamp_utc: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    sha256_fingerprint: str = ""

    def __post_init__(self):
        if not self.sha256_fingerprint:
            self.sha256_fingerprint = _fingerprint(asdict(self))

    def valid_fingerprint(self):
        return self.sha256_fingerprint == _fingerprint(asdict(self))

    def write(self, receipts_dir):
        path = Path(receipts_dir) / f"{self.receipt_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), sort_keys=True, indent=2))
        return path

    @classmethod
    def load(cls, path):
        return cls(**json.loads(Path(path).read_text()))


@dataclass
class ChangeBundle:
    target_assets: list[str] = field(default_factory=list)
    receipts: list[ExecutionReceipt] = field(default_factory=list)


@dataclass
class GateVerdict:
    passed: bool
    missing_gates: list[str] = field(default_factory=list)
    failed_gates: list[str] = field(default_factory=list)
    tampered_receipts: list[str] = field(default_factory=list)


class ReceiptGate:
    @staticmethod
    def prove_completion(required_gates, receipts):
        tampered = [r.receipt_id for r in receipts if not r.valid_fingerprint()]
        missing = []
        failed = []
        for gate in required_gates:
            matches = [r for r in receipts if r.gate_type == gate and r.valid_fingerprint()]
            if not matches:
                missing.append(gate)
            elif not any(r.status == "passed" for r in matches):
                failed.append(gate)
        return GateVerdict(not (missing or failed or tampered), missing, failed, tampered)
