"""Governed tool contracts and policy-enforcing registry."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cleanroom.manifest import ToolPolicy


@dataclass(frozen=True)
class ToolInvocation:
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    sql: str | None = None


@dataclass(frozen=True)
class ToolResult:
    name: str
    success: bool
    output: Any = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class ToolPolicyViolationError(PermissionError):
    """Raised when an invocation crosses the configured governed tool boundary."""


class GovernedTool(ABC):
    """Typed, auditable operation that may be exposed inside the sandbox."""

    name: str

    @abstractmethod
    def invoke(self, invocation: ToolInvocation) -> ToolResult:
        """Execute the tool using structured arguments."""


class ToolRegistry:
    """Registry that enforces ToolPolicy before dispatching governed tools."""

    def __init__(self, policy: ToolPolicy | None = None, audit_log_path: str | Path | None = None):
        self.policy = policy or ToolPolicy()
        self._tools: dict[str, GovernedTool] = {}
        self.audit_log_path = Path(audit_log_path or self.policy.audit_log_path)

    def register(self, tool: GovernedTool) -> None:
        self._tools[tool.name] = tool

    def invoke(self, invocation: ToolInvocation) -> ToolResult:
        self._enforce(invocation)
        tool = self._tools.get(invocation.name)
        if tool is None:
            raise ToolPolicyViolationError(f"Tool is not registered: {invocation.name}")
        result = tool.invoke(invocation)
        self._audit(invocation, result)
        return result

    def _enforce(self, invocation: ToolInvocation) -> None:
        allowed = set(self.policy.allowed_agent_tools)
        if invocation.name not in allowed:
            raise ToolPolicyViolationError(f"Tool is not allowed by policy: {invocation.name}")
        if invocation.sql is not None and not self.policy.allow_raw_sql:
            raise ToolPolicyViolationError("Raw SQL execution is not allowed by policy")

    def _audit(self, invocation: ToolInvocation, result: ToolResult) -> None:
        try:
            self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_log_path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "at": datetime.now(UTC).isoformat(),
                            "tool": invocation.name,
                            "arguments": invocation.arguments,
                            "sql": invocation.sql,
                            "success": result.success,
                            "error": result.error,
                        },
                        sort_keys=True,
                    )
                    + "\n"
                )
        except OSError:
            pass
