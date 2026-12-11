"""Dual-layer agent orchestration contracts."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from cleanroom.manifest import CleanRoomManifest

AgentOperation = Literal["retrieve", "read", "write", "verify"]
DelegationStatus = Literal["completed", "blocked", "failed", "pass", "fail", "inconclusive"]


@dataclass(frozen=True)
class DelegationRequest:
    """Narrow worker assignment issued by the Director."""

    worker: str
    objective: str
    operation_scope: AgentOperation
    owned_paths: list[str] = field(default_factory=list)
    inputs: dict[str, Any] = field(default_factory=dict)
    acceptance_criteria: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DelegationResult:
    """Structured worker handback consumed by the Director."""

    worker: str
    status: DelegationStatus
    summary: str = ""
    output: Any = None
    files_changed: list[str] = field(default_factory=list)
    verification: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class RolePromptResolver(Protocol):
    """Resolve the effective system prompt for a director or named worker."""

    def resolve(
        self,
        manifest: CleanRoomManifest,
        role: str,
        *,
        manifest_dir: Path | None = None,
        profile_name: str | None = None,
        extra_vars: dict[str, str] | None = None,
    ) -> str:
        """Return the rendered role prompt."""


class AgentOrchestrator(ABC):
    """Host-side contract for dual-layer agent delegation."""

    prompt_resolver: RolePromptResolver

    @abstractmethod
    def resolve_prompt(
        self,
        manifest: CleanRoomManifest,
        role: str,
        *,
        manifest_dir: Path | None = None,
        profile_name: str | None = None,
    ) -> str:
        """Resolve the effective prompt for a role before launching it."""

    @abstractmethod
    def delegate(self, request: DelegationRequest) -> DelegationResult:
        """Dispatch a narrow worker request and return its structured handback."""
