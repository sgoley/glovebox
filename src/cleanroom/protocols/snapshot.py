"""Read-only upstream operational snapshot collection contract."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from cleanroom.manifest import UpstreamSnapshot


@dataclass(frozen=True)
class SnapshotArtifact:
    """A sanitized artifact cached by the trusted host before sandbox launch."""

    snapshot_id: str
    source: str
    path: Path
    collected_at: datetime
    metadata: dict[str, Any] = field(default_factory=dict)


class UpstreamSnapshotCollector(ABC):
    """Host-side collector for bounded, redacted, read-only upstream context."""

    @abstractmethod
    def collect(self, config: UpstreamSnapshot) -> list[SnapshotArtifact]:
        """Pull bounded artifacts and operational records for one snapshot definition."""

    @abstractmethod
    def redact(self, payload: dict[str, Any], fields: list[str]) -> dict[str, Any]:
        """Return a copy of payload with sensitive fields removed or masked."""

    @abstractmethod
    def write_readonly_cache(
        self, artifacts: list[SnapshotArtifact], destination: Path
    ) -> Path:
        """Write artifacts to a host cache intended to be mounted read-only."""
