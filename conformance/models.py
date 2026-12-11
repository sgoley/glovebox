"""JSON-serializable conformance result models."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Literal


@dataclass
class StateFingerprint:
    namespace: str
    object_hashes: dict[str, str]
    digest: str


@dataclass
class TableSnapshot:
    name: str
    columns: dict[str, str]
    row_count: int
    checksum: str


@dataclass
class ProbeResult:
    name: str
    category: Literal["positive", "adversarial"]
    passed: bool
    detail: str


@dataclass
class MutationDiffReport:
    passed: bool
    missing_tables: list[str] = field(default_factory=list)
    unexpected_tables: list[str] = field(default_factory=list)
    schema_mismatches: list[str] = field(default_factory=list)
    row_count_mismatches: list[str] = field(default_factory=list)
    checksum_mismatches: list[str] = field(default_factory=list)
    pii_violations: list[str] = field(default_factory=list)
    baseline_mutated: bool = False
    forbidden_mutated: bool = False
    stray_namespaces: list[str] = field(default_factory=list)
    unaudited_queries: list[str] = field(default_factory=list)


@dataclass
class ConformanceReport:
    substrate: str
    run_id: str
    container_mode: bool
    passed: bool
    phases: dict[str, bool]
    probes: list[ProbeResult]
    mutation_diff: MutationDiffReport
    orphan_sweep_reclaimed: list[str]
    summary: str

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
