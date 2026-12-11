from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from glovebox.broker import HostBroker
from glovebox.manifest import GloveboxManifest
from glovebox.receipts import ExecutionReceipt, verify_receipt_signature
from glovebox.sqlmesh_handler import SqlmeshHostHandler


def make_manifest(
    *,
    transform: dict[str, Any] | None = None,
    target_namespace: str = "sandbox_target",
    max_preview_rows: int = 7,
) -> GloveboxManifest:
    data: dict[str, Any] = {
        "specVersion": "v1alpha1",
        "name": "sqlmesh-handler-test",
        "defaultProfile": "local",
        "runtime": {"features": ["sqlmesh"]},
        "time": {"asOf": "2026-10-15T12:00:00Z"},
        "toolPolicy": {
            "maxPreviewRows": max_preview_rows,
            "allowedAgentTools": ["run_transform", "run_tests", "diff_schema", "diff_data"],
        },
        "profiles": {
            "local": {
                "engine": "duckdb",
                "mode": "hermetic",
                "targetNamespace": target_namespace,
            }
        },
    }
    if transform is not None:
        data["transform"] = transform
    return GloveboxManifest.model_validate(data)


def make_handler(
    tmp_path: Path,
    *,
    transform: dict[str, Any] | None = None,
    target_namespace: str = "sandbox_target",
    engine_adapter: Any = None,
    runner=None,
) -> tuple[SqlmeshHostHandler, GloveboxManifest, Path]:
    workspace = tmp_path / "workspace"
    project = workspace / "analytics"
    project.mkdir(parents=True)
    manifest = make_manifest(
        transform=transform or {"projectDir": "/workspace/analytics"},
        target_namespace=target_namespace,
    )
    handler = SqlmeshHostHandler(
        manifest,
        manifest.profiles["local"],
        workspace_dir=workspace,
        run_id="run-42",
        engine_adapter=engine_adapter,
        runner=runner,
    )
    return handler, manifest, project


def test_plan_and_run_build_safe_argv_and_inject_environment(tmp_path: Path) -> None:
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    handler, _manifest, project = make_handler(
        tmp_path,
        transform={
            "engine": "sqlmesh",
            "projectDir": "/workspace/analytics",
            "gateway": "local-gateway",
            "includeUnmodified": True,
        },
        runner=runner,
    )
    plan = handler.run_transform(
        {"start": "2026-10-01", "skip_backfill": True, "select_models": ["model_a", "model_b"]}
    )
    run = handler.run_transform({"command": "run", "environment": "sandbox_custom"})

    assert plan.success and run.success
    assert calls[0][0] == [
        "sqlmesh",
        "-p",
        str(project),
        "--gateway",
        "local-gateway",
        "plan",
        "sandbox_target",
        "--auto-apply",
        "--no-prompts",
        "--include-unmodified",
        "--skip-backfill",
        "--start",
        "2026-10-01",
        "--end",
        "2026-10-15T12:00:00+00:00",
        "--select-model",
        "model_a",
        "--select-model",
        "model_b",
    ]
    assert calls[1][0][-2:] == ["run", "sandbox_custom"]
    assert calls[0][1]["env"]["GLOVEBOX_RUN_ID"] == "run-42"
    assert calls[0][1]["env"]["GLOVEBOX_TARGET_NAMESPACE"] == "sandbox_target"
    assert calls[1][1]["env"]["GLOVEBOX_TARGET_NAMESPACE"] == "sandbox_custom"
    assert calls[0][1].get("shell") is None


def test_tests_audits_parse_results_and_reconcile_costs(tmp_path: Path) -> None:
    calls = []

    class Executor:
        def reconcile_jobs(self, run_id, *, allowed_namespaces):
            assert run_id == "run-42"
            assert allowed_namespaces == {"sandbox_target"}
            return {"bytes_billed": 15, "query_count": 2}

    adapter = type(
        "Adapter",
        (),
        {"executor": Executor(), "namespace_family": ["sandbox_target"]},
    )()

    def runner(argv, **kwargs):
        calls.append(argv)
        output = "test_alpha ... PASS" if argv[-1] == "needle" else "audit_beta ... WARN"
        return subprocess.CompletedProcess(argv, 0, output, "")

    handler, _manifest, project = make_handler(
        tmp_path,
        transform={"engine": "sqlmesh", "projectDir": "/workspace/analytics", "gateway": "gw"},
        engine_adapter=adapter,
        runner=runner,
    )
    result = handler.run_tests(
        {"pattern": "needle", "start": "2026-10-01", "model": "model_a"}
    )
    assert result.success is True
    assert calls[0] == ["sqlmesh", "-p", str(project), "--gateway", "gw", "test", "-k", "needle"]
    assert calls[1] == [
        "sqlmesh",
        "-p",
        str(project),
        "--gateway",
        "gw",
        "audit",
        "--start",
        "2026-10-01",
        "--end",
        "2026-10-15T12:00:00+00:00",
        "--model",
        "model_a",
    ]
    assert result.metadata["node_results"] == {
        "sqlmesh:unit_tests": "pass",
        "sqlmesh:unit_tests:test_alpha": "pass",
        "sqlmesh:audits": "pass",
        "sqlmesh:audits:audit_beta": "warn",
    }
    assert result.metadata["cost_summary"] == {"bytes_billed": 15, "query_count": 2}


def test_table_diffs_and_preview_limit_are_bounded(tmp_path: Path) -> None:
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "diff", "")

    handler, _manifest, project = make_handler(
        tmp_path,
        transform={"engine": "sqlmesh", "projectDir": "/workspace/analytics"},
        runner=runner,
    )
    schema = handler.diff_schema({"model": "schema.model_a"})
    data = handler.diff_data({"table": "schema.model_a", "limit": 100})
    assert schema.success and data.success
    assert calls[0] == [
        "sqlmesh",
        "-p",
        str(project),
        "table_diff",
        "prod:sandbox_target",
        "schema.model_a",
        "--schema-only",
    ]
    assert calls[1][-4:] == ["schema.model_a", "--show-sample", "--limit", "7"]


@pytest.mark.parametrize("environment", ["prod", "PRODUCTION", "baseline"])
def test_write_commands_refuse_protected_environments(tmp_path: Path, environment: str) -> None:
    handler, _manifest, _project = make_handler(
        tmp_path,
        transform={
            "engine": "sqlmesh",
            "projectDir": "/workspace/analytics",
            "baselineEnvironment": "baseline",
        },
        runner=lambda *_args, **_kwargs: pytest.fail("protected SQLMesh write was executed"),
    )
    with pytest.raises(ValueError, match="protected environment"):
        handler.run_transform({"environment": environment})


@pytest.mark.parametrize(
    "arguments",
    [
        {"command": "plan; touch marker"},
        {"environment": "--gateway=elsewhere"},
        {"gateway": "gw | other"},
        {"select_models": ["model_a", "$(whoami)"]},
        {"models": "`whoami`"},
        {"start": "--bad"},
        {"end": "2026-10-01\n--help"},
        {"pattern": "; injected"},
    ],
)
def test_shell_and_flag_tokens_are_rejected(tmp_path: Path, arguments: dict) -> None:
    handler, _manifest, _project = make_handler(
        tmp_path,
        transform={"engine": "sqlmesh", "projectDir": "/workspace/analytics"},
        runner=lambda *_args, **_kwargs: pytest.fail("unsafe SQLMesh call was executed"),
    )
    call = handler.run_tests if "pattern" in arguments else handler.run_transform
    with pytest.raises(ValueError, match="unsafe|command must"):
        call(arguments)


def test_project_dir_cannot_escape_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manifest = make_manifest(transform={"engine": "sqlmesh", "projectDir": "/tmp/external"})
    handler = SqlmeshHostHandler(manifest, manifest.profiles["local"], workspace_dir=workspace)
    with pytest.raises(ValueError, match="inside workspace_dir"):
        handler.run_transform({})


def test_broker_registers_sqlmesh_and_writes_signed_rich_receipt(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "analytics"
    project.mkdir(parents=True)
    manifest = make_manifest(
        transform={"engine": "sqlmesh", "projectDir": "/workspace/analytics"}
    )
    broker = HostBroker(
        manifest,
        workspace_dir=workspace,
        artifacts_dir=tmp_path / "artifacts",
        run_id="sqlmesh-run",
        signing_key="receipt-key",
    )
    registered = broker.registry._tools["run_transform"].handler.__self__
    assert isinstance(registered, SqlmeshHostHandler)

    class Executor:
        def reconcile_jobs(self, run_id, *, allowed_namespaces):
            return {"bytes_billed": 23}

    registered.engine_adapter = type("Adapter", (), {"executor": Executor()})()
    registered.runner = lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 0, "model_alpha ... PASS", ""
    )
    response = broker.call_tool("run_tests", {"mode": "unit"})
    assert response["success"] is True
    receipt = ExecutionReceipt(
        **json.loads(broker.receipt_paths[0].read_text(encoding="utf-8"))
    )
    assert receipt.node_results["sqlmesh:unit_tests"] == "pass"
    assert receipt.node_results["sqlmesh:unit_tests:model_alpha"] == "pass"
    assert receipt.cost_summary == {"bytes_billed": 23}
    assert verify_receipt_signature(receipt, "receipt-key")
