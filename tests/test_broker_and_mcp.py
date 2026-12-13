from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from glovebox.audit_chain import verify_audit_chain
from glovebox.breakers import FailLoopError
from glovebox.broker import BrokerBudgetError, HostBroker
from glovebox.manifest import GloveboxManifest
from glovebox.mcp_server import GloveboxMcpServer
from glovebox.protocols.tooling import ToolPolicyViolationError
from glovebox.tripwires import TripwireTriggeredError


def manifest_data(*, limits: dict | None = None, fail_threshold: int = 3) -> dict:
    return {
        "specVersion": "v1alpha1",
        "name": "broker-test",
        "defaultProfile": "local",
        "toolPolicy": {
            "mode": "bounded-sql",
            "allowRawSql": False,
            "allowedAgentTools": [
                "inspect_upstream_snapshot",
                "preview_sample",
                "bounded_readonly_query",
                "run_tests",
                "run_transform",
                "checkpoint_save",
            ],
            "failLoopThreshold": fail_threshold,
            "antiPollThreshold": 4,
        },
        "upstreamSnapshots": [
            {
                "id": "ops",
                "source": "custom",
                "mountPath": "/fixtures/snapshots/ops",
                "artifacts": ["status.json"],
            }
        ],
        "agents": {
            "director": {
                "model": "host-test",
                "allowedTools": ["bounded_readonly_query", "run_tests"],
            },
            "workers": {
                "retriever": {
                    "model": "host-test",
                    "operations": ["read", "retrieve"],
                    "allowedTools": ["inspect_upstream_snapshot", "preview_sample"],
                },
                "writer": {
                    "model": "host-test",
                    "operations": ["read", "write"],
                    "allowedTools": ["run_transform", "run_tests", "checkpoint_save"],
                },
            },
        },
        "profiles": {
            "local": {
                "engine": "duckdb",
                "mode": "hermetic",
                "auth": "none",
                "limits": limits or {},
                "namespacePolicies": {
                    "external": {
                        "externalTable": True,
                        "requiredPredicates": ["event_date"],
                    }
                },
            }
        },
    }


class FakeAdapter:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def execute_readonly(self, sql: str) -> list[dict[str, object]]:
        self.queries.append(sql)
        return [{"event_date": "2026-01-01", "value": 7}]


def make_broker(
    tmp_path: Path,
    *,
    limits: dict | None = None,
    handlers=None,
    fail_threshold: int = 3,
):
    adapter = FakeAdapter()
    broker = HostBroker(
        GloveboxManifest.model_validate(
            manifest_data(limits=limits, fail_threshold=fail_threshold)
        ),
        workspace_dir=tmp_path / "workspace",
        fixtures_dir=tmp_path / "fixtures",
        artifacts_dir=tmp_path / "artifacts",
        engine_adapter=adapter,
        signing_key="test-secret",
        handlers=handlers,
    )
    return broker, adapter


def request(method: str, request_id: int, params: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


def test_stdio_initialize_tools_list_and_framed_query(tmp_path: Path) -> None:
    broker, _adapter = make_broker(tmp_path)
    server = GloveboxMcpServer(broker)
    incoming = io.StringIO(
        "\n".join(
            [
                json.dumps(request("initialize", 1)),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps(request("tools/list", 2)),
                json.dumps(
                    request(
                        "tools/call",
                        3,
                        {
                            "name": "bounded_readonly_query",
                            "arguments": {
                                "sql": (
                                    "SELECT event_date FROM external.events "
                                    "WHERE event_date = '2026-01-01'"
                                )
                            },
                        },
                    )
                ),
            ]
        )
        + "\n"
    )
    outgoing = io.StringIO()
    server.serve_stdio(incoming, outgoing)
    responses = [json.loads(line) for line in outgoing.getvalue().splitlines()]

    assert responses[0]["result"]["protocolVersion"] == "2024-11-05"
    assert responses[0]["result"]["serverInfo"]["name"] == "glovebox-mcp"
    listed = {tool["name"] for tool in responses[1]["result"]["tools"]}
    assert "provision_carve_out" not in listed
    assert "bounded_readonly_query" in listed
    text = responses[2]["result"]["content"][0]["text"]
    assert "[[GLOVEBOX_DATA nonce=" in text
    assert "[[END_GLOVEBOX_DATA nonce=" in text


def test_role_surface_is_intersected_with_manifest_policy(tmp_path: Path) -> None:
    broker, _adapter = make_broker(tmp_path)
    names = {tool["name"] for tool in broker.list_tools(role="worker:retriever")}
    assert names == {"inspect_upstream_snapshot", "preview_sample"}
    assert "run_transform" not in names
    assert "provision_carve_out" not in names
    with pytest.raises(ToolPolicyViolationError):
        broker.call_tool("run_transform", {}, role="worker:retriever")


def test_unpredicated_external_table_query_is_blocked_before_adapter(tmp_path: Path) -> None:
    broker, adapter = make_broker(tmp_path)
    response = GloveboxMcpServer(broker).handle_request(
        request(
            "tools/call",
            1,
            {
                "name": "bounded_readonly_query",
                "arguments": {"sql": "SELECT * FROM external.events"},
            },
        )
    )
    assert response is not None
    assert response["result"]["isError"] is True
    assert "requires predicates" in response["result"]["content"][0]["text"]
    assert adapter.queries == []


def test_cumulative_query_and_byte_limits_are_checked_before_dispatch(tmp_path: Path) -> None:
    broker, adapter = make_broker(
        tmp_path,
        limits={"maxTotalBytesBilled": 100, "maxQueries": 2, "maxBytesBilled": 80},
    )
    sql = "SELECT event_date FROM external.events WHERE event_date >= '2026-01-01'"
    broker.call_tool("bounded_readonly_query", {"sql": sql}, bytes_estimate=60)
    with pytest.raises(BrokerBudgetError, match="maxTotalBytesBilled"):
        broker.call_tool("bounded_readonly_query", {"sql": sql}, bytes_estimate=60)
    assert len(adapter.queries) == 1
    assert broker.total_bytes_billed == 60
    broker.call_tool("bounded_readonly_query", {"sql": sql}, bytes_estimate=40)
    with pytest.raises(BrokerBudgetError, match="maxQueries"):
        broker.call_tool("bounded_readonly_query", {"sql": sql})
    assert len(adapter.queries) == 2
    assert broker.query_count == 2


def test_query_metadata_updates_actual_cost_budget(tmp_path: Path) -> None:
    class CostAdapter(FakeAdapter):
        def execute_readonly(self, sql: str):
            self.queries.append(sql)
            return {
                "rows": [{"value": 1}],
                "job_id": "job-1",
                "total_bytes_billed": 42,
                "total_bytes_processed": 64,
            }

    adapter = CostAdapter()
    manifest = GloveboxManifest.model_validate(manifest_data(limits={"maxTotalBytesBilled": 100}))
    broker = HostBroker(
        manifest,
        workspace_dir=tmp_path / "workspace",
        fixtures_dir=tmp_path / "fixtures",
        artifacts_dir=tmp_path / "artifacts",
        engine_adapter=adapter,
    )
    sql = "SELECT event_date FROM external.events WHERE event_date = '2026-01-01'"
    result = broker.call_tool("bounded_readonly_query", {"sql": sql}, bytes_estimate=0)
    assert result["metadata"] == {
        "job_id": "job-1",
        "total_bytes_billed": 42,
        "total_bytes_processed": 64,
    }
    assert broker.total_bytes_billed == 42

    limited_manifest = GloveboxManifest.model_validate(
        manifest_data(limits={"maxTotalBytesBilled": 20})
    )
    limited = HostBroker(
        limited_manifest,
        workspace_dir=tmp_path / "limited-workspace",
        fixtures_dir=tmp_path / "fixtures",
        artifacts_dir=tmp_path / "limited-artifacts",
        engine_adapter=CostAdapter(),
    )
    with pytest.raises(BrokerBudgetError, match="actual bytes billed"):
        limited.call_tool("bounded_readonly_query", {"sql": sql}, bytes_estimate=0)
    assert limited.total_bytes_billed == 42


def test_fail_loop_error_is_returned_as_mcp_tool_error(tmp_path: Path) -> None:
    def fail(_arguments):
        raise ValueError("repeated fixture failure")

    broker, _adapter = make_broker(tmp_path, handlers={"run_tests": fail}, fail_threshold=3)
    server = GloveboxMcpServer(broker, role="director")
    server.handle_request(request("tools/call", 8, {"name": "run_tests", "arguments": {}}))
    server.handle_request(request("tools/call", 9, {"name": "run_tests", "arguments": {}}))
    response = server.handle_request(
        request("tools/call", 10, {"name": "run_tests", "arguments": {}})
    )
    assert response is not None
    assert response["result"]["isError"] is True
    assert "Repeated identical failure" in response["result"]["content"][0]["text"]
    assert broker.fail_loop_guard.threshold == 3


def test_verification_tool_writes_signed_receipt(tmp_path: Path) -> None:
    broker, _adapter = make_broker(
        tmp_path,
        handlers={"run_tests": lambda _arguments: {"success": True, "output": "passed"}},
    )
    result = broker.call_tool("run_tests", {}, role="director")
    assert result["success"] is True
    assert len(broker.receipt_paths) == 1
    receipt_payload = json.loads(broker.receipt_paths[0].read_text(encoding="utf-8"))
    assert receipt_payload["gate_type"] == "run_tests"
    assert receipt_payload["signature_alg"] == "hmac-sha256"


def test_broker_with_bound_bigquery_adapter_enforces_cumulative_billed_bytes(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from glovebox.adapters import BigQueryEngineAdapter, BigQueryExecutor

    class FakeBQClient:
        project = "example-dev"

        def __init__(self) -> None:
            self.configs: list[object] = []

        def query(self, _sql: str, job_config=None):
            self.configs.append(job_config)
            return SimpleNamespace(
                job_id=f"bq-job-{len(self.configs)}",
                total_bytes_billed=60,
                total_bytes_processed=90,
                result=lambda timeout=None: [{"value": len(self.configs)}],
            )

    data = manifest_data()
    data["defaultProfile"] = "bq"
    data["profiles"]["bq"] = {
        "engine": "bigquery",
        "mode": "hybrid",
        "targetNamespace": "_sandbox_${RUN_ID}",
        "ttlMinutes": 60,
        "auth": "host-broker",
        "limits": {
            "maxBytesBilled": 100,
            "maxTotalBytesBilled": 100,
            "timeoutSeconds": 30,
        },
        "engineOptions": {"project": "example-dev", "location": "US"},
    }
    manifest = GloveboxManifest.model_validate(data)
    fake_client = FakeBQClient()
    executor = BigQueryExecutor(fake_client, project="example-dev", location="US")
    adapter = BigQueryEngineAdapter(
        manifest.profiles["bq"], run_id="PR-42_Check", executor=executor
    )
    broker = HostBroker(
        manifest,
        profile_name="bq",
        workspace_dir=tmp_path / "workspace",
        fixtures_dir=tmp_path / "fixtures",
        artifacts_dir=tmp_path / "artifacts",
        run_id="PR-42_Check",
        engine_adapter=adapter,
    )

    first = broker.call_tool("bounded_readonly_query", {"sql": "SELECT 1"})
    assert first["success"] is True
    assert first["output"] == {"rows": [{"value": 1}], "row_count": 1}
    assert first["metadata"]["job_id"] == "bq-job-1"
    assert first["metadata"]["total_bytes_billed"] == 60
    assert first["metadata"]["total_bytes_processed"] == 90
    assert fake_client.configs[0].maximum_bytes_billed == 100
    assert fake_client.configs[0].labels == {"glovebox_run_id": "pr-42_check"}
    assert broker.total_bytes_billed == 60

    with pytest.raises(BrokerBudgetError, match="actual bytes billed"):
        broker.call_tool("bounded_readonly_query", {"sql": "SELECT 2"})
    assert broker.total_bytes_billed == 120


def test_mcp_tripwire_error_blocks_dispatch_without_echoing_honeytoken(tmp_path: Path) -> None:
    canary = "CANARY_TOKEN_123"
    data = manifest_data()
    data["toolPolicy"]["tripwires"] = {"honeytokens": [canary]}
    adapter = FakeAdapter()
    broker = HostBroker(
        GloveboxManifest.model_validate(data),
        workspace_dir=tmp_path / "workspace",
        fixtures_dir=tmp_path / "fixtures",
        artifacts_dir=tmp_path / "artifacts",
        engine_adapter=adapter,
        signing_key="test-secret",
    )

    response = GloveboxMcpServer(broker).handle_request(
        request(
            "tools/call",
            1,
            {
                "name": "bounded_readonly_query",
                "arguments": {"sql": f"SELECT '{canary}'"},
            },
        )
    )

    assert response is not None
    assert response["result"]["isError"] is True
    text = response["result"]["content"][0]["text"]
    assert "Runtime tripwire triggered" in text
    assert canary not in text
    assert adapter.queries == []
    assert broker.receipts[-1].gate_type == "security-tripwire"


def test_broker_keeps_success_failure_and_tripwire_audits_in_one_chain(
    tmp_path: Path,
) -> None:
    canary = "TEST_TRIPWIRE_VALUE"
    data = manifest_data(fail_threshold=3)
    data["toolPolicy"]["tripwires"] = {"honeytokens": [canary]}
    calls = 0

    def test_handler(_arguments):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"success": True, "output": "passed"}
        return {"success": False, "error": "example test failure"}

    broker = HostBroker(
        GloveboxManifest.model_validate(data),
        workspace_dir=tmp_path / "workspace",
        fixtures_dir=tmp_path / "fixtures",
        artifacts_dir=tmp_path / "artifacts",
        handlers={"run_tests": test_handler},
    )

    assert broker.call_tool("run_tests", {}, role="director")["success"]
    assert not broker.call_tool("run_tests", {}, role="director")["success"]
    assert not broker.call_tool("run_tests", {}, role="director")["success"]
    with pytest.raises(FailLoopError):
        broker.call_tool("run_tests", {}, role="director")
    with pytest.raises(TripwireTriggeredError):
        broker.call_tool("run_tests", {"value": canary}, role="director")

    root, count = broker.audit_chain_state()
    assert root is not None
    assert count == broker.registry.audit_entry_count
    assert root == broker.registry.last_audit_hash
    verdict = verify_audit_chain(
        broker.registry.audit_log_path,
        expected_root=root,
        expected_count=count,
    )
    assert verdict.passed
    assert verdict.entry_count == count
