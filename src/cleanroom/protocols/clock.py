"""Deterministic logical clock contract."""

from abc import ABC, abstractmethod
from datetime import datetime


class ClockController(ABC):
    @abstractmethod
    def current_time(self) -> datetime:
        """Return the active logical timestamp."""

    @abstractmethod
    def freeze(self, at: datetime) -> None:
        """Pin logical time."""

    @abstractmethod
    def advance_to_tick(self, tick_id: str, at: datetime) -> None:
        """Advance to a named replay tick."""

    @abstractmethod
    def env_vars(self) -> dict[str, str]:
        """Environment variables propagated to workloads and shims."""

    @abstractmethod
    def sql_overrides(self) -> dict[str, str]:
        """Macro/function replacement values exposed to SQL tooling."""
