"""Representative-data seeding and PII sanitization contracts."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from cleanroom.protocols.engine import EngineAdapter


class PiiTransform(StrEnum):
    PASS = "pass"
    REDACT = "redact"
    SALTED_HASH = "salted_hash"
    FORMAT_PRESERVING_FAKE = "format_preserving_fake"
    DATE_SHIFT = "date_shift"
    DROP = "drop"


@dataclass(frozen=True)
class SeedReport:
    strategy: str
    tables: list[str] = field(default_factory=list)
    rows_loaded: int = 0
    sanitized_fields: list[str] = field(default_factory=list)
    immutable_snapshot: bool = True
    details: dict[str, Any] = field(default_factory=dict)


class Sanitizer(Protocol):
    def transform(self, value: Any, action: PiiTransform, params: dict[str, Any]) -> Any:
        """Transform one value according to a declarative PII rule."""


class DataSeeder(ABC):
    @abstractmethod
    def seed(self, engine: EngineAdapter) -> SeedReport:
        """Materialize sanitized fixture data before user or agent code runs."""
