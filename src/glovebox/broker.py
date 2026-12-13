"""Trusted host-side broker for governed, credential-free agent tools."""

from __future__ import annotations

import inspect
import re
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from glovebox.adapters.base import check_namespace_policy
from glovebox.adapters.sql import validate_readonly_sql
from glovebox.audit_chain import append_chained_audit_entry, read_audit_chain_head
from glovebox.breakers import AntiPollGuard, FailLoopError, FailLoopGuard
from glovebox.envelope import DataEnvelope, OutputSpiller
from glovebox.manifest import GloveboxManifest, Profile, ToolPolicy
from glovebox.protocols.tooling import (
    GovernedTool,
    ToolInvocation,
    ToolPolicyViolationError,
    ToolRegistry,
    ToolResult,
)
from glovebox.receipts import ExecutionReceipt, sign_receipt
from glovebox.tripwires import TripwireEvent, TripwireGuard, TripwireTriggeredError

_QUERY_TOOLS = frozenset({"bounded_readonly_query", "preview_sample"})
_RECEIPT_TOOLS = frozenset({"run_transform", "run_tests", "diff_schema", "diff_data", "lint_sql"})
_STANDARD_TOOLS = (
    "inspect_upstream_snapshot",
    "preview_sample",
    "bounded_readonly_query",
    "lint_sql",
    "run_transform",
    "run_tests",
    "diff_schema",
    "diff_data",
    "checkpoint_save",
    "checkpoint_restore",
)


class BrokerBudgetError(RuntimeError):
    """A query would exceed a profile's per-run query or byte budget."""


class _HandlerTool(GovernedTool):
    def __init__(self, name: str, handler: Callable[[ToolInvocation], Any]):
        self.name = name
        self.handler = handler

    def invoke(self, invocation: ToolInvocation) -> ToolResult:
        try:
            try:
                signature = inspect.signature(self.handler)
                parameters = list(signature.parameters.values())
            except (TypeError, ValueError):
                parameters = []
            if len(parameters) == 1 and parameters[0].name in {
                "invocation",
                "tool_invocation",
            }:
                value = self.handler(invocation)
            elif any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
                value = self.handler(**invocation.arguments)
            else:
                value = self.handler(invocation.arguments)
        except FailLoopError:
            raise
        except Exception as exc:
            return ToolResult(self.name, False, error=str(exc))
        if isinstance(value, ToolResult):
            return value
        if isinstance(value, Mapping) and "success" in value:
            return ToolResult(
                self.name,
                bool(value.get("success")),
                value.get("output", value),
                value.get("error"),
                dict(value.get("metadata") or {}),
            )
        return ToolResult(self.name, True, output=value)


class HostBroker:
    """Execute manifest-approved tools on a trusted host with credentials kept local."""

    def __init__(
        self,
        manifest: GloveboxManifest,
        profile_name: str | None = None,
        workspace_dir: str | Path = ".",
        fixtures_dir: str | Path = ".glovebox/fixtures",
        artifacts_dir: str | Path = ".glovebox/artifacts",
        run_id: str = "run",
        signing_key: str | bytes | None = None,
        engine_adapter: Any | None = None,
        handlers: Mapping[str, Callable[..., Any]] | None = None,
        on_tripwire: Callable[[TripwireEvent], None] | None = None,
    ) -> None:
        self.manifest = manifest
        self.profile_name = (
            profile_name or manifest.default_profile or next(iter(manifest.profiles))
        )
        try:
            self.profile: Profile = manifest.profiles[self.profile_name]
        except KeyError as exc:
            raise ValueError(f"Profile not found: {self.profile_name}") from exc
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()
        self.fixtures_dir = Path(fixtures_dir).expanduser().resolve()
        self.artifacts_dir = Path(artifacts_dir).expanduser().resolve()
        self.run_id = run_id
        self.signing_key = signing_key
        self.engine_adapter = engine_adapter
        self.total_bytes_billed = 0
        self.query_count = 0
        self.receipts: list[ExecutionReceipt] = []
        self.receipt_paths: list[Path] = []
        self.envelope = DataEnvelope()
        self._on_tripwire = on_tripwire

        policy = manifest.effective_tool_policy.model_copy(
            update={
                "audit_log_path": str(self.artifacts_dir / "tool-audit.jsonl"),
                "spill_dir": str(self.artifacts_dir / "spill"),
                "receipts_dir": str(self.artifacts_dir / "receipts"),
            }
        )
        self.tripwire_guard = TripwireGuard(policy.tripwires)
        self.fail_loop_guard = FailLoopGuard(policy.fail_loop_threshold)
        self.anti_poll_guard = AntiPollGuard(policy.anti_poll_threshold)
        self.registry = ToolRegistry(
            policy=policy,
            audit_log_path=self.artifacts_dir / "tool-audit.jsonl",
            fail_loop_guard=self.fail_loop_guard,
            output_spiller=OutputSpiller(self.artifacts_dir / "spill", policy.spill_max_bytes),
            data_envelope=self.envelope,
        )
        self._handlers = dict(handlers or {})
        self._register_tools()

    @property
    def policy(self) -> ToolPolicy:
        return self.registry.policy

    def _register_tools(self) -> None:
        builtins: dict[str, Callable[[ToolInvocation], Any]] = {
            "inspect_upstream_snapshot": self._inspect_upstream_snapshot,
            "preview_sample": self._preview_sample,
            "bounded_readonly_query": self._bounded_readonly_query,
            "lint_sql": self._lint_sql,
            "run_transform": self._adapter_operation("run_transform"),
            "run_tests": self._adapter_operation("run_tests"),
            "diff_schema": self._adapter_operation("diff_schema"),
            "diff_data": self._adapter_operation("diff_data"),
            "checkpoint_save": self._checkpoint_save,
            "checkpoint_restore": self._checkpoint_restore,
        }
        runtime_features = self.manifest.runtime.features if self.manifest.runtime else []
        if self.manifest.transform is not None:
            transform_engine = self.manifest.transform.engine
        else:
            features = set(runtime_features)
            transform_engine = (
                "sqlmesh"
                if "sqlmesh" in features
                else "dbt-fusion"
                if "dbt-fusion" in features
                else "dbt"
                if "dbt-core" in features
                else None
            )
        if transform_engine == "sqlmesh":
            from glovebox.sqlmesh_handler import SqlmeshHostHandler

            sqlmesh_handler = SqlmeshHostHandler(
                self.manifest,
                self.profile,
                workspace_dir=self.workspace_dir,
                fixtures_dir=self.fixtures_dir,
                artifacts_dir=self.artifacts_dir,
                run_id=self.run_id,
                engine_adapter=self.engine_adapter,
            )
            for name in ("run_transform", "run_tests", "diff_schema", "diff_data"):
                if name not in self._handlers:
                    builtins[name] = getattr(sqlmesh_handler, name)
        elif transform_engine in {"dbt", "dbt-fusion"}:
            from glovebox.dbt_handler import DbtHostHandler

            dbt_handler = DbtHostHandler(
                self.manifest,
                self.profile,
                workspace_dir=self.workspace_dir,
                fixtures_dir=self.fixtures_dir,
                artifacts_dir=self.artifacts_dir,
                run_id=self.run_id,
                engine_adapter=self.engine_adapter,
            )
            for name in ("run_transform", "run_tests", "diff_schema"):
                if name not in self._handlers:
                    builtins[name] = getattr(dbt_handler, name)
        for name in _STANDARD_TOOLS:
            handler = self._handlers.get(name, builtins[name])
            self.registry.register(_HandlerTool(name, handler))

    def _role_tools(self, role: str | None) -> set[str]:
        policy_tools = set(self.policy.allowed_agent_tools)
        if role is None:
            return policy_tools
        if role == "director":
            agent = self.manifest.agents.director if self.manifest.agents else None
            role_tools = set(agent.allowed_tools) if agent else set()
        elif role.startswith("worker:") and role.removeprefix("worker:"):
            worker_name = role.removeprefix("worker:")
            worker = self.manifest.agents.workers.get(worker_name) if self.manifest.agents else None
            if worker is None:
                raise ToolPolicyViolationError(f"Unknown agent role: {role}")
            role_tools = set(worker.allowed_tools)
        else:
            raise ToolPolicyViolationError(f"Unknown agent role: {role}")
        return policy_tools & role_tools

    def list_tools(self, role: str | None = None) -> list[dict[str, Any]]:
        """Return MCP tool definitions within both policy and role allowlists."""
        allowed = self._role_tools(role)
        return [self._tool_definition(name) for name in _STANDARD_TOOLS if name in allowed]

    @staticmethod
    def _tool_definition(name: str) -> dict[str, Any]:
        descriptions = {
            "inspect_upstream_snapshot": "Read a cached, sanitized upstream snapshot artifact.",
            "preview_sample": "Read a bounded sample from the active sandbox.",
            "bounded_readonly_query": "Run a read-only query through the host broker.",
            "lint_sql": "Lint or validate SQL using the configured host adapter.",
            "run_transform": "Run the configured transformation operation.",
            "run_tests": "Run the configured verification tests.",
            "diff_schema": "Compare sandbox schema with its baseline.",
            "diff_data": "Compare sandbox data with its baseline.",
            "checkpoint_save": "Save a named sandbox checkpoint.",
            "checkpoint_restore": "Restore a named sandbox checkpoint.",
        }
        string = {"type": "string"}
        integer = {"type": "integer", "minimum": 1}
        schemas = {
            "inspect_upstream_snapshot": {
                "properties": {"snapshot_id": string, "artifact": string},
                "required": ["snapshot_id"],
            },
            "preview_sample": {
                "properties": {"sql": string, "table": string, "limit": integer},
            },
            "bounded_readonly_query": {
                "properties": {"sql": string, "bytes_estimate": {"type": "integer", "minimum": 0}},
                "required": ["sql"],
            },
            "lint_sql": {"properties": {"sql": string}, "required": ["sql"]},
            "run_transform": {"properties": {}, "additionalProperties": True},
            "run_tests": {"properties": {}, "additionalProperties": True},
            "diff_schema": {"properties": {}, "additionalProperties": True},
            "diff_data": {"properties": {}, "additionalProperties": True},
            "checkpoint_save": {
                "properties": {"name": string},
                "required": ["name"],
            },
            "checkpoint_restore": {
                "properties": {"name": string},
                "required": ["name"],
            },
        }
        schema = schemas[name]
        return {
            "name": name,
            "description": descriptions[name],
            "inputSchema": {
                "type": "object",
                "properties": schema.get("properties", {}),
                "required": schema.get("required", []),
                "additionalProperties": schema.get("additionalProperties", False),
            },
        }

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        role: str | None = None,
        bytes_estimate: int = 0,
    ) -> dict[str, Any]:
        """Call one governed tool after role and budget preflight checks."""
        try:
            self.tripwire_guard.assert_unlocked()
        except TripwireTriggeredError as exc:
            self._handle_tripwire(exc, tool_name, arguments)
            raise
        if not isinstance(arguments, dict):
            raise TypeError("tool arguments must be an object")
        try:
            self.tripwire_guard.inspect(arguments, surface="tool_arguments", tool_name=tool_name)
        except TripwireTriggeredError as exc:
            self._handle_tripwire(exc, tool_name, arguments)
            raise
        if tool_name not in self._role_tools(role):
            raise ToolPolicyViolationError(
                f"Tool {tool_name!r} is not allowed for role {role or 'unspecified'}"
            )
        if tool_name not in _STANDARD_TOOLS:
            raise ToolPolicyViolationError(f"Tool is not registered: {tool_name}")
        estimate = max(0, int(bytes_estimate or arguments.get("bytes_estimate", 0) or 0))
        is_query = tool_name in _QUERY_TOOLS
        if is_query:
            limits = self.profile.limits
            if (
                limits
                and limits.max_bytes_billed is not None
                and estimate > limits.max_bytes_billed
            ):
                raise BrokerBudgetError(
                    f"Query estimate {estimate} exceeds maxBytesBilled {limits.max_bytes_billed}"
                )
            if limits and limits.max_queries is not None and self.query_count >= limits.max_queries:
                raise BrokerBudgetError(f"maxQueries limit exceeded ({limits.max_queries})")
            if (
                limits
                and limits.max_total_bytes_billed is not None
                and self.total_bytes_billed + estimate > limits.max_total_bytes_billed
            ):
                raise BrokerBudgetError(
                    "maxTotalBytesBilled limit exceeded: "
                    f"{self.total_bytes_billed + estimate} > {limits.max_total_bytes_billed}"
                )
            # Reserve before dispatch so concurrent broker requests cannot both spend it.
            self.query_count += 1
            self.total_bytes_billed += estimate

        invocation = ToolInvocation(name=tool_name, arguments=dict(arguments))
        try:
            result = self.registry.invoke(invocation)
        except FailLoopError as exc:
            self._audit_failure(invocation, str(exc))
            raise
        try:
            self.tripwire_guard.inspect(
                {"output": result.output, "error": result.error},
                surface="tool_output",
                tool_name=tool_name,
            )
        except TripwireTriggeredError as exc:
            self._handle_tripwire(exc, tool_name, arguments)
            raise
        actual = self._billed_bytes(result.metadata)
        if is_query and actual > estimate:
            delta = actual - estimate
            self.total_bytes_billed += delta
            max_total = self.profile.limits.max_total_bytes_billed if self.profile.limits else None
            if max_total is not None and self.total_bytes_billed > max_total:
                raise BrokerBudgetError(
                    "actual bytes billed exceeded maxTotalBytesBilled "
                    f"({self.total_bytes_billed} > {max_total})"
                )
        if tool_name == "inspect_upstream_snapshot" and result.success:
            self.anti_poll_guard.record(result.output)
        if tool_name in _RECEIPT_TOOLS and self.signing_key is not None:
            self._write_receipt(tool_name, arguments, result)
        return {
            "tool": tool_name,
            "success": result.success,
            "output": result.output,
            "error": result.error,
            "metadata": result.metadata,
        }

    def _handle_tripwire(
        self,
        exc: TripwireTriggeredError,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> None:
        invocation = ToolInvocation(tool_name, dict(arguments))
        self._audit_failure(invocation, str(exc))
        self._write_tripwire_receipt(tool_name, arguments, exc)
        if self._on_tripwire is not None:
            with suppress(Exception):
                self._on_tripwire(exc.event)
        policy = self.policy
        if (
            policy.tripwires
            and policy.tripwires.teardown_on_trigger
            and self.engine_adapter is not None
        ):
            with suppress(Exception):
                teardown = getattr(self.engine_adapter, "teardown", None)
                if callable(teardown):
                    teardown()

    def _write_tripwire_receipt(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        exc: TripwireTriggeredError,
    ) -> ExecutionReceipt:
        receipt_run_id = re.sub(r"[^A-Za-z0-9_-]+", "-", self.run_id).strip("-_")[:64]
        receipt_run_id = receipt_run_id or "run"
        target_assets = arguments.get("target_assets", [])
        receipt = ExecutionReceipt(
            receipt_id=f"{receipt_run_id}-tripwire-{uuid.uuid4().hex[:12]}",
            invocation_id=uuid.uuid4().hex,
            tool_name=tool_name,
            gate_type="security-tripwire",
            status="failed",
            target_assets=[str(item) for item in target_assets]
            if isinstance(target_assets, list)
            else [],
            summary=str(exc)[:1000],
            metrics={
                "surface": exc.event.surface,
                "trigger_kind": exc.event.trigger_kind,
                "fingerprint": exc.event.fingerprint,
                "query_count": self.query_count,
                "total_bytes_billed": self.total_bytes_billed,
            },
            timestamp_utc=datetime.now(UTC).isoformat(),
        )
        if self.signing_key is not None:
            sign_receipt(receipt, self.signing_key)
        path = receipt.write(self.artifacts_dir / "receipts")
        self.receipts.append(receipt)
        self.receipt_paths.append(path)
        return receipt

    def _redact_honeytokens(self, value: Any) -> Any:
        config = self.policy.tripwires
        tokens = [token for token in (config.honeytokens if config else []) if token]
        if not tokens:
            return value
        if isinstance(value, str):
            for token in tokens:
                value = value.replace(token, "[redacted-honeytoken]")
            return value
        if isinstance(value, bytes):
            return self._redact_honeytokens(value.decode("utf-8", errors="replace"))
        if isinstance(value, Mapping):
            return {
                self._redact_honeytokens(key): self._redact_honeytokens(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple, set)):
            return [self._redact_honeytokens(item) for item in value]
        return value

    def _audit_failure(self, invocation: ToolInvocation, error: str) -> None:
        path = self.registry.audit_log_path
        try:
            entry = append_chained_audit_entry(
                path,
                {
                    "at": datetime.now(UTC).isoformat(),
                    "tool": invocation.name,
                    "arguments": self._redact_honeytokens(invocation.arguments),
                    "sql": None,
                    "success": False,
                    "error": error,
                },
            )
            self.registry.last_audit_hash = entry["entry_hash"]
            self.registry.audit_entry_count = entry["seq"]
        except OSError:
            pass

    def audit_chain_state(self) -> tuple[str | None, int]:
        """Return the current audit chain root and number of entries."""
        try:
            return read_audit_chain_head(self.registry.audit_log_path)
        except OSError:
            return self.registry.last_audit_hash, self.registry.audit_entry_count

    @staticmethod
    def _billed_bytes(metadata: Mapping[str, Any]) -> int:
        billed_values = []
        for name in ("bytes_billed", "bytesBilled", "total_bytes_billed", "totalBytesBilled"):
            value = metadata.get(name)
            if value is not None:
                try:
                    billed_values.append(max(0, int(value)))
                except (TypeError, ValueError):
                    continue
        return max(billed_values, default=0)

    def _sql(self, arguments: Mapping[str, Any]) -> str:
        sql = arguments.get("sql")
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("A non-empty sql argument is required")
        validate_readonly_sql(sql)
        policies: dict[str, Any] = {}
        for namespace, configured in self.profile.namespace_policies.items():
            value = (
                configured.model_dump(by_alias=True)
                if hasattr(configured, "model_dump")
                else dict(configured)
            )
            if value.get("externalTable"):
                value["blockAdHocQueries"] = True
            policies[namespace] = value
        check_namespace_policy(sql, policies)
        return sql

    def _run_query(self, sql: str) -> tuple[Any, dict[str, Any]]:
        if self.engine_adapter is None:
            raise RuntimeError("No host-side engine adapter is configured")
        execute = getattr(self.engine_adapter, "execute_readonly", None)
        if not callable(execute):
            raise RuntimeError("The configured host adapter does not support read-only queries")
        last_metadata = getattr(self.engine_adapter, "last_query_metadata", None)
        if isinstance(last_metadata, dict):
            self.engine_adapter.last_query_metadata = {}
        raw = execute(sql)
        if isinstance(raw, Mapping) and "rows" in raw:
            rows = raw["rows"]
            nested = raw.get("metadata")
            metadata = dict(nested) if isinstance(nested, Mapping) else {}
            for name in (
                "job_id",
                "total_bytes_billed",
                "total_bytes_processed",
                "bytes_billed",
                "labels",
            ):
                if name in raw:
                    metadata[name] = raw[name]
        else:
            rows = raw
            last_metadata = getattr(self.engine_adapter, "last_query_metadata", None)
            metadata = dict(last_metadata) if isinstance(last_metadata, Mapping) else {}
        return rows, metadata

    def _bounded_readonly_query(self, invocation: ToolInvocation) -> Any:
        sql = self._sql(invocation.arguments)
        rows, metadata = self._run_query(sql)
        return ToolResult(
            "bounded_readonly_query",
            True,
            output={"rows": rows, "row_count": len(rows) if hasattr(rows, "__len__") else None},
            metadata=metadata,
        )

    def _preview_sample(self, invocation: ToolInvocation) -> Any:
        arguments = invocation.arguments
        sql = arguments.get("sql")
        if not sql:
            table = arguments.get("table")
            if not isinstance(table, str) or not re.fullmatch(r"[A-Za-z0-9_`.\"-]+", table):
                raise ValueError("preview_sample requires sql or a simple table name")
            sql = f"SELECT * FROM {table}"
        if not isinstance(sql, str):
            raise ValueError("sql must be a string")
        limit = self.policy.max_preview_rows
        requested = arguments.get("limit", limit)
        try:
            limit = max(1, min(limit, int(requested)))
        except (TypeError, ValueError):
            raise ValueError("limit must be a positive integer") from None
        bounded_sql = self._limit_sql(sql, limit)
        self._sql({"sql": bounded_sql})
        rows, metadata = self._run_query(bounded_sql)
        return ToolResult(
            "preview_sample",
            True,
            output={"rows": rows, "row_count": len(rows) if hasattr(rows, "__len__") else None},
            metadata=metadata,
        )

    @staticmethod
    def _limit_sql(sql: str, limit: int) -> str:
        # sqlglot validates syntax before adding a dialect-independent outer limit.
        import sqlglot

        statements = sqlglot.parse(sql)
        if len(statements) != 1 or statements[0] is None:
            raise ValueError("preview_sample accepts exactly one SQL statement")
        return statements[0].limit(limit, copy=True).sql(dialect=None, pretty=False)

    def _inspect_upstream_snapshot(self, invocation: ToolInvocation) -> Any:
        snapshot_id = str(
            invocation.arguments.get("snapshot_id", invocation.arguments.get("id", ""))
        )
        snapshot = next(
            (item for item in self.manifest.upstream_snapshots if item.id == snapshot_id), None
        )
        if snapshot is None:
            raise ValueError(f"Unknown upstream snapshot: {snapshot_id}")
        requested = invocation.arguments.get("artifact")
        candidates = [str(requested)] if requested else snapshot.artifacts
        if not candidates:
            raise ValueError("snapshot has no configured artifacts")
        root = self._fixture_mount(snapshot.mount_path).resolve()
        results = []
        for name in candidates:
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("snapshot artifact must be a relative path")
            path = (root / relative).resolve()
            if root not in path.parents and path != root:
                raise ValueError("snapshot artifact escapes its configured mount")
            if not path.is_file():
                raise FileNotFoundError(f"Snapshot artifact not found: {name}")
            content = path.read_text(encoding="utf-8", errors="replace")
            results.append({"artifact": str(relative), "content": content})
        return {"snapshot_id": snapshot_id, "artifacts": results}

    def _fixture_mount(self, mount_path: str) -> Path:
        mount = Path(mount_path)
        if mount.is_absolute():
            parts = mount.parts
            if "fixtures" in parts:
                return self.fixtures_dir.joinpath(*parts[parts.index("fixtures") + 1 :])
            return self.fixtures_dir / mount.name
        return self.fixtures_dir / mount

    def _lint_sql(self, invocation: ToolInvocation) -> Any:
        sql = invocation.arguments.get("sql")
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("A non-empty sql argument is required")
        try:
            import sqlglot

            parsed = sqlglot.parse(sql)
            if not parsed or any(statement is None for statement in parsed):
                raise ValueError("SQL contains no statements")
        except Exception as exc:
            return ToolResult("lint_sql", False, error=str(exc))
        return {"valid": True, "statement_count": len(parsed), "message": "SQL parsed successfully"}

    def _adapter_operation(self, name: str) -> Callable[[ToolInvocation], Any]:
        def execute(invocation: ToolInvocation) -> Any:
            method = getattr(self.engine_adapter, name, None) if self.engine_adapter else None
            if not callable(method):
                raise RuntimeError(f"No host handler is configured for {name}")
            return method(**invocation.arguments)

        return execute

    def _checkpoint_save(self, invocation: ToolInvocation) -> Any:
        if self.engine_adapter is None:
            raise RuntimeError("No host-side engine adapter is configured")
        name = str(invocation.arguments.get("name", ""))
        if not name:
            raise ValueError("checkpoint_save requires a name")
        checkpoint = self.engine_adapter.checkpoint(name)
        return asdict(checkpoint)

    def _checkpoint_restore(self, invocation: ToolInvocation) -> Any:
        if self.engine_adapter is None:
            raise RuntimeError("No host-side engine adapter is configured")
        name = str(invocation.arguments.get("name", ""))
        if not name:
            raise ValueError("checkpoint_restore requires a name")
        return self.engine_adapter.restore(name)

    def _write_receipt(
        self, tool_name: str, arguments: Mapping[str, Any], result: ToolResult
    ) -> ExecutionReceipt:
        gate_type = str(arguments.get("gate_type") or self._receipt_gate_type(tool_name))
        receipt_run_id = re.sub(r"[^A-Za-z0-9_-]+", "-", self.run_id).strip("-_")[:64]
        receipt_run_id = receipt_run_id or "run"
        receipt = ExecutionReceipt(
            receipt_id=f"{receipt_run_id}-{uuid.uuid4().hex[:12]}",
            invocation_id=uuid.uuid4().hex,
            tool_name=tool_name,
            gate_type=gate_type,
            status="passed" if result.success else "failed",
            target_assets=[str(item) for item in arguments.get("target_assets", [])],
            summary=str(result.error or result.output or tool_name)[:1000],
            artifact_paths=[str(item) for item in result.metadata.get("artifact_paths", [])],
            metrics={
                "query_count": self.query_count,
                "total_bytes_billed": max(
                    self.total_bytes_billed,
                    self._billed_bytes(result.metadata),
                    self._billed_bytes(result.metadata.get("cost_summary", {}))
                    if isinstance(result.metadata.get("cost_summary"), Mapping)
                    else 0,
                ),
            },
            node_results=dict(result.metadata.get("node_results") or {}),
            cost_summary=dict(result.metadata.get("cost_summary") or {}),
            timestamp_utc=datetime.now(UTC).isoformat(),
        )
        sign_receipt(receipt, self.signing_key or b"")
        path = receipt.write(self.artifacts_dir / "receipts")
        self.receipts.append(receipt)
        self.receipt_paths.append(path)
        return receipt

    def _receipt_gate_type(self, tool_name: str) -> str:
        candidates = {
            "lint_sql": {"sqlfluff", "lint_sql"},
            "run_transform": {"dbt-dry-run", "sqlmesh-plan", "run_transform"},
            "run_tests": {"pytest", "dbt-test", "sqlmesh-test", "sqlmesh-audit", "run_tests"},
            "diff_schema": {"schema-contract", "diff_schema"},
            "diff_data": {"data-diff", "prod-diff", "diff_data"},
        }[tool_name]
        for gate in self.manifest.verify:
            if gate.type in candidates:
                return gate.type
        return tool_name


__all__ = ["BrokerBudgetError", "HostBroker"]
