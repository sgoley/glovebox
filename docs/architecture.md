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
3. **Data seeding and PII policy (`data`).** Schema sources and seeding strategy describe how a run gets usable inputs. PII rules express redaction or transformation requirements before data enters the sandbox. Snapshot collectors support bounded host-side collection and redaction; full warehouse extraction remains specific to the deployment and its adapter.
4. **Logical clock and replay (`time`).** `asOf`, `timezone`, and ordered `ticks` make wall-clock assumptions explicit and provide stable input boundaries for incremental work.
5. **Orchestrator and dependency shims (`shims`).** The spec names lightweight Airflow, Dagster, and Prefect seams, local or ephemeral storage, and HTTP replay. The current classes are integration skeletons rather than full production orchestrators.
6. **Security, credentials, tools, and cost (`toolPolicy`, `upstreamSnapshots`, profile limits).** The contract separates harness-owned actions from typed agent tools, keeps snapshots read-only, and expresses network, auth, query, and output limits.
7. **Verification, receipts, and data contracts (`verify`).** Declarative gates describe style, tests, idempotency, data/schema diffs, and cost checks. Fingerprinted receipts can anchor a completion decision to evidence.
8. **Checkpointing, coverage, and agents (`agents`).** Engine protocols define checkpoints; separate asset and run-intent graphs identify the affected surface and evidence; a Director and bounded Workers decompose and review work.

## Modular settlement mental model

| Layer | Glovebox boundary | Settlement role |
| --- | --- | --- |
| Execution | Ephemeral carve-out | Run project tools against isolated, short-lived state. |
| RPC | `HostBroker` and `glovebox mcp` | Expose manifest-approved host operations through a governed interface. |
| Oracles | Freshness-attested `upstreamSnapshots` | Supply bounded read-only context with verifiable age and artifact digests. |
| Data Availability | Hash-chained `tool-audit.jsonl` → `audit_chain_root` | Commit the audit history into signed release evidence. |
| Bridge Airlock | `verify_patch_scope` | Block patches outside writable scope or into protected control-plane paths. |
| Settlement | `verify_bundle` | Check signatures, gates, Git binding, audit commitment, snapshot freshness, and patch scope before release. |

## Runtime defenses

### Governed tools and policy enforcement

`toolPolicy` is the authority for agent tool access. In the default `governed-tools-only` mode, `allowRawSql` and `allowLiveUpstreamApis` are false. The Python `ToolRegistry` checks that an invocation is listed in `allowedAgentTools`, rejects an attached SQL string when raw SQL is disabled, dispatches only registered tools, and writes JSONL audit records to `auditLogPath` (default `/artifacts/tool-audit.jsonl`). The registry does not itself implement the warehouse broker or prevent arbitrary code from using a credential that was wrongly placed in its environment; deployment identity and network boundaries still matter.

Provisioning, snapshot collection, guardrail application, teardown, and orphan sweeping are harness-owned actions. Agents receive narrowly typed operations such as `run_transform`, `run_tests`, `diff_schema`, `diff_data`, `preview_sample`, `checkpoint_save`, or `checkpoint_restore`, subject to the policy and role allowlists.

### Pre-launch read-only snapshots

`upstreamSnapshots` describes bounded artifacts such as scheduler runs, dbt artifacts, warehouse metadata, or catalog lineage. It includes a `mountPath`, redaction fields, optional lookback/item limits, and a fixed `readOnly: true`. Collectors for Airflow 3, Dagster, and dbt artifacts can gather and redact those facts before launch, then mount them below `/fixtures/snapshots/`. `inspect_upstream_snapshot` is a governed read path, not a live scheduler connection. `DbtHostHandler` supplies a host-mediated dbt execution seam, and `HostBroker` exposes approved operations through the MCP server.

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

Receipts and change bundles can be signed with HMAC-SHA256, and `verify_bundle` checks signatures, receipt fingerprints, Git binding, required gates, and optional runtime attestation policy. A bundle's `runtime_attestation` is part of the signed payload; it can record the outer sandbox name and version, OCI image digest, Python/platform facts, and self-test results. Release automation can reject evidence when the outer sandbox is below `min_outer_sandbox_version`, the image digest differs from `required_image_digest`, or any `required_selftest_checks` value is missing or false. Keep the signing key in the trusted host environment and outside the sandbox; signatures establish integrity relative to that key, not the identity of the machine that ran a tool.

### Fail-closed startup self-test

`glovebox selftest` opens in-memory DuckDB with external access, known extension loading, and autoinstall disabled, and configuration locked. It confirms all four values and that the lock prevents changing external access. It also checks for a fixed set of cloud/scheduler credential environment variables. `--require-clean-home` checks for common host credential files under the current home; it is enabled in sandbox containers and can also be requested with `GLOVEBOX_SELFTEST_CLEAN_HOME=1`. `--require-non-root` and `--require-ro-fixtures` add the container identity and fixtures checks; equivalent environment switches are `GLOVEBOX_SELFTEST_NON_ROOT=1` and `GLOVEBOX_REQUIRE_RO_FIXTURES=1`. The CLI returns nonzero if any enabled check fails. The OCI entrypoint runs the self-test before the workload and is configured to fail closed.

The active boundary checks extend that startup gate: `--require-no-network` probes DNS resolution and outbound egress and fails if either succeeds, while `--require-hardened-proc` reads `/proc/self/status` and requires `NoNewPrivs` with no effective capabilities. The credential checks also cover SSH private keys and `SSH_AUTH_SOCK`, so an untrusted workload cannot inherit host SSH authority through files or agent forwarding.

### Runtime honeytoken tripwires and automated kill switch

`toolPolicy.tripwires` declares honeytoken strings and forbidden patterns that no legitimate workload should send or receive. `TripwireGuard` evaluates governed tool arguments and outputs against those declarations and raises `TripwireTriggeredError` on an aborting match. The trusted broker treats that exception as a kill-switch event: it locks the guard against further tool calls, writes a signed `security-tripwire` receipt, invokes its tripwire callback, and tears down the sandbox when `teardownOnTrigger` is enabled. Honeytokens are a detection control, not a substitute for least privilege; the outer runtime should still prevent access to real credentials.

## Outer sandbox runtimes and isolation modes

Glovebox hardens its process and tool boundary, but the outer runtime controls which host files, credentials, processes, and network paths are exposed. Choose a runtime based on the required boundary and data-transfer model. These are integration patterns rather than built-in Glovebox runtime adapters.

| Runtime | Isolation and credential path | Good fit and limits |
| --- | --- | --- |
| Plain Docker with `--network none` | Runs the full agent process in a container with network access disabled. Only explicitly mounted files and passed environment variables cross the boundary. | Simple local isolation. A writable host bind mount still lets the agent change those host files. |
| Docker Sandboxes (`sbx`) | Runs the agent in a managed sandbox. Its proxy can keep a provider credential on the host and substitute a configured placeholder such as `sk-ant-oat01-{rand}` for requests to an approved host; this matches Glovebox's `auth: proxy-injected` model. | Useful when model access is needed without copying the real provider token into the sandbox. The proxy's host and secret rules still define the allowed path. |
| NVIDIA OpenShell | A gateway applies filesystem, process, network, and inference policy and mediates provider access. For remote sandboxes, transfer project inputs and outputs explicitly rather than relying on live host mounts. | Useful when policy enforcement and a managed local or remote sandbox are needed. Review the effective gateway policy and transfer boundaries. |
| AWS Bedrock AgentCore | AgentCore Runtime gives each microVM session its own execution environment. Use the runtime's session identity and service permissions for model and tool access. | Useful for managed, session-scoped execution. The application still needs to bind session identifiers to users and manage data persistence. |
| Snowflake SPCS with a two-service split | Place the untrusted agent in one service and trusted host broker or adapter in a second service. Connect only through declared service endpoints and grants; keep warehouse credentials and privileged operations in the broker service. | Useful when data and execution live in Snowflake. Service networking and endpoint grants must be scoped to the intended calls. |
| Hardware micro-VMs (HP Wolf for AI, Firecracker, Kata) | A hardware- or hypervisor-enforced micro-VM carries the untrusted workload. Glovebox supplies the data-plane control plane inside or alongside the micro-VM, while credentials and privileged lifecycle operations stay in the trusted host broker or proxy. | Stronger isolation than a shared-kernel container. Device passthrough, image patching, network mediation, and snapshot semantics remain runtime-specific and must be attested. |
| Tool-only micro-VMs such as Gondolin | The host agent delegates selected commands to a micro-VM, while the host process and extensions may remain outside it. Delegated subprocesses can inherit host environment variables, and extensions that do not delegate can escape the intended tool boundary. | Use environment scrubbing and route privileged operations through `glovebox mcp`; keep other host-side extensions and tools in the threat model. |

The [Pi containerization guide](https://docs.pi.dev/latest/containerization) describes these local isolation patterns, including the distinction between whole-process and tool-only isolation. Docker Sandboxes' placeholder substitution, OpenShell policy gateways, AgentCore session isolation, and SPCS service networking are documented by [Docker](https://docs.docker.com/ai/sandboxes/), [NVIDIA](https://docs.nvidia.com/openshell/latest/how-it-works/policies/overview), [AWS](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html), and [Snowflake](https://docs.snowflake.com/en/developer-guide/snowpark-container-services/service-network-communications).

### Boundary patch hygiene

The OCI image workflow rebuilds every image on a weekly schedule so upstream operating-system and Python security patches are picked up even when Glovebox source code does not change. Each published image is scanned with Trivy for CRITICAL vulnerabilities; the upstream scan is advisory so a newly published distribution vulnerability does not break every image publish before a fixed base image exists, while private operators can make the same scan blocking.

Image patching does not cover bugs in the outer sandbox boundary itself. For vulnerabilities such as Docker Sandboxes CVE-2026-103916, release gates should enforce signed runtime attestation: `min_outer_sandbox_version` rejects evidence produced by an unpatched sandbox implementation, `required_image_digest` pins the expected image, and `required_selftest_checks` fails closed when network, credential, or proc-hardening evidence is missing.

### Live bind mounts or copy-in and patch export

A live read-write mount is convenient when the agent must edit a working tree directly, but every writable path is part of the agent's authority. In particular, exposing a repository's `.git/hooks/` or other host-managed files gives untrusted code a path to alter later host-side behavior. For higher-risk work, copy the input into an isolated workspace, run the agent there, then export and review `change.patch` before applying it to the host checkout. Mount fixtures read-only and use separate writable volumes for ephemeral state and artifacts.

### Container-local agent state

Use a dedicated named volume for agent settings, sessions, and sandbox-only credentials. Do not mount host `~/.claude`, `~/.codex`, `~/.pi/agent`, `~/.aws`, or `~/.config/gcloud` into an untrusted container. Do not run an interactive `/login` flow inside the sandbox: it can write a real provider credential into the container home. Configure a host-side proxy or broker when model access is required.

## Implementation boundary

The package includes a local DuckDB adapter, a live host-executor path for the BigQuery adapter, `HostBroker` and an MCP server for governed host tools, and `DbtHostHandler` for host-mediated dbt work. Airflow 3, Dagster, and dbt snapshot collectors are available for bounded upstream artifacts. Verification can produce signed HMAC receipts and bundles, and `verify_bundle` validates the bundle and its evidence. Cloud-specific provisioning remains dependent on the configured adapter and host credentials; keep those credentials in the trusted host or broker boundary.
