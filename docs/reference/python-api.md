# Python API and protocols

Glovebox targets Python 3.12+. The package root, `glovebox`, re-exports the stable scaffold types listed below. The modules under `glovebox.protocols` define interfaces for a host executor; an abstract protocol or adapter plan does not mean a concrete cloud runtime is bundled.

## Package entry points

```python
from pathlib import Path

from glovebox import get_engine_adapter, load_manifest, resolve_role_prompt

manifest = load_manifest(Path("glovebox.yaml"))
profile = manifest.profiles[manifest.default_profile or next(iter(manifest.profiles))]
adapter = get_engine_adapter(profile, Path(".glovebox/state"))
prompt = resolve_role_prompt(manifest, "director", manifest_dir=Path.cwd())
```

Root-level functions:

| Name | Contract |
| --- | --- |
| `load_manifest(path)` | Resolve local `extends` files, validate the JSON Schema, then return a `GloveboxManifest`; raises `ValueError` for validation problems and filesystem errors for unreadable paths. |
| `validate_manifest_dict(data)` | Return stable human-readable JSON Schema validation errors for a dictionary. It validates schema constraints; `load_manifest` also applies typed Pydantic validation. |
| `get_engine_adapter(profile, state_dir=None, run_id=None)` | Return a DuckDB adapter or dry-run cloud adapter for DuckDB, BigQuery, Snowflake, or Databricks. DuckDB defaults to `.glovebox/state`; cloud adapters require a valid run namespace and TTL. Unsupported engine names raise `KeyError`. |
| `resolve_role_prompt(manifest, role, manifest_dir=None, profile_name=None, extra_vars=None)` | Resolve built-in/file/inline prompt content and interpolate role variables. `extra_vars` override prompt variables. |
| `render_spcs_bundle(manifest, profile_name, image_ref=None)` | Return `SpcsRenderBundle(topology, specs, deploy_sql)` for a Snowflake profile; this renders files/SQL but applies no resources. |

## Exported model and runtime types

The package root exports these configuration models: `GloveboxManifest`, `Profile` is available from `glovebox.manifest`, and `RuntimeConfig`, `TimeConfig`, and other internal field models also live in that module. Root exports include `AgentsConfig`, `AgentBudgetsConfig`, `DirectorAgentConfig`, `WorkerAgentConfig`, `PromptConfig`, `ProjectionConfig`, `ToolPolicy`, `UpstreamSnapshot`, `OrphanSweepPolicy`, and `SpcsConfig`. They are Pydantic models that reject undeclared fields and accept YAML aliases such as `specVersion`, `allowedTools`, and `maxBytesBilled`.

Runtime symbols exported from the package root:

- **Adapters:** `DuckDBEngineAdapter`, `BigQueryEngineAdapter`, `SnowflakeEngineAdapter`, `DatabricksEngineAdapter`, `AdapterNotBoundError`, `PRIMARY_ENGINE_ADAPTERS`, `get_engine_adapter`.
- **Governed tools and policy:** `GovernedTool`, `ToolInvocation`, `ToolResult`, `ToolRegistry`, `ToolPolicyViolationError`.
- **Agent interfaces:** `AgentOrchestrator`, `RolePromptResolver`, `DelegationRequest`, `DelegationResult`.
- **Prompt support:** `BUILTIN_PROMPTS`, `resolve_role_prompt`.
- **Boundary and output handling:** `DataEnvelope`, `OutputSpiller`.
- **Evidence:** `ExecutionReceipt`, `ChangeBundle`, `GateVerdict`, `ReceiptGate`.
- **Graphs:** `AssetNode`, `AssetGraph`, `IntentNode`, `FactNode`, `IntentGraph`, `CoverageLedger`, `WorkerIntentProjection`, `build_worker_projection`.
- **Circuit breakers and budgets:** `FailLoopGuard`, `FailLoopError`, `AntiPollGuard`, `AntiPollError`, `BudgetTracker`, `BudgetExceededError`.
- **SPCS:** `SpcsConfig`, `SpcsRenderBundle`, `render_spcs_bundle`.
- **Package metadata:** `__version__`.

The complete root `__all__` is implemented in `src/glovebox/__init__.py`; supporting field models such as `Profile`, `TimeConfig`, `VerificationGate`, and `Limits` can be imported from `glovebox.manifest`.

## Engine adapter contract

`glovebox.protocols.EngineAdapter` is an abstract base class. Implementations provide:

```python
provision() -> EngineState
checkpoint(name: str) -> CheckpointRef
restore(name: str) -> EngineState
reset() -> EngineState
teardown() -> None
sweep_orphans(prefix: str, max_age_minutes: int) -> list[str]
execute_readonly(sql: str) -> list[dict[str, Any]]
status() -> EngineState
```

`EngineState` records `engine`, `mode`, `ready`, `location`, and metadata. `CheckpointRef` records `name`, `path`, and creation time. The local DuckDB implementation applies memory/thread settings, creates a read-only baseline file, copies it to the active database, and stores checkpoints as database-file copies. Cloud adapters share profile/namespace validation and deterministic `plan_provision`, `plan_teardown`, and `plan_orphan_sweep` methods; live lifecycle calls raise `AdapterNotBoundError`.

## Protocol contracts

Import ABCs and protocol types from `glovebox.protocols`:

| Contract | Key methods/data |
| --- | --- |
| `ClockController` | `current_time()`, `freeze(at)`, `advance_to_tick(tick_id, at)`, `env_vars()`, `sql_overrides()`. |
| `DataSeeder` / `Sanitizer` | `seed(engine) -> SeedReport`; `transform(value, action, params)`. `PiiTransform` enumerates the six supported transforms. |
| `UpstreamSnapshotCollector` | `collect(config)`, `redact(payload, fields)`, `write_readonly_cache(artifacts, destination)`. `SnapshotArtifact` includes source, path, collection time, and metadata. |
| `PolicyEnforcer` / `CostGuard` / `SecretBroker` | Authorize and audit queries, check cost, or resolve a credential reference outside the sandbox. |
| `GovernedTool` / `ToolRegistry` | Register tools and enforce the manifest allowlist and raw-SQL policy before dispatch; write JSONL audit records and apply output framing/spilling. |
| `Verifier` | `verify(gate, engine) -> VerificationResult`; statuses are passed, failed, skipped, or error. |
| `AgentOrchestrator` | Resolve a role prompt and dispatch a `DelegationRequest` to return a structured `DelegationResult`. |
| `OrchestratorShim`, `StorageShim`, `HttpReplayShim` | `prepare(state_dir)`, `env_vars()`, and `teardown()` lifecycle contracts for dependency shims. |

These interfaces do not include production implementations for cloud credential brokering, snapshot collection, seeding, verification, or model execution. They are extension points for the trusted host application.

## Evidence and reusable primitives

`ExecutionReceipt` stores a receipt ID, invocation ID, tool/gate names, status, target assets, summary, artifact paths, metrics, UTC timestamp, and a SHA-256 fingerprint. `write()` and `load()` serialize JSON, `valid_fingerprint()` checks integrity, and `ReceiptGate.prove_completion(required_gates, receipts)` reports missing, failed, or tampered evidence. The hash detects record changes; it is not a digital signature.

`DataEnvelope.wrap(text)` neutralizes embedded marker text and adds per-message random nonce delimiters. `OutputSpiller.spill(text)` returns `None` below its byte threshold or writes the payload and returns digest/path/preview metadata when it exceeds the configured size.

`AssetGraph` stores asset lineage. `IntentGraph` stores goals, intents, facts, and receipt anchors. `CoverageLedger.compute(modified_asset_ids)` reports impacted, covered, and uncovered assets. `build_worker_projection(...)` constructs a bounded lineage/fact/snapshot projection. `BudgetTracker`, `FailLoopGuard`, and `AntiPollGuard` expose accounting and repeated-failure/status guards for an orchestrator to apply.

## Current implementation boundary

DuckDB is the concrete local adapter. BigQuery, Snowflake, and Databricks adapters are plan-only; their live methods require a host-bound executor. The manifest schema accepts `postgres`, `iceberg`, and `custom` profile engines too, but `get_engine_adapter` does not implement them. `seed` and `verify` CLI handlers are placeholders. The protocols are integration seams, not turnkey service implementations.
