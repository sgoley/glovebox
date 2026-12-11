# Architecture

Glovebox defines eight connected layers around one rule: the agent is an untrusted workload inside a trusted, deterministic lifecycle. A manifest describes how the pieces should fit; adapters and harness integrations decide what is actually executable in a given deployment.

```mermaid
flowchart LR
  subgraph H[Trusted host harness]
    P[Resolve manifest and profile]
    S[Collect bounded snapshots]
    C[Provision, guard, sweep, teardown]
    G[Governed tool gateway]
    V[Verify and record receipts]
  end
  subgraph F[Read-only inputs]
    FX[/fixtures: seeds, schemas, snapshots/]
    BL[Protected verification baselines]
  end
  subgraph X[Sandbox boundary]
    W[/workspace: scoped code/]
    ST[/state: ephemeral engine state/]
    AR[/artifacts: audit and evidence/]
    AG[Agent and project tools]
  end
  subgraph B[Carve-out backend]
    DB[(Local DuckDB)]
    CW[(Cloud namespace or clone)]
  end
  P --> S --> FX
  P --> C --> DB
  C --> CW
  FX --> AG
  W --> AG
  AG --> G --> V
  G --> AR
  BL --> V
  DB --> AG
  CW --> G
  AG --> ST
  V --> AR
```

The container contract is stable across profiles: `/workspace` holds project code, `/fixtures` immutable inputs, `/state` disposable engine state, and `/artifacts` run evidence. Credentials and privileged lifecycle actions belong to the host-side integration, not the untrusted workspace.

## The eight layers

1. **Runtime and composable features (`runtime`).** A slim non-root OCI base carries the CLI and hardened local runtime. Optional dbt, adapter, linter, and orchestrator layers add tools without adding organization policy to the public base.
2. **State and engine virtualization (`profiles`).** A profile selects an engine, network posture, auth mode, namespace, TTL, and resource limits. `hermetic` is local and offline; `clone` describes isolated ephemeral cloud state; `hybrid` combines read-only upstream namespaces with an isolated write target.
3. **Data seeding and PII policy (`data`).** Schema sources and seeding strategy describe how a run gets usable inputs. PII rules express redaction or transformation requirements before data enters the sandbox. The schema expresses this contract; the full cloud extraction pipeline is roadmap work.
4. **Logical clock and replay (`time`).** `asOf`, `timezone`, and ordered `ticks` make wall-clock assumptions explicit and provide stable input boundaries for incremental work.
5. **Orchestrator and dependency shims (`shims`).** The spec names lightweight Airflow, Dagster, and Prefect seams, local or ephemeral storage, and HTTP replay. The current classes are integration skeletons rather than full production orchestrators.
6. **Security, credentials, tools, and cost (`toolPolicy`, `upstreamSnapshots`, profile limits).** The contract separates harness-owned actions from typed agent tools, keeps snapshots read-only, and expresses network, auth, query, and output limits.
7. **Verification, receipts, and data contracts (`verify`).** Declarative gates describe style, tests, idempotency, data/schema diffs, and cost checks. Fingerprinted receipts can anchor a completion decision to evidence.
8. **Checkpointing, coverage, and agents (`agents`).** Engine protocols define checkpoints; separate asset and run-intent graphs identify the affected surface and evidence; a Director and bounded Workers decompose and review work.

## Runtime defenses

### Governed tools and policy enforcement

`toolPolicy` is the authority for agent tool access. In the default `governed-tools-only` mode, `allowRawSql` and `allowLiveUpstreamApis` are false. The Python `ToolRegistry` checks that an invocation is listed in `allowedAgentTools`, rejects an attached SQL string when raw SQL is disabled, dispatches only registered tools, and writes JSONL audit records to `auditLogPath` (default `/artifacts/tool-audit.jsonl`). The registry does not itself implement the warehouse broker or prevent arbitrary code from using a credential that was wrongly placed in its environment; deployment identity and network boundaries still matter.

Provisioning, snapshot collection, guardrail application, teardown, and orphan sweeping are harness-owned actions. Agents receive narrowly typed operations such as `run_transform`, `run_tests`, `diff_schema`, `diff_data`, `preview_sample`, `checkpoint_save`, or `checkpoint_restore`, subject to the policy and role allowlists.

### Pre-launch read-only snapshots

`upstreamSnapshots` describes bounded artifacts such as scheduler runs, dbt artifacts, warehouse metadata, or catalog lineage. It includes a `mountPath`, redaction fields, optional lookback/item limits, and a fixed `readOnly: true`. The design is to collect and redact those facts before launch, then mount them below `/fixtures/snapshots/`. `inspect_upstream_snapshot` is a governed read path, not a live scheduler connection. Production collectors and host credential brokering are Phase 2 work.

### Code-owned data envelopes and spill files

Untrusted tool output should be marked by application code, never by prompt text. `DataEnvelope` generates a 128-bit random hexadecimal nonce, neutralizes occurrences of the marker stem in the payload, and wraps it using:

```text
[[GLOVEBOX_DATA nonce=<hex>]]
untrusted payload
[[END_GLOVEBOX_DATA nonce=<hex>]]
```

The `ToolRegistry` adds a `framed_output` metadata field when `untrustedBoundary` is on. `OutputSpiller` leaves strings at or below `spillMaxBytes` inline; a larger UTF-8 payload is written under `spillDir` using a digest-derived filename and replaced in the returned output by digest, preview head, path, and byte count. The default threshold is 32,768 bytes.

### Separate asset and intent graphs

`AssetGraph` stores asset nodes and upstream/downstream edges. `IntentGraph` stores run goals, work intents, facts, and receipt anchors. They answer different questions: the asset graph describes the program's lineage, while the intent graph records what this run learned and proved.

`CoverageLedger.compute(modified_asset_ids)` expands the changed assets downstream and compares that impacted set with assets supported by passed receipt anchors. `build_worker_projection(...)` gives a worker only the requested targets, bounded lineage, relevant facts, and capped snapshots. The resulting `WorkerIntentProjection` also reports how many facts or snapshots were omitted, making truncation visible.

### Budgets and behavioral circuit breakers

`BudgetTracker` accounts for total task token/turn use and per-intent use. `can_dispatch_worker` reserves configured wrap-up tokens and turns so delegation cannot consume the budget needed to report results; `check_intent_budget` raises `BudgetExceededError` when a task or intent limit is exceeded.

`FailLoopGuard` hashes the tool name, normalized arguments, and normalized error. Repeating the same failure reaches `failLoopThreshold` (default 3) and raises `FailLoopError`; a successful invocation resets the sequence. `AntiPollGuard` hashes successive status results and raises `AntiPollError` after the same result repeats to `antiPollThreshold` (default 5). These are reusable primitives and the surrounding host orchestration must call them at the appropriate boundaries.

### Fingerprinted receipts and completion gate

An `ExecutionReceipt` contains a receipt and invocation ID, tool and gate types, status, target assets, summary, artifact paths, metrics, timestamp, and SHA-256 fingerprint. Its fingerprint covers the serialized receipt fields. `ReceiptGate.prove_completion(required_gates, receipts)` checks for tampered receipts, missing gates, and gates without any passing receipt, then returns a `GateVerdict` with those details.

This is an integrity check over a receipt record, not a digital signature or proof that a trusted tool produced it. A deployment that needs authenticity must protect receipt storage and add a trusted signing or attestation mechanism.

### Fail-closed startup self-test

`glovebox selftest` opens in-memory DuckDB with external access, known extension loading, and autoinstall disabled, and configuration locked. It confirms all four values and that the lock prevents changing external access. It also checks for a fixed set of cloud/scheduler credential environment variables. `--require-non-root` and `--require-ro-fixtures` add the container identity and fixtures checks; equivalent environment switches are `GLOVEBOX_SELFTEST_NON_ROOT=1` and `GLOVEBOX_REQUIRE_RO_FIXTURES=1`. The CLI returns nonzero if any enabled check fails. The OCI entrypoint runs the self-test before the workload and is configured to fail closed.

## Implementation boundary

The Python package currently includes a working local DuckDB adapter and abstract protocols for the broader lifecycle. BigQuery, Snowflake, and Databricks primary adapters are dry-run planners; the deployment patterns in this guide explain how a trusted broker can implement the contract. `seed`, `verify`, live upstream snapshot collection, full multi-tick execution, and the agent control plane are not complete runtime features today.
