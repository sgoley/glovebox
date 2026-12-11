from pathlib import Path

import pytest

from cleanroom.manifest import ToolPolicy
from cleanroom.protocols.tooling import (
    GovernedTool,
    ToolInvocation,
    ToolPolicyViolationError,
    ToolRegistry,
    ToolResult,
)


class EchoTool(GovernedTool):
    name = "preview_sample"

    def invoke(self, invocation: ToolInvocation) -> ToolResult:
        return ToolResult(name=self.name, success=True, output=invocation.arguments)


def registry(tmp_path: Path, **overrides) -> ToolRegistry:
    values = {
        "mode": "governed-tools-only",
        "allowedAgentTools": ["preview_sample", "bounded_readonly_query"],
    }
    values.update(overrides)
    return ToolRegistry(ToolPolicy.model_validate(values), audit_log_path=tmp_path / "audit.jsonl")


def test_registry_invokes_allowed_tool_and_writes_audit(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    tool_registry.register(EchoTool())

    result = tool_registry.invoke(ToolInvocation("preview_sample", {"table": "events"}))

    assert result.success is True
    audit = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert '"tool": "preview_sample"' in audit


def test_registry_rejects_disallowed_tool(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    tool_registry.register(EchoTool())

    with pytest.raises(ToolPolicyViolationError, match="not allowed"):
        tool_registry.invoke(ToolInvocation("run_transform"))


def test_registry_rejects_raw_sql_when_disallowed(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)

    with pytest.raises(ToolPolicyViolationError, match="Raw SQL"):
        tool_registry.invoke(ToolInvocation("bounded_readonly_query", sql="SELECT 1"))


def test_registry_allows_raw_sql_in_bounded_mode(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path, mode="bounded-sql", allowRawSql=True)

    class SqlTool(GovernedTool):
        name = "bounded_readonly_query"

        def invoke(self, invocation: ToolInvocation) -> ToolResult:
            return ToolResult(name=self.name, success=True, output=[{"one": 1}])

    tool_registry.register(SqlTool())
    result = tool_registry.invoke(ToolInvocation("bounded_readonly_query", sql="SELECT 1"))
    assert result.success is True
