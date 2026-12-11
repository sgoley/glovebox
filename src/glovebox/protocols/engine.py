"""State virtualization engine contract."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class CheckpointRef:
    name: str
    path: Path
    created_at: datetime


@dataclass(frozen=True)
class EngineState:
    engine: str
    mode: str
    ready: bool
    location: str
    metadata: dict[str, Any] = field(default_factory=dict)


class EngineAdapter(ABC):
    """Common provision/checkpoint/reset lifecycle for local and cloud engines."""

    @abstractmethod
    def provision(self) -> EngineState:
        """Create or refresh an isolated execution environment."""

    @abstractmethod
    def checkpoint(self, name: str) -> CheckpointRef:
        """Persist a named restorable state snapshot."""

    @abstractmethod
    def restore(self, name: str) -> EngineState:
        """Restore a named checkpoint into the active environment."""

    @abstractmethod
    def reset(self) -> EngineState:
        """Restore the immutable seeded baseline."""

    @abstractmethod
    def teardown(self) -> None:
        """Destroy all state owned by the adapter."""

    @abstractmethod
    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        """Reclaim stale namespaces older than max_age_minutes and return their identifiers."""

    @abstractmethod
    def execute_readonly(self, sql: str) -> list[dict[str, Any]]:
        """Execute a read-only SQL statement and return rows as dictionaries."""

    @abstractmethod
    def status(self) -> EngineState:
        """Return current adapter state."""
