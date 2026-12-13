from pathlib import Path

import pytest

from glovebox.audit_chain import verify_audit_chain
from glovebox.manifest import ToolPolicy
from glovebox.protocols.tooling import (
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


def test_registry_frames_string_output_and_spills_large_payload(tmp_path: Path) -> None:
    policy = ToolPolicy.model_validate(
        {
            "mode": "governed-tools-only",
            "allowedAgentTools": ["preview_sample"],
            "spillMaxBytes": 1024,
            "spillDir": str(tmp_path / "spill"),
        }
    )

    class TextTool(GovernedTool):
        name = "preview_sample"

        def invoke(self, invocation):
            return ToolResult(self.name, True, "GLOVEBOX_DATA" + "x" * 1100)

    registry = ToolRegistry(policy, audit_log_path=tmp_path / "audit.jsonl")
    registry.register(TextTool())
    result = registry.invoke(ToolInvocation("preview_sample"))
    assert result.metadata["spill"]["byte_count"] > 1024
    assert "framed_output" in result.metadata
    assert result.metadata["framed_output"].count("GLOVEBOX_DATA") == 2
    assert "glovebox-data-marker-removed" in result.metadata["framed_output"]


def test_registry_audit_log_is_hash_chained_and_tracks_head(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    tool_registry.register(EchoTool())

    tool_registry.invoke(ToolInvocation("preview_sample", {"table": "events"}))
    tool_registry.invoke(ToolInvocation("preview_sample", {"table": "users"}))

    audit_path = tmp_path / "audit.jsonl"
    verdict = verify_audit_chain(audit_path)
    assert verdict.passed is True
    assert verdict.entry_count == 2
    assert tool_registry.audit_entry_count == 2
    assert tool_registry.last_audit_hash == verdict.chain_root

    verdict_with_expectations = verify_audit_chain(
        audit_path,
        expected_root=tool_registry.last_audit_hash,
        expected_count=tool_registry.audit_entry_count,
    )
    assert verdict_with_expectations.passed is True
