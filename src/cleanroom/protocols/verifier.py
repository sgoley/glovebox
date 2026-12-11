"""Declarative verification gate contract."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from cleanroom.manifest import VerificationGate
from cleanroom.protocols.engine import EngineAdapter


class VerificationStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    ERROR = "error"


@dataclass(frozen=True)
class VerificationResult:
    gate: str
    status: VerificationStatus
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)


class Verifier(ABC):
    @abstractmethod
    def verify(self, gate: VerificationGate, engine: EngineAdapter) -> VerificationResult:
        """Evaluate one manifest verification gate."""
