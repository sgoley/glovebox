from __future__ import annotations

import json
import subprocess
from pathlib import Path

import yaml

from glovebox.broker import HostBroker
from glovebox.graphs import AssetGraph, AssetNode, IntentGraph
from glovebox.manifest import GloveboxManifest
from glovebox.runtime_loop import (
    AgentLoopRunner,
    AgentTurnAction,
    AgentTurnContext,
    ClaudeAgentSDKDriver,
    HostSubprocessDriver,
)
from glovebox.sessions import SessionChainManager


def manifest_data(*, reserve: int = 0) -> dict:
    return {
        "specVersion": "v1alpha1",
        "name": "loop-test",
        "defaultProfile": "local",
        "toolPolicy": {
            "mode": "governed-tools-only",
            "allowRawSql": False,
            "allowedAgentTools": ["inspect_upstream_snapshot", "run_tests"],
            "requireReceiptsForCompletion": True,
        },
        "agents": {
            "topology": "dual-layer",
            "runtime": {"adapter": "generic-mcp", "host": "local", "maxSteps": 12},
            "budgets": {
                "taskMaxTokens": 1000,
                "taskMaxTurns": 10,
                "intentMaxTokens": 800,
                "intentMaxTurns": 6,
                "wrapUpReserveTokens": reserve,
                "wrapUpReserveTurns": 1 if reserve else 0,
            },
            "projection": {"lineageDepth": 2, "maxFacts": 4, "maxSnapshots": 3},
            "director": {
                "model": "test-director",
                "allowedTools": ["run_tests"],
                "maxConcurrentWorkers": 2,
                "maxDelegationDepth": 1,
            },
            "workers": {
                "retriever": {
                    "model": "test-retriever",
                    "operations": ["retrieve", "read"],
                    "allowedTools": ["inspect_upstream_snapshot"],
                },
                "writer": {
                    "model": "test-writer",
                    "operations": ["read", "write"],
                    "allowedTools": ["run_tests"],
                    "writablePaths": ["/workspace"],
                },
            },
        },
        "sessions": {
            "mode": "single",
            "emitChangePatch": True,
            "emitSandboxCheck": True,
        },
        "verify": [{"type": "pytest"}],
        "profiles": {"local": {"engine": "duckdb", "mode": "hermetic", "auth": "none"}},
    }


class ScriptedDriver:
    def __init__(self, scripts: dict[str, list[AgentTurnAction]]) -> None:
        self.scripts = {role: list(actions) for role, actions in scripts.items()}
        self.contexts: dict[str, list[AgentTurnContext]] = {}

    def next_action(self, ctx: AgentTurnContext, history: list[dict]) -> AgentTurnAction:
        self.contexts.setdefault(ctx.role, []).append(ctx)
        actions = self.scripts[ctx.role]
        if not actions:
            raise StopIteration
        return actions.pop(0)


class TestAdapter:
    def run_tests(self, **_arguments):
        return {"success": True, "output": "tests passed"}


def make_runner(
    tmp_path: Path,
    scripts: dict[str, list[AgentTurnAction]],
    *,
    reserve: int = 0,
    graph: AssetGraph | None = None,
    intents: IntentGraph | None = None,
    tripwires: dict | None = None,
) -> tuple[AgentLoopRunner, ScriptedDriver]:
    data = manifest_data(reserve=reserve)
    if tripwires is not None:
        data["toolPolicy"]["tripwires"] = tripwires
    manifest = GloveboxManifest.model_validate(data)
    artifacts = tmp_path / "artifacts"
    broker = HostBroker(
        manifest,
        workspace_dir=tmp_path,
        artifacts_dir=artifacts,
        fixtures_dir=tmp_path / "fixtures",
        run_id="test-run",
        signing_key="test-key",
        engine_adapter=TestAdapter(),
    )
    driver = ScriptedDriver(scripts)
    runner = AgentLoopRunner(
        manifest,
        broker,
        driver,
        workspace_dir=tmp_path,
        artifacts_dir=artifacts,
        run_id="test-run",
        asset_graph=graph,
        intent_graph=intents,
        snapshots=[{"snapshot_id": "snap-1"}],
    )
    return runner, driver


def patch_git_diff(monkeypatch) -> None:
    def fake_git(_self, *args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            args=["git", *args], returncode=0, stdout=b"", stderr=b""
        )

    monkeypatch.setattr(SessionChainManager, "_git", fake_git)


def test_director_delegates_bounded_projection_to_retriever_and_writer(
    tmp_path: Path, monkeypatch
) -> None:
    patch_git_diff(monkeypatch)
    graph = AssetGraph()
    graph.add_asset(AssetNode("source", namespace="analytics"))
    graph.add_asset(AssetNode("target", namespace="analytics"))
    graph.add_edge("source", "target")
    intents = IntentGraph()
    intents.record_fact("fact-1", "test-run-intent-1", "bounded fact", asset_id="target")
    runner, driver = make_runner(
        tmp_path,
        {
            "director": [
                AgentTurnAction(
                    kind="delegate_worker",
                    worker_name="retriever",
                    worker_goal="Inspect target evidence",
                    target_assets=["target"],
                ),
                AgentTurnAction(
                    kind="delegate_worker",
                    worker_name="writer",
                    worker_goal="Implement and verify the change",
                    target_assets=["target"],
                ),
                AgentTurnAction(kind="complete", summary="Work is implemented and verified."),
            ],
            "worker:retriever": [AgentTurnAction(kind="complete", summary="Evidence collected.")],
            "worker:writer": [
                AgentTurnAction(kind="tool_call", tool_name="run_tests"),
                AgentTurnAction(kind="complete", summary="Tests passed."),
            ],
        },
        graph=graph,
        intents=intents,
    )

    result = runner.run("Update target", target_assets=["target"])

    assert result["status"] == "completed"
    retriever_ctx = driver.contexts["worker:retriever"][0]
    assert retriever_ctx.projection is not None
    assert retriever_ctx.projection.target_assets == ["target"]
    assert retriever_ctx.projection.upstream_assets == ["source"]
    assert retriever_ctx.projection.snapshots == [{"snapshot_id": "snap-1"}]
    assert driver.contexts["worker:writer"][0].projection.target_assets == ["target"]
    assert Path(result["artifacts"]["change_patch"]).is_file()
    assert Path(result["artifacts"]["handoff"]).is_file()
    assert Path(result["artifacts"]["sandbox_check"]).is_file()


def test_wrap_up_reserve_blocks_new_worker_delegation(tmp_path: Path, monkeypatch) -> None:
    patch_git_diff(monkeypatch)
    runner, driver = make_runner(
        tmp_path,
        {
            "director": [
                AgentTurnAction(kind="tool_call", tool_name="run_tests", tokens_used=900),
                AgentTurnAction(kind="delegate_worker", worker_name="writer"),
                AgentTurnAction(kind="complete", summary="Finished within the reserve."),
            ],
            "worker:writer": [AgentTurnAction(kind="complete", summary="Should not run")],
        },
        reserve=100,
    )

    result = runner.run("Complete and verify")

    assert result["status"] == "completed"
    assert "worker:writer" not in driver.contexts
    assert any("wrap-up reserve" in str(item.get("content", "")) for item in result["history"])


def test_receipt_gate_blocks_premature_completion_then_passes(tmp_path: Path, monkeypatch) -> None:
    patch_git_diff(monkeypatch)
    runner, _driver = make_runner(
        tmp_path,
        {
            "director": [
                AgentTurnAction(kind="complete", summary="Attempt one."),
                AgentTurnAction(kind="tool_call", tool_name="run_tests"),
                AgentTurnAction(kind="complete", summary="All verification passed."),
            ]
        },
    )

    result = runner.run("Run the required verification")

    assert result["status"] == "completed"
    assert any(
        "Completion blocked by receipt gate" in str(item.get("content", ""))
        for item in result["history"]
    )
    check = json.loads(Path(result["artifacts"]["sandbox_check"]).read_text(encoding="utf-8"))
    assert check["passed"] is True
    assert check["receipt_ids"]


def test_claude_sdk_options_are_built_without_optional_sdk(tmp_path: Path) -> None:
    manifest = GloveboxManifest.model_validate(manifest_data())
    options = ClaudeAgentSDKDriver.build_sdk_options(
        manifest, "director", ["glovebox", "mcp", "manifest.yaml"]
    )
    assert options["system_prompt"].startswith("# Glovebox Director")
    assert options["mcp_servers"]["glovebox"] == {
        "type": "stdio",
        "command": "glovebox",
        "args": ["mcp", "manifest.yaml"],
    }
    assert options["allowed_tools"] == ["mcp__glovebox__run_tests"]


def test_run_dry_run_cli_prints_runtime_and_tool_surface(tmp_path: Path, capsys) -> None:
    manifest_path = tmp_path / "glovebox.yaml"
    manifest_path.write_text(yaml.safe_dump(manifest_data(), sort_keys=False), encoding="utf-8")

    from glovebox.cli import main

    result = main(
        [
            "run",
            str(manifest_path),
            "--goal",
            "Inspect the configured runtime",
            "--dry-run",
            "--workspace",
            str(tmp_path),
            "--artifacts",
            str(tmp_path / "artifacts"),
        ]
    )

    output = capsys.readouterr().out
    assert result == 0
    assert "Director prompt:" in output
    assert "Worker roster:" in output
    assert "Runtime binding:" in output
    assert "MCP tool surface (director):" in output
    assert "run_tests" in output
    assert "Budget limits:" in output
    assert "Session chain:" in output


def test_agent_loop_aborts_when_honeytoken_appears_in_agent_action(tmp_path: Path) -> None:
    canary = "CANARY_TOKEN_123"
    runner, driver = make_runner(
        tmp_path,
        {
            "director": [
                AgentTurnAction(kind="complete", summary=f"finish with {canary}"),
                AgentTurnAction(kind="complete", summary="This turn must never run."),
            ]
        },
        tripwires={"honeytokens": [canary]},
    )

    result = runner.run("Complete safely")

    assert result["status"] == "aborted_tripwire"
    assert result["tripwire"]["surface"] == "agent_action"
    assert result["tripwire"]["trigger_kind"] == "honeytoken"
    assert canary not in result["reason"]
    assert result["steps"] == 1
    assert len(driver.contexts["director"]) == 1


def test_agent_loop_aborts_when_honeytoken_appears_in_tool_output(tmp_path: Path) -> None:
    runner, driver = make_runner(
        tmp_path,
        {
            "director": [
                AgentTurnAction(kind="tool_call", tool_name="run_tests"),
                AgentTurnAction(kind="complete", summary="This turn must never run."),
            ]
        },
        tripwires={"honeytokens": ["tests passed"]},
    )

    result = runner.run("Run verification")

    assert result["status"] == "aborted_tripwire"
    assert result["tripwire"]["surface"] == "tool_output"
    assert result["tripwire"]["tool_name"] == "run_tests"
    assert "tests passed" not in result["reason"]
    assert len(result["receipt_ids"]) == 1
    assert len(driver.contexts["director"]) == 1


def test_host_subprocess_driver_scrubs_credentials_by_default(monkeypatch) -> None:
    import glovebox.runtime_loop as runtime_loop

    credential_keys = HostSubprocessDriver._CREDENTIAL_ENV_VARS
    assert {"SSH_AUTH_SOCK", "GITHUB_TOKEN", "GH_TOKEN"} <= set(credential_keys)
    for key in credential_keys:
        monkeypatch.setenv(key, "sensitive-value")
    monkeypatch.setenv("GLOVEBOX_NORMAL_SETTING", "preserved")
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured.update(kwargs)
        return subprocess.CompletedProcess(
            command, 0, stdout='{"kind":"complete","summary":"done"}', stderr=""
        )

    monkeypatch.setattr(runtime_loop.subprocess, "run", fake_run)
    context = AgentTurnContext("director", "", None, [], {})
    action = HostSubprocessDriver(
        ["agent-worker"], extra_env={"WORKER_LABEL": "isolated"}
    ).next_action(context, [])

    assert action.kind == "complete"
    assert captured["env"]["PATH"]
    assert captured["env"]["GLOVEBOX_NORMAL_SETTING"] == "preserved"
    assert captured["env"]["WORKER_LABEL"] == "isolated"
    assert all(key not in captured["env"] for key in credential_keys)


def test_host_subprocess_driver_can_inherit_credentials_and_add_environment(monkeypatch) -> None:
    import glovebox.runtime_loop as runtime_loop

    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "explicitly-inherited")
    captured = {}

    def fake_run(command, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(
            command, 0, stdout='{"kind":"complete","summary":"done"}', stderr=""
        )

    monkeypatch.setattr(runtime_loop.subprocess, "run", fake_run)
    context = AgentTurnContext("director", "", None, [], {})
    HostSubprocessDriver(
        ["agent-worker"], scrub_credentials=False, extra_env={"WORKER_MODE": "test"}
    ).next_action(context, [])

    assert captured["env"]["AWS_SECRET_ACCESS_KEY"] == "explicitly-inherited"
    assert captured["env"]["WORKER_MODE"] == "test"
