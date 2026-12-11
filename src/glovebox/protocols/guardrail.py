"""Security, credential, cost, and audit guardrail contracts."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol


@dataclass(frozen=True)
class QueryAuditEvent:
    sql: str
    at: datetime
    profile: str
    bytes_scanned: int | None = None
    outcome: str = "pending"
    details: dict[str, Any] = field(default_factory=dict)


class PolicyEnforcer(ABC):
    @abstractmethod
    def authorize_query(self, sql: str, context: dict[str, Any]) -> None:
        """Raise before a disallowed query is executed."""

    @abstractmethod
    def audit(self, event: QueryAuditEvent) -> None:
        """Record a structured query audit event."""


class CostGuard(Protocol):
    def check(self, sql: str, bytes_scanned: int | None = None) -> None:
        """Raise when a query exceeds configured byte or count budgets."""


class SecretBroker(Protocol):
    def resolve(self, reference: str) -> dict[str, str]:
        """Resolve credentials outside the sandbox boundary for brokered access."""
