from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from glovebox.broker import HostBroker
from glovebox.dbt_handler import DbtHostHandler
from glovebox.manifest import GloveboxManifest
from glovebox.receipts import ExecutionReceipt, verify_receipt_signature


def manifest_data(*, transform: dict | None = None, features: list[str] | None = None) -> dict:
    data = {
        "specVersion": "v1alpha1",
        "name": "dbt-handler-test",
        "defaultProfile": "local",
        "runtime": {"features": features or []},
        "toolPolicy": {
            "mode": "governed-tools-only",
            "allowedAgentTools": ["run_transform", "run_tests", "diff_schema"],
        },
        "profiles": {
            "local": {
                "engine": "duckdb",
                "mode": "hermetic",
                "targetNamespace": "sandbox_target",
            }
        },
        "upstreamSnapshots": [
            {
                "id": "dbt-state",
                "source": "dbt-artifacts",
                "mountPath": "/fixtures/state",
                "artifacts": ["manifest.json"],
            }
        ],
    }
    if transform is not None:
        data["transform"] = transform
    return data


def loaded_manifest(**kwargs: Any) -> GloveboxManifest:
    return GloveboxManifest.model_validate(manifest_data(**kwargs))


def write_run_results(project_dir: Path, results: list[dict[str, Any]]) -> Path:
    target = project_dir / "target"
    target.mkdir(parents=True, exist_ok=True)
    result_path = target / "run_results.json"
    result_path.write_text(json.dumps({"results": results}), encoding="utf-8")
    return result_path


def test_argv_environment_and_result_statuses(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "analytics"
    project.mkdir(parents=True)
    fixtures = tmp_path / "fixtures"
    (fixtures / "state").mkdir(parents=True)
    manifest = loaded_manifest(
        transform={
            "projectDir": "/workspace/analytics",
            "stateSnapshotId": "dbt-state",
            "defer": True,
            "favorState": True,
            "selection": "state:modified+",
            "excludeTags": ["archived"],
        }
    )
    write_run_results(
        project,
        [
            {"unique_id": "model.pkg.good", "status": "success"},
            {"unique_id": "test.pkg.warning", "status": "warn"},
            {"unique_id": "test.pkg.bad", "status": "fail"},
            {"unique_id": "model.pkg.skipped", "status": "skipped"},
        ],
    )
    calls: dict[str, Any] = {}

    def runner(argv, **kwargs):
        calls["argv"] = argv
        calls["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, stdout="built", stderr="")

    handler = DbtHostHandler(
        manifest,
        manifest.profiles["local"],
        workspace_dir=workspace,
        fixtures_dir=fixtures,
        run_id="run-123",
        engine_adapter=type("Adapter", (), {"target_namespace": "sandbox_target"})(),
        runner=runner,
    )
    result = handler.run_transform(
        {
            "selector": "state:modified+",
            "exclude": ["tag:slow"],
            "vars": {"batch_size": 5},
            "full_refresh": True,
        }
    )
    argv = calls["argv"]
    assert result.success is True
    assert "--state" in argv and str(fixtures / "state") in argv
    assert "--defer" in argv and "--favor-state" in argv
    assert argv[argv.index("--select") + 1] == "state:modified+"
    assert "tag:slow" in argv and "tag:archived" in argv
    assert argv[argv.index("--vars") + 1] == '{"batch_size": 5}'
    assert "--full-refresh" in argv
    assert calls["kwargs"]["env"]["GLOVEBOX_RUN_ID"] == "run-123"
    assert calls["kwargs"]["env"]["GLOVEBOX_TARGET_NAMESPACE"] == "sandbox_target"
    assert result.metadata["node_results"] == {
        "model.pkg.good": "pass",
        "test.pkg.warning": "warn",
        "test.pkg.bad": "fail",
    }


def test_dbt_fusion_static_analysis_defer_state_and_engine_environment(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "analytics"
    project.mkdir(parents=True)
    fixtures = tmp_path / "fixtures"
    (fixtures / "state").mkdir(parents=True)
    (fixtures / "defer-state").mkdir(parents=True)
    data = manifest_data(
        transform={
            "engine": "dbt-fusion",
            "projectDir": "/workspace/analytics",
            "stateSnapshotId": "dbt-state",
            "deferStateSnapshotId": "dbt-defer-state",
            "staticAnalysis": "strict",
            "defer": True,
        }
    )
    data["upstreamSnapshots"].append(
        {
            "id": "dbt-defer-state",
            "source": "dbt-artifacts",
            "mountPath": "/fixtures/defer-state",
            "artifacts": ["manifest.json"],
        }
    )
    manifest = GloveboxManifest.model_validate(data)
    calls = {}

    def runner(argv, **kwargs):
        calls["argv"] = argv
        calls["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    handler = DbtHostHandler(
        manifest,
        manifest.profiles["local"],
        workspace_dir=workspace,
        fixtures_dir=fixtures,
        runner=runner,
    )
    result = handler.run_transform({})
    argv = calls["argv"]
    env = calls["kwargs"]["env"]
    assert result.success is True
    assert argv[0] == "dbt"
    assert "--static-analysis" in argv and argv[argv.index("--static-analysis") + 1] == "strict"
    assert "--defer-state" in argv
    assert argv[argv.index("--defer-state") + 1] == str(fixtures / "defer-state")
    assert env["DBT_ENGINE_PROJECT_DIR"] == str(project)
    assert env["DBT_ENGINE_STATE"] == str(fixtures / "state")
    assert env["DBT_ENGINE_DEFER"] == "true"
    assert env["DBT_ENGINE_DEFER_STATE"] == str(fixtures / "defer-state")


def test_dbt_fusion_executable_override_and_nonfusion_static_validation(tmp_path: Path) -> None:
    fusion = loaded_manifest(
        transform={"engine": "dbt-fusion", "projectDir": "/workspace", "executable": "dbtf"}
    )
    captured = []
    handler = DbtHostHandler(
        fusion,
        fusion.profiles["local"],
        workspace_dir=tmp_path,
        runner=lambda argv, **_kwargs: captured.append(argv)
        or subprocess.CompletedProcess(argv, 0, "", ""),
    )
    handler.run_tests({})
    assert captured[0][0] == "dbtf"
    assert captured[0][captured[0].index("--static-analysis") + 1] == "baseline"

    core = loaded_manifest(transform={"projectDir": "/workspace"})
    core_handler = DbtHostHandler(
        core,
        core.profiles["local"],
        workspace_dir=tmp_path,
        runner=lambda *_args, **_kwargs: pytest.fail("invalid static analysis ran"),
    )
    with pytest.raises(ValueError, match="static_analysis"):
        core_handler.run_transform({"static_analysis": "unsafe"})


def test_broker_registers_dbt_handler_and_writes_signed_node_receipt(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manifest = loaded_manifest(transform={"projectDir": "/workspace"})

    def runner(argv, **_kwargs):
        write_run_results(
            workspace,
            [
                {"unique_id": "model.pkg.good", "status": "success"},
                {"unique_id": "test.pkg.warning", "status": "warn"},
                {"unique_id": "test.pkg.bad", "status": "error"},
            ],
        )
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    broker = HostBroker(
        manifest,
        workspace_dir=workspace,
        fixtures_dir=tmp_path / "fixtures",
        artifacts_dir=tmp_path / "artifacts",
        signing_key="receipt-key",
    )
    tool = broker.registry._tools["run_transform"]
    tool.handler.__self__.runner = runner
    response = broker.call_tool("run_transform", {})
    assert response["success"] is True
    receipt_payload = json.loads(broker.receipt_paths[0].read_text(encoding="utf-8"))
    receipt = ExecutionReceipt(**receipt_payload)
    assert receipt.node_results == {
        "model.pkg.good": "pass",
        "test.pkg.warning": "warn",
        "test.pkg.bad": "fail",
    }
    assert verify_receipt_signature(receipt, "receipt-key")


def test_reconcile_jobs_cost_summary_is_attached(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    write_run_results(
        project,
        [
            {
                "unique_id": "model.pkg.one",
                "status": "success",
                "adapter_response": {"bytes_billed": 12, "bytes_processed": 30},
            }
        ],
    )

    class Executor:
        def reconcile_jobs(self, run_id, *, allowed_namespaces):
            assert run_id == "run-cost"
            assert allowed_namespaces == {"sandbox_target"}
            return {"total_bytes_billed": 20, "query_count": 2}

    adapter = type(
        "Adapter",
        (),
        {
            "executor": Executor(),
            "namespace_family": ["sandbox_target"],
            "target_namespace": "sandbox_target",
        },
    )()
    manifest = loaded_manifest(transform={"projectDir": "/workspace"})
    handler = DbtHostHandler(
        manifest,
        manifest.profiles["local"],
        workspace_dir=project,
        engine_adapter=adapter,
        run_id="run-cost",
        runner=lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    result = handler.run_transform({})
    assert result.metadata["cost_summary"] == {
        "total_bytes_billed": 20,
        "total_bytes_processed": 30,
        "query_count": 2,
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {"selector": "; rm -rf /"},
        {"selector": "$(whoami)"},
        {"selector": "`whoami`"},
        {"selector": "model_a | model_b"},
        {"target": "--profiles-dir=/tmp"},
        {"selector": "--profiles-dir=/tmp"},
        {"command": "run; rm -rf /"},
        {"exclude": ["`bad`"]},
        {"exclude_tags": ["tag:bad | model.good"]},
        {"vars": {"--profiles-dir": "/tmp"}},
    ],
)
def test_agent_arguments_reject_shell_and_flag_injection(tmp_path: Path, arguments: dict) -> None:
    manifest = loaded_manifest(transform={"projectDir": "/workspace"})
    handler = DbtHostHandler(
        manifest,
        manifest.profiles["local"],
        workspace_dir=tmp_path,
        runner=lambda *_args, **_kwargs: pytest.fail("unsafe dbt call was executed"),
    )
    with pytest.raises(ValueError, match="unsafe|command must|safe identifiers"):
        handler.run_transform(arguments)


def test_project_and_explicit_state_paths_cannot_escape_roots(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    fixtures = tmp_path / "fixtures"
    workspace.mkdir()
    fixtures.mkdir()
    manifest = loaded_manifest(transform={"projectDir": "/workspace/../outside"})
    handler = DbtHostHandler(
        manifest,
        manifest.profiles["local"],
        workspace_dir=workspace,
        fixtures_dir=fixtures,
        runner=lambda *_args, **_kwargs: pytest.fail("unsafe dbt call was executed"),
    )
    with pytest.raises(ValueError, match="inside workspace_dir"):
        handler.run_transform({})

    safe_manifest = loaded_manifest(transform={"projectDir": "/workspace"})
    handler = DbtHostHandler(
        safe_manifest,
        safe_manifest.profiles["local"],
        workspace_dir=workspace,
        fixtures_dir=fixtures,
        runner=lambda *_args, **_kwargs: pytest.fail("unsafe dbt call was executed"),
    )
    with pytest.raises(ValueError, match="inside fixtures_dir"):
        handler.run_transform({"state": str(tmp_path / "external-state")})


def test_diff_schema_compares_fixture_baseline_to_workspace_manifest(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    current_target = workspace / "target"
    current_target.mkdir(parents=True)
    fixtures = tmp_path / "fixtures"
    state_dir = fixtures / "state"
    state_dir.mkdir(parents=True)
    baseline = {
        "nodes": {
            "model.pkg.keep": {"columns": {"id": {"data_type": "integer"}}},
            "model.pkg.remove": {"columns": {"old": {"data_type": "string"}}},
        }
    }
    current = {
        "nodes": {
            "model.pkg.keep": {"columns": {"id": {"data_type": "string"}}},
            "model.pkg.add": {"columns": {"id": {"data_type": "integer"}}},
        }
    }
    (state_dir / "manifest.json").write_text(json.dumps(baseline), encoding="utf-8")
    (current_target / "manifest.json").write_text(json.dumps(current), encoding="utf-8")
    manifest = loaded_manifest(
        transform={"projectDir": "/workspace", "stateSnapshotId": "dbt-state"}
    )
    result = DbtHostHandler(
        manifest,
        manifest.profiles["local"],
        workspace_dir=workspace,
        fixtures_dir=fixtures,
        runner=lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0, "{}\n", ""),
    ).diff_schema({})
    assert result.success is True
    assert result.output["added"] == ["model.pkg.add"]
    assert result.output["removed"] == ["model.pkg.remove"]
    assert result.output["changed"][0]["unique_id"] == "model.pkg.keep"
    assert result.output["baseline_available"] is True


@pytest.mark.parametrize(
    "manifest_kwargs",
    [
        {"transform": {"projectDir": "/workspace"}},
        {"transform": {"engine": "dbt-fusion", "projectDir": "/workspace"}},
        {"features": ["dbt-core"]},
        {"features": ["dbt-fusion"]},
    ],
)
def test_broker_auto_registers_dbt_tools_unless_overridden(
    tmp_path: Path, manifest_kwargs: dict
) -> None:
    manifest = loaded_manifest(**manifest_kwargs)
    broker = HostBroker(manifest, workspace_dir=tmp_path / "workspace")
    handler = broker.registry._tools["run_transform"].handler
    assert isinstance(handler.__self__, DbtHostHandler)

    def custom(_arguments):
        return {"success": True, "output": "custom"}

    overridden = HostBroker(
        manifest,
        workspace_dir=tmp_path / "custom-workspace",
        handlers={"run_transform": custom},
    )
    assert overridden.registry._tools["run_transform"].handler is custom
