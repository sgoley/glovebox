![Glovebox data engineering sandbox](assets/hero.jpg){ width="100%" }

# A sandbox for work that has state

**Glovebox is an open, composable definition for data-engineering sandboxes.** It brings state carve-outs, logical time, representative data, governed tools, and evidence into one contract for people, CI, and coding agents.

## Why data engineering breaks code sandboxes

Most code sandboxes can treat the Git checkout as the whole world. A data pipeline cannot. Its behavior also depends on mutable warehouse state, upstream run history, incremental inputs, credentials, and the clock. Giving an agent a repository and a database URL does not make those dependencies safe or repeatable.

Glovebox takes its name from the sealed chamber used to handle hazardous material. Agents work through fixed, audited “sleeves”: typed tools, bounded snapshots, scoped files, and ephemeral state. Credentials and deterministic control-plane actions stay with a trusted harness.

## What the contract covers

<div class="grid cards" markdown>

-   :material-layers-triple:{ .lg .middle } **Composable runtime**

    Slim OCI layers, consistent mounts, and small orchestrator shims let a project add only the tooling it needs.

-   :material-database-lock:{ .lg .middle } **Isolated state**

    A common lifecycle describes hermetic local files and ephemeral cloud namespaces, with explicit reset and cleanup boundaries.

-   :material-clock-check:{ .lg .middle } **Replayable data**

    Frozen logical time, ordered ticks, sanitized fixtures, and read-only upstream snapshots make pipeline behavior inspectable.

-   :material-shield-check:{ .lg .middle } **Governed execution**

    Tool allowlists, resource limits, code-owned data envelopes, and receipt-backed gates constrain what a run can do and claim.

</div>

## Choose a starting point

| Start here | You will learn |
| --- | --- |
| [Quickstart](quickstart.md) | Validate a manifest, inspect the lifecycle plan, and run the local DuckDB lifecycle. |
| [Architecture](architecture.md) | Understand the eight layers and the trust boundaries between harness, tools, and sandbox. |
| [Deployments](deployments/index.md) | Compare local DuckDB and cloud reference architectures. |
| [API reference](reference/python-api.md) | Find the public Python contracts and the actual implementation status. |

## Project status: a four-phase arc

Glovebox is currently a **`v1alpha1` abstract scaffold**, not a finished cloud control plane. Manifest parsing and inheritance, validation and planning, the hardened DuckDB adapter, several policy and evidence primitives, SPCS rendering, and the container self-test are implemented. BigQuery, Snowflake, and Databricks adapters currently produce dry-run lifecycle plans; live cloud brokers, collectors, data extraction, and end-to-end agent execution remain future work.

1. **Phase 1 — Abstract spec and core scaffold (current):** schemas, contracts, local DuckDB, prompt resolution, runtime guard primitives, image targets, and SPCS bundle rendering.
2. **Phase 2 — Cloud brokers and snapshots:** live cloud carve-outs, credential brokering, redaction, and snapshot collection.
3. **Phase 3 — Data extraction and replay:** Arrow/Parquet carve-out extraction, PII transforms, multi-tick execution, and data-aware gates.
4. **Phase 4 — Governed control-plane API:** a portable MCP or REST surface, complete typed tools, signed evidence, and run bundles.

The [conformance suite](conformance.md) is the project's acceptance contract: it exercises the local boundary and documents how cloud substrates should be bootstrapped and reconciled.

!!! info "A contract with explicit seams"
    The pages distinguish implemented behavior from proposed deployment patterns. A manifest may describe a cloud profile before a live executor exists; `glovebox plan` shows the intended lifecycle without creating cloud resources.
