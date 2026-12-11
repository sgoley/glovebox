"""Governed tool contracts and policy-enforcing registry."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cleanroom.breakers import FailLoopGuard
from cleanroom.envelope import DataEnvelope, OutputSpiller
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

    def __init__(
        self,
        policy: ToolPolicy | None = None,
        audit_log_path: str | Path | None = None,
        fail_loop_guard: FailLoopGuard | None = None,
        output_spiller: OutputSpiller | None = None,
        data_envelope: DataEnvelope | None = None,
    ):
        self.policy = policy or ToolPolicy()
        self._tools: dict[str, GovernedTool] = {}
        self.audit_log_path = Path(audit_log_path or self.policy.audit_log_path)
        self.fail_loop_guard = fail_loop_guard or FailLoopGuard(self.policy.fail_loop_threshold)
        self.output_spiller = output_spiller or OutputSpiller(
            Path(self.policy.spill_dir), self.policy.spill_max_bytes
        )
        self.data_envelope = data_envelope

    def frame_untrusted_output(self, payload: str) -> str:
        return (self.data_envelope or DataEnvelope()).wrap(payload)

    def register(self, tool: GovernedTool) -> None:
        self._tools[tool.name] = tool

    def invoke(self, invocation: ToolInvocation) -> ToolResult:
        self._enforce(invocation)
        tool = self._tools.get(invocation.name)
        if tool is None:
            raise ToolPolicyViolationError(f"Tool is not registered: {invocation.name}")
        try:
            result = tool.invoke(invocation)
        except Exception as exc:
            self.fail_loop_guard.failure(invocation.name, invocation.arguments, str(exc))
            result = ToolResult(invocation.name, False, error=str(exc))
        if result.success:
            self.fail_loop_guard.success()
        elif result.error:
            self.fail_loop_guard.failure(invocation.name, invocation.arguments, result.error)
        if isinstance(result.output, str):
            metadata = dict(result.metadata)
            spill = self.output_spiller.spill(result.output)
            payload = result.output
            if spill is not None:
                metadata["spill"] = {
                    "digest": spill.digest,
                    "head": spill.head,
                    "spill_path": spill.spill_path,
                    "byte_count": spill.byte_count,
                }
                payload = json.dumps(metadata["spill"], sort_keys=True)
            if self.policy.untrusted_boundary:
                metadata["framed_output"] = self.frame_untrusted_output(payload)
            result = ToolResult(result.name, result.success, payload, result.error, metadata)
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
