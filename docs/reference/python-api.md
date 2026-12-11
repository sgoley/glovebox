# Python API reference

The package re-exports the main contracts from `glovebox`. Import the interfaces from the package root unless noted. These APIs describe reusable contracts; cloud engine operations and complete agent orchestration are not all bound to live services.

## Manifests and adapters

```python
from pathlib import Path

from glovebox import get_engine_adapter, load_manifest

manifest = load_manifest(Path("examples/minimal-duckdb/glovebox.yaml"))
profile = manifest.profiles[manifest.default_profile or "local"]
adapter = get_engine_adapter(profile, state_dir=Path(".glovebox/state"))
state = adapter.provision()
adapter.checkpoint("before-change")
adapter.reset()
adapter.teardown()
```

- `load_manifest(path: str | Path) -> GloveboxManifest` resolves local `extends`, validates the merged mapping against `spec/glovebox.schema.json`, then validates the typed model. It raises `ValueError` for invalid manifests and `OSError` for file failures.
- `validate_manifest_dict(data: dict[str, Any]) -> list[str]` returns stable JSON Schema error strings without resolving inheritance.
- `get_engine_adapter(profile: Profile, state_dir: Path | None = None, run_id: str | None = None) -> EngineAdapter` returns the local DuckDB adapter or a cloud dry-run adapter for BigQuery, Snowflake, or Databricks. DuckDB requires `mode: hermetic`; cloud adapters require a namespace and TTL. Their live lifecycle methods raise `AdapterNotBoundError` until a host executor is bound.
- `EngineAdapter` is an abstract contract with `provision() -> EngineState`, `checkpoint(name) -> CheckpointRef`, `restore(name) -> EngineState`, `reset() -> EngineState`, `teardown() -> None`, `sweep_orphans(prefix, max_age_minutes) -> list[str]`, `execute_readonly(sql) -> list[dict[str, Any]]`, and `status() -> EngineState`.

## Governed tools and untrusted output

`ToolInvocation` is an immutable value with `name`, `arguments` (default `{}`), and optional `sql`. `ToolResult` carries `name`, `success`, `output`, `error`, and `metadata`. A `GovernedTool` implements `invoke(invocation) -> ToolResult`.

`ToolRegistry(policy=None, audit_log_path=None, fail_loop_guard=None, output_spiller=None, data_envelope=None)` provides `register(tool)`, `invoke(invocation)`, and `frame_untrusted_output(payload)`. It rejects calls outside the policy allowlist and SQL-bearing calls when raw SQL is disabled. String output can be spilled and/or wrapped; audit records append to the configured JSONL path. Exceptions and policy violations are surfaced as described by the implementation; the registry is not a credential broker.

```python
from glovebox import DataEnvelope, OutputSpiller, ToolPolicy, ToolRegistry

policy = ToolPolicy(allowedAgentTools=["inspect_upstream_snapshot"])
registry = ToolRegistry(
    policy,
    output_spiller=OutputSpiller(Path("/artifacts/spill"), max_bytes=32_768),
    data_envelope=DataEnvelope(),
)
```

- `DataEnvelope(nonce: str | None = None)` generates a random 16-byte hex nonce when omitted. `neutralize(text)` replaces marker-stem occurrences; `wrap(text)` returns the start marker, payload, and matching end marker. The instance is also callable as `wrap`.
- `OutputSpiller(spill_dir: Path, max_bytes: int = 32768).spill(payload: str) -> SpillResult | None` returns `None` for a small output or writes a digest-named `.txt` file and returns digest, first 512 encoded bytes as a preview, path, and byte count.

## Budgets and circuit breakers

- `FailLoopGuard(threshold=3).failure(tool_name, arguments, error)` counts repeated normalized failures and raises `FailLoopError` at threshold; `success()` clears the streak. `record_failure` and `record_success` are aliases.
- `AntiPollGuard(threshold=5).record(result)` raises `AntiPollError` after an unchanged result repeats to the threshold. `record_poll` is an alias.
- `BudgetTracker(policy: AgentBudgetsConfig)` exposes `record_usage(tokens, turns, intent_id=None)`, `in_wrap_up_reserve()`, `can_dispatch_worker(estimated_tokens=None, estimated_turns=None)`, and `check_intent_budget(intent_id)`. It raises `BudgetExceededError` on exceeded task or intent limits.

## Asset, intent, and coverage graphs

```python
from glovebox import AssetGraph, CoverageLedger, IntentGraph, build_worker_projection

assets = AssetGraph()
assets.add_asset("orders")
assets.add_asset("daily_revenue")
assets.add_edge("orders", "daily_revenue")

intents = IntentGraph()
intents.record_goal("g1", "Update the orders pipeline")
intents.record_intent("i1", goal_id="g1")
fact = intents.record_fact("f1", "i1", "tests passed", asset_id="daily_revenue")
intents.anchor_receipt(fact.fact_id, "receipt-1", status="passed")
coverage = CoverageLedger(assets, intents).compute(["orders"])
```

- `AssetGraph.add_asset(asset: AssetNode | str, kind="asset", namespace="", metadata=None)` registers a node; `add_edge(upstream_id, downstream_id)` records lineage. `upstream(asset_id, depth=1)` and `downstream(asset_id, depth=1)` return sorted reachable `AssetNode` values up to the requested hop count.
- `IntentGraph` has `record_goal(goal_id, content=None)`, `record_intent(intent_id, goal_id=None, metadata=None)`, `record_fact(fact_id, intent_id, content, asset_id=None)`, and `anchor_receipt(fact_id, receipt_id, status="passed")`.
- `CoverageLedger(asset_graph, intent_graph).compute(modified_asset_ids)` returns sets for `impacted_assets`, `covered_assets`, and `uncovered_assets`; downstream assets are included in the impact set.
- `build_worker_projection(asset_graph, intent_graph, intent_id, target_assets, config, snapshots=None) -> WorkerIntentProjection` bounds lineage using `config.lineage_depth`, and facts/snapshots using their configured maximums. The result includes omitted counts.

## Receipts

```python
from glovebox import ExecutionReceipt, ReceiptGate

receipt = ExecutionReceipt(
    receipt_id="r-tests",
    invocation_id="run-42",
    tool_name="run_tests",
    gate_type="pytest",
    status="passed",
    target_assets=["daily_revenue"],
)
receipt.write(Path("/artifacts/receipts"))
verdict = ReceiptGate.prove_completion(["pytest"], [receipt])
```

`ExecutionReceipt` fields are `receipt_id`, `invocation_id`, `tool_name`, `gate_type`, `status` (`passed`, `failed`, `skipped`), `target_assets`, `summary`, `artifact_paths`, `metrics`, `timestamp_utc`, and `sha256_fingerprint`. It computes a fingerprint by default, supports `valid_fingerprint()`, `write(receipts_dir)`, and `ExecutionReceipt.load(path)`. `ReceiptGate.prove_completion(required_gates, receipts)` returns `GateVerdict(passed, missing_gates, failed_gates, tampered_receipts)`. Fingerprints detect accidental mutation; they are not signatures.

## SPCS bundle and prompt resolution

- `render_spcs_bundle(manifest: GloveboxManifest, profile_name: str, image_ref: str | None = None) -> SpcsRenderBundle` requires a Snowflake profile. The bundle contains `topology`, a `specs` mapping, and `deploy_sql`; specs differ for `single-service` and `two-service`.
- `resolve_role_prompt(manifest, role, manifest_dir=None, profile_name=None, extra_vars=None) -> str` accepts `director` or `worker:<name>`. It resolves built-in/file content and interpolates runtime variables, prompt variables, then `extra_vars` (last wins). See [prompt configuration](../agents-and-prompts.md).

## Protocol modules

Additional extension contracts are available from `glovebox.protocols`: `EngineAdapter`, `ToolInvocation`, `ToolResult`, `GovernedTool`, `ToolRegistry`, `UpstreamSnapshotCollector`, `SnapshotArtifact`, `AgentOrchestrator`, `DelegationRequest`, `DelegationResult`, `Verifier`, `DataSeeder`, `ClockController`, and guardrail protocols. Several have no production provider implementation in this scaffold; implement them in the trusted host integration rather than assuming a live backend is included.
