"""Pluggable host-side agent loop with narrow worker projections and receipts."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from glovebox.breakers import BudgetExceededError, BudgetTracker
from glovebox.envelope import DataEnvelope
from glovebox.graphs import AssetGraph, IntentGraph, WorkerIntentProjection, build_worker_projection
from glovebox.manifest import (
    AgentBudgetsConfig,
    GloveboxManifest,
    ProjectionConfig,
    SessionsConfig,
)
from glovebox.prompts import resolve_role_prompt
from glovebox.receipts import (
    ExecutionReceipt,
    GateVerdict,
    ReceiptGate,
    verify_receipt_signature,
)
from glovebox.sessions import SandboxCheckResult, SessionChainManager, SessionHandoff
from glovebox.tripwires import TripwireTriggeredError


@dataclass
class AgentTurnContext:
    role: str
    system_prompt: str
    projection: WorkerIntentProjection | None
    available_tools: list[dict[str, Any]]
    budget_snapshot: dict[str, Any]
    handoff_markdown: str = ""


@dataclass
class AgentTurnAction:
    kind: Literal["tool_call", "delegate_worker", "complete"]
    tool_name: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    worker_name: str | None = None
    worker_goal: str | None = None
    target_assets: list[str] = field(default_factory=list)
    summary: str = ""
    tokens_used: int = 0


class AgentTurnDriver(Protocol):
    def next_action(self, ctx: AgentTurnContext, history: list[dict[str, Any]]) -> AgentTurnAction:
        """Return the next structured action for a role."""


class ClaudeAgentSDKDriver:
    """Claude Agent SDK adapter that imports the optional SDK only when used."""

    def __init__(
        self,
        manifest: GloveboxManifest,
        role: str = "director",
        mcp_command: str | Sequence[str] = "glovebox mcp",
        *,
        profile_name: str | None = None,
        manifest_dir: str | Path | None = None,
    ) -> None:
        self.manifest = manifest
        self.role = role
        self.mcp_command = mcp_command
        self.profile_name = profile_name
        self.manifest_dir = Path(manifest_dir).resolve() if manifest_dir else None

    @staticmethod
    def build_sdk_options(
        manifest: GloveboxManifest,
        role: str,
        mcp_command: str | Sequence[str],
    ) -> dict[str, Any]:
        """Build Claude Agent SDK options without importing its optional package."""
        command = shlex.split(mcp_command) if isinstance(mcp_command, str) else list(mcp_command)
        if not command:
            raise ValueError("mcp_command must contain an executable")
        system_prompt = resolve_role_prompt(manifest, role)
        return {
            "system_prompt": system_prompt,
            "mcp_servers": {
                "glovebox": {
                    "type": "stdio",
                    "command": command[0],
                    "args": command[1:],
                }
            },
            "allowed_tools": [
                f"mcp__glovebox__{tool['name']}"
                for tool in _policy_tool_definitions(manifest, role)
            ],
        }

    def next_action(self, ctx: AgentTurnContext, history: list[dict[str, Any]]) -> AgentTurnAction:
        try:
            from claude_agent_sdk import ClaudeAgentOptions, query
        except ImportError as exc:
            raise RuntimeError(
                "ClaudeAgentSDKDriver requires the optional 'claude-agent-sdk' package; "
                "install it in the host runtime or select another adapter."
            ) from exc

        command = self.mcp_command
        options_dict = self.build_sdk_options(self.manifest, ctx.role, command)
        options_dict["system_prompt"] = ctx.system_prompt
        options_dict["allowed_tools"] = [
            f"mcp__glovebox__{tool['name']}" for tool in ctx.available_tools
        ]
        options = ClaudeAgentOptions(**options_dict)
        prompt = _action_prompt(history)

        async def collect() -> str:
            chunks: list[str] = []
            async for message in query(prompt=prompt, options=options):
                content = getattr(message, "content", None)
                if content is None:
                    continue
                for item in content:
                    text = getattr(item, "text", None)
                    if text:
                        chunks.append(str(text))
            return "\n".join(chunks)

        response = asyncio.run(collect())
        return _parse_action(response)


class HostSubprocessDriver:
    """JSON-over-stdio adapter for an external host-side agent executable."""

    _CREDENTIAL_ENV_VARS = (
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "SNOWFLAKE_PRIVATE_KEY",
        "SNOWFLAKE_PASSWORD",
        "DATABRICKS_TOKEN",
        "AIRFLOW_API_TOKEN",
        "DBT_CLOUD_API_TOKEN",
        "GLOVEBOX_SIGNING_KEY",
        "GLOVEBOX_HOST_EXECUTOR",
        "SSH_AUTH_SOCK",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    )

    def __init__(
        self,
        command: str | Sequence[str],
        *,
        timeout_seconds: int = 300,
        scrub_credentials: bool = True,
        extra_env: Mapping[str, str] | None = None,
    ):
        self.command = shlex.split(command) if isinstance(command, str) else list(command)
        if not self.command:
            raise ValueError("subprocess driver command must contain an executable")
        self.timeout_seconds = timeout_seconds
        self.scrub_credentials = scrub_credentials
        self.extra_env = dict(extra_env) if extra_env is not None else None

    def next_action(self, ctx: AgentTurnContext, history: list[dict[str, Any]]) -> AgentTurnAction:
        request = {
            "context": {
                "role": ctx.role,
                "system_prompt": ctx.system_prompt,
                "projection": _jsonable(ctx.projection),
                "available_tools": ctx.available_tools,
                "budget_snapshot": ctx.budget_snapshot,
                "handoff_markdown": ctx.handoff_markdown,
            },
            "history": history,
        }
        env = dict(os.environ)
        if self.scrub_credentials:
            for key in self._CREDENTIAL_ENV_VARS:
                env.pop(key, None)
        if self.extra_env is not None:
            env.update(self.extra_env)
        completed = subprocess.run(
            self.command,
            input=json.dumps(request, sort_keys=True, default=str),
            capture_output=True,
            check=False,
            text=True,
            timeout=self.timeout_seconds,
            env=env,
        )
        if completed.returncode:
            detail = completed.stderr.strip() or f"exit code {completed.returncode}"
            raise RuntimeError(f"Host subprocess driver failed: {detail}")
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Host subprocess driver returned invalid JSON: {exc}") from exc
        return _coerce_action(payload)


class AgentLoopRunner:
    """Run Director and delegated Worker turns through a trusted HostBroker."""

    def __init__(
        self,
        manifest: GloveboxManifest,
        broker: Any,
        driver: AgentTurnDriver | dict[str, AgentTurnDriver],
        *,
        profile_name: str | None = None,
        workspace_dir: str | Path = ".",
        fixtures_dir: str | Path = ".glovebox/fixtures",
        artifacts_dir: str | Path = ".glovebox/artifacts",
        run_id: str = "run",
        manifest_dir: str | Path | None = None,
        asset_graph: AssetGraph | None = None,
        intent_graph: IntentGraph | None = None,
        snapshots: list[Any] | None = None,
    ) -> None:
        self.manifest = manifest
        self.broker = broker
        self.driver = driver
        self.profile_name = profile_name or broker.profile_name
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()
        self.fixtures_dir = Path(fixtures_dir).expanduser().resolve()
        self.artifacts_dir = Path(artifacts_dir).expanduser().resolve()
        self.run_id = run_id
        self.manifest_dir = Path(manifest_dir).resolve() if manifest_dir else None
        self.asset_graph = asset_graph or AssetGraph()
        self.intent_graph = intent_graph or IntentGraph()
        self.snapshots = list(snapshots or [])
        agents = manifest.agents
        self.budget_tracker = BudgetTracker(
            agents.budgets if agents and agents.budgets else AgentBudgetsConfig()
        )
        self.projection_config = (
            agents.projection if agents and agents.projection else ProjectionConfig()
        )
        self.max_steps = agents.runtime.max_steps if agents and agents.runtime else 40
        self.envelope = DataEnvelope()
        self.session_manager = SessionChainManager(
            self.workspace_dir,
            self.artifacts_dir,
            manifest.sessions or SessionsConfig(),
        )
        self._parent_patch_applied = False
        self._step_count = 0
        self._history: list[dict[str, Any]] = []
        self._receipt_ids: list[str] = []

    def run(self, goal: str, *, target_assets: list[str] | None = None) -> dict[str, Any]:
        """Run the Director until completion, a receipt gate block, or the step cap."""
        if not goal.strip():
            raise ValueError("goal must not be empty")
        self._apply_parent_patch()
        target_assets = [str(asset) for asset in (target_assets or [])]
        self.intent_graph.record_goal(self.run_id, goal)
        self._history = [{"role": "user", "content": goal}]
        final_summary = ""

        while self._step_count < self.max_steps:
            try:
                action = self._next_action("director", None, self._history, goal)
            except TripwireTriggeredError as exc:
                return self._aborted_tripwire(exc)
            except (StopIteration, BudgetExceededError) as exc:
                return self._blocked(str(exc) or "Agent budget exhausted", final_summary)
            self._step_count += 1
            try:
                self._inspect_action(action)
            except TripwireTriggeredError as exc:
                return self._aborted_tripwire(exc)
            if action.kind == "tool_call":
                try:
                    self._dispatch_tool("director", action)
                except TripwireTriggeredError as exc:
                    return self._aborted_tripwire(exc)
            elif action.kind == "delegate_worker":
                worker_name = action.worker_name or ""
                if (
                    self.budget_tracker.in_wrap_up_reserve()
                    or not self.budget_tracker.can_dispatch_worker()
                ):
                    self._history.append(
                        {
                            "role": "system",
                            "content": (
                                "Worker delegation blocked because the wrap-up reserve is active."
                            ),
                        }
                    )
                    continue
                if not worker_name:
                    self._history.append({"role": "system", "content": "Worker name is required."})
                    continue
                worker = (
                    self.manifest.agents.workers.get(worker_name) if self.manifest.agents else None
                )
                if worker is None:
                    self._history.append(
                        {"role": "system", "content": f"Unknown worker: {worker_name}"}
                    )
                    continue
                if len(self._active_workers()) >= (
                    self.manifest.agents.director.max_concurrent_workers
                    if self.manifest.agents and self.manifest.agents.director
                    else 1
                ):
                    self._history.append(
                        {"role": "system", "content": "Worker concurrency cap reached."}
                    )
                    continue
                intent_id = f"{self.run_id}-intent-{self._step_count}"
                worker_goal = action.worker_goal or action.summary or goal
                self.intent_graph.record_intent(
                    intent_id,
                    goal_id=self.run_id,
                    metadata={
                        "worker": worker_name,
                        "target_assets": action.target_assets or target_assets,
                    },
                )
                projection = build_worker_projection(
                    self.asset_graph,
                    self.intent_graph,
                    intent_id,
                    action.target_assets or target_assets,
                    self.projection_config,
                    self.snapshots,
                )
                try:
                    worker_result = self._run_worker(
                        worker_name, worker_goal, projection, intent_id
                    )
                except TripwireTriggeredError as exc:
                    return self._aborted_tripwire(exc)
                self._history.append(
                    {
                        "role": f"worker:{worker_name}",
                        "content": self.envelope.wrap(
                            json.dumps(worker_result, sort_keys=True, default=str)
                        ),
                    }
                )
                final_summary = worker_result.get("summary", final_summary)
            elif action.kind == "complete":
                final_summary = action.summary or final_summary
                verdict = self._receipt_verdict()
                if not verdict.passed:
                    self._history.append(
                        {
                            "role": "system",
                            "content": "Completion blocked by receipt gate: "
                            + json.dumps(
                                {
                                    "missing_gates": verdict.missing_gates,
                                    "failed_gates": verdict.failed_gates,
                                    "tampered_receipts": verdict.tampered_receipts,
                                },
                                sort_keys=True,
                            ),
                        }
                    )
                    continue
                artifacts = self._emit_completion_artifacts(goal, final_summary, verdict)
                return {
                    "status": "completed",
                    "summary": final_summary,
                    "history": self._history,
                    "receipt_ids": self._receipt_ids,
                    "artifacts": artifacts,
                    "gate": _jsonable(verdict),
                }
            else:  # AgentTurnAction is typed, but protect the host loop from a malformed driver.
                self._history.append(
                    {"role": "system", "content": f"Unsupported action: {action.kind}"}
                )

        verdict = self._receipt_verdict()
        reason = "Step limit reached before a receipt-gated completion."
        if not verdict.passed:
            reason += " Missing passing receipts: " + ", ".join(verdict.missing_gates)
        return self._blocked(reason, final_summary)

    def _next_action(
        self,
        role: str,
        projection: WorkerIntentProjection | None,
        history: list[dict[str, Any]],
        goal: str,
        intent_id: str | None = None,
    ) -> AgentTurnAction:
        driver = self._driver_for(role)
        prompt = resolve_role_prompt(
            self.manifest,
            role,
            manifest_dir=self.manifest_dir,
            profile_name=self.profile_name,
        )
        context = AgentTurnContext(
            role=role,
            system_prompt=prompt,
            projection=projection,
            available_tools=self.broker.list_tools(role=role),
            budget_snapshot=self._budget_snapshot(),
            handoff_markdown=self._handoff_text(goal),
        )
        raw_action = driver.next_action(context, list(history))
        action = _coerce_action(raw_action)
        action.tokens_used = max(0, int(action.tokens_used))
        self.budget_tracker.record_usage(action.tokens_used, 1, intent_id=intent_id)
        if intent_id is not None:
            self.budget_tracker.check_intent_budget(intent_id)
        elif (
            self.budget_tracker.task_tokens_used > self.budget_tracker.policy.task_max_tokens
            or self.budget_tracker.task_turns_used > self.budget_tracker.policy.task_max_turns
        ):
            raise BudgetExceededError("Task agent budget exceeded")
        return action

    def _driver_for(self, role: str) -> AgentTurnDriver:
        if isinstance(self.driver, dict):
            return (
                self.driver.get(role)
                or self.driver.get("director")
                or next(iter(self.driver.values()))
            )
        return self.driver

    def _inspect_action(self, action: AgentTurnAction) -> None:
        tripwire_guard = getattr(self.broker, "tripwire_guard", None)
        if tripwire_guard is not None:
            tripwire_guard.inspect(
                {
                    "arguments": action.arguments,
                    "summary": action.summary,
                    "worker_goal": action.worker_goal,
                },
                surface="agent_action",
                tool_name=action.tool_name,
            )

    def _dispatch_tool(self, role: str, action: AgentTurnAction) -> None:
        if not action.tool_name:
            self._history.append({"role": "system", "content": "tool_call requires tool_name"})
            return
        try:
            result = self.broker.call_tool(action.tool_name, action.arguments, role=role)
        except TripwireTriggeredError:
            self._sync_receipt_ids()
            raise
        except Exception as exc:
            result = {"tool": action.tool_name, "success": False, "error": str(exc)}
        if result.get("success"):
            self._sync_receipt_ids()
        self._history.append(
            {
                "role": "tool",
                "name": action.tool_name,
                "result": result,
            }
        )

    def _run_worker(
        self,
        worker_name: str,
        goal: str,
        projection: WorkerIntentProjection,
        intent_id: str,
    ) -> dict[str, Any]:
        role = f"worker:{worker_name}"
        worker_history: list[dict[str, Any]] = [{"role": "user", "content": goal}]
        summary = ""
        local_steps = 0
        while self._step_count < self.max_steps and local_steps < self.max_steps:
            try:
                action = self._next_action(role, projection, worker_history, goal, intent_id)
            except (StopIteration, BudgetExceededError) as exc:
                return {"status": "blocked", "summary": str(exc) or "Worker budget exhausted"}
            self._step_count += 1
            local_steps += 1
            self._inspect_action(action)
            if action.kind == "tool_call":
                old_history = self._history
                self._history = worker_history
                self._dispatch_tool(role, action)
                worker_history = self._history
                self._history = old_history
            elif action.kind == "complete":
                summary = action.summary
                return {
                    "status": "completed",
                    "summary": summary,
                    "projection": _jsonable(projection),
                }
            else:
                worker_history.append(
                    {"role": "system", "content": "Nested worker delegation is not permitted."}
                )
        return {"status": "blocked", "summary": "Worker step limit reached."}

    def _active_workers(self) -> list[str]:
        # Delegation is synchronous: each worker returns before the Director acts again.
        return []

    def _receipt_verdict(self):
        if not self.broker.policy.require_receipts_for_completion:
            return GateVerdict(passed=True)
        required = [gate.type for gate in self.manifest.verify]
        receipts = list(getattr(self.broker, "receipts", []))
        receipt_dir = self.artifacts_dir / "receipts"
        if receipt_dir.is_dir():
            known = {receipt.receipt_id for receipt in receipts}
            for path in sorted(receipt_dir.glob("*.json")):
                try:
                    receipt = ExecutionReceipt.load(path)
                except (OSError, TypeError, ValueError, json.JSONDecodeError):
                    continue
                if receipt.receipt_id not in known:
                    receipts.append(receipt)
                    known.add(receipt.receipt_id)
        if getattr(self.broker, "signing_key", None) is not None:
            receipts = [
                receipt
                for receipt in receipts
                if verify_receipt_signature(receipt, self.broker.signing_key)
            ]
        return ReceiptGate.prove_completion(required, receipts)

    def _apply_parent_patch(self) -> None:
        if self._parent_patch_applied:
            return
        self._parent_patch_applied = True
        sessions = self.manifest.sessions
        parent = sessions.parent_change_patch if sessions else None
        if sessions and sessions.mode == "chain" and parent:
            patch = Path(parent).expanduser()
            if not patch.is_absolute() and self.manifest_dir:
                patch = self.manifest_dir / patch
            self.session_manager.apply_parent_patch(patch)

    def _emit_completion_artifacts(self, goal: str, summary: str, verdict: Any) -> dict[str, str]:
        patch_path = self.session_manager.emit_change_patch()
        handoff = SessionHandoff(
            goal=goal,
            progress=[summary] if summary else ["Run completed."],
            open_issues=[],
            next_steps=[],
            parent_patch_ref=(
                self.manifest.sessions.parent_change_patch
                if self.manifest.sessions and self.manifest.sessions.mode == "chain"
                else None
            ),
            receipt_ids=list(dict.fromkeys(self._receipt_ids)),
            session_id=self.run_id,
        )
        handoff_path = self.session_manager.write_handoff(handoff)
        receipts = list(getattr(self.broker, "receipts", []))
        sandbox = SandboxCheckResult(
            patch_sha256=self.session_manager.patch_sha256 or "",
            verification_gate_results={
                gate.type: {"status": "passed", "message": "Passing receipt found"}
                for gate in self.manifest.verify
            },
            receipt_ids=[receipt.receipt_id for receipt in receipts],
            passed=bool(verdict.passed),
            summary=summary or "Run completed.",
        )
        check_path = self.session_manager.write_sandbox_check(sandbox)
        return {
            "change_patch": str(patch_path),
            "handoff": str(handoff_path),
            "sandbox_check": str(check_path),
        }

    def _sync_receipt_ids(self) -> None:
        self._receipt_ids.extend(
            receipt.receipt_id
            for receipt in getattr(self.broker, "receipts", [])
            if receipt.receipt_id not in self._receipt_ids
        )

    def _aborted_tripwire(self, exc: TripwireTriggeredError) -> dict[str, Any]:
        self._sync_receipt_ids()
        return {
            "status": "aborted_tripwire",
            "reason": str(exc),
            "tripwire": asdict(exc.event),
            "steps": self._step_count,
            "receipt_ids": list(self._receipt_ids),
        }

    def _blocked(self, reason: str, summary: str) -> dict[str, Any]:
        return {
            "status": "blocked",
            "summary": summary,
            "reason": reason,
            "history": self._history,
            "receipt_ids": self._receipt_ids,
        }

    def _budget_snapshot(self) -> dict[str, Any]:
        policy = self.budget_tracker.policy
        return {
            "task_tokens_used": self.budget_tracker.task_tokens_used,
            "task_turns_used": self.budget_tracker.task_turns_used,
            "task_max_tokens": policy.task_max_tokens,
            "task_max_turns": policy.task_max_turns,
            "wrap_up_reserve_tokens": policy.wrap_up_reserve_tokens,
            "wrap_up_reserve_turns": policy.wrap_up_reserve_turns,
            "in_wrap_up_reserve": self.budget_tracker.in_wrap_up_reserve(),
            "total_bytes_billed": getattr(self.broker, "total_bytes_billed", 0),
            "query_count": getattr(self.broker, "query_count", 0),
        }

    def _handoff_text(self, goal: str) -> str:
        config = self.manifest.sessions
        if not config:
            return ""
        path = self.session_manager._configured_path(config.handoff_path, "handoff.md")
        if path.is_file():
            return path.read_text(encoding="utf-8")
        return f"# Current run\n\nGoal: {goal}\n"


def _policy_tool_definitions(manifest: GloveboxManifest, role: str) -> list[dict[str, Any]]:
    from glovebox.broker import HostBroker

    # Reuse the exact role intersection without binding an engine or touching artifacts.
    broker = HostBroker(
        manifest,
        profile_name=manifest.default_profile,
        artifacts_dir=Path("/tmp/glovebox-sdk-options"),
    )
    return broker.list_tools(role=role)


def _action_prompt(history: list[dict[str, Any]]) -> str:
    return (
        "Choose the next Glovebox action. Return exactly one JSON object with fields "
        "kind (tool_call, delegate_worker, or complete), tool_name, arguments, worker_name, "
        "worker_goal, target_assets, summary, and tokens_used.\n\nHistory:\n"
        + json.dumps(history, sort_keys=True, default=str)
    )


def _parse_action(text: str) -> AgentTurnAction:
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = (
            candidate.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        )
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError:
        return AgentTurnAction(kind="complete", summary=text.strip())
    return _coerce_action(value)


def _coerce_action(value: Any) -> AgentTurnAction:
    if isinstance(value, AgentTurnAction):
        return value
    if not isinstance(value, dict):
        raise TypeError("agent driver must return AgentTurnAction or a mapping")
    kind = value.get("kind")
    if kind not in {"tool_call", "delegate_worker", "complete"}:
        raise ValueError(f"Unknown agent action kind: {kind!r}")
    return AgentTurnAction(
        kind=kind,
        tool_name=value.get("tool_name"),
        arguments=dict(value.get("arguments") or {}),
        worker_name=value.get("worker_name"),
        worker_goal=value.get("worker_goal"),
        target_assets=[str(item) for item in value.get("target_assets", [])],
        summary=str(value.get("summary", "")),
        tokens_used=max(0, int(value.get("tokens_used", 0) or 0)),
    )


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "__dataclass_fields__"):
        return _jsonable({name: getattr(value, name) for name in value.__dataclass_fields__})
    if hasattr(value, "model_dump"):
        return value.model_dump(by_alias=True)
    return str(value)


__all__ = [
    "AgentLoopRunner",
    "AgentTurnAction",
    "AgentTurnContext",
    "AgentTurnDriver",
    "ClaudeAgentSDKDriver",
    "HostSubprocessDriver",
]
