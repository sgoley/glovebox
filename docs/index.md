<div class="gbx-docs-hero">
  <img src="assets/hero.jpg" alt="A contained workspace for bounded, reproducible data work">
  <div class="gbx-docs-hero__caption"><strong>GLOVEBOX / DOCUMENTATION</strong><span>OPEN · COMPOSABLE · AUDITABLE</span></div>
</div>

# A sandbox for work that has state

Glovebox is an open, composable definition for data-engineering sandboxes. It brings state carve-outs, logical time, representative data, governed tools, and verifiable evidence into one contract for people, CI, and coding agents.

<div class="gbx-access-strip" aria-label="Documentation quick access">
  <a class="gbx-access-strip__card" href="quickstart/"><span class="gbx-access-strip__mark" aria-hidden="true">H</span><span><strong>For humans</strong><small>Start with the Quickstart and follow the runnable local path.</small></span></a>
  <a class="gbx-access-strip__card" href="llms.txt"><span class="gbx-access-strip__mark" aria-hidden="true">A</span><span><strong>For agents</strong><small>Read the <code>llms.txt</code> index or full <code>llms-full.txt</code> bundle.</small></span></a>
</div>

## Choose a starting point

<div class="grid cards" markdown>

-   **Quickstart**

    Validate a manifest, inspect the lifecycle plan, and run the local DuckDB lifecycle.

    [Start the Quickstart →](quickstart.md)

-   **BigQuery + dbt hybrid**

    Bind the optional trusted host executor, use governed dbt tools, and connect signed evidence to release gates.

    [BigQuery guide](deployments/bigquery.md) · [Release gating](deployments/release-gating.md)

-   **Snowflake SPCS**

    Render the service specification and SQL for a separated harness and sandbox topology.

    [Read the SPCS guide →](deployments/snowflake-spcs.md)

-   **Python API**

    Explore adapters, broker tools, collectors, receipts, and the public Python contracts.

    [Open the API reference →](reference/python-api.md)

-   **Agent context**

    Fetch the concise page index or a single file containing the complete documentation.

    <a href="llms.txt">llms.txt</a> · <a href="llms-full.txt">llms-full.txt</a>

</div>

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

## Project status: v0.3.1

`v0.3.1` adds an explicit trusted-host execution path for BigQuery and signed evidence verification. The implementation is useful today across local workflows and selected host integrations; cloud support remains specific to each adapter.

| Capability | v0.3.1 status |
| --- | --- |
| Local DuckDB lifecycle | <span class="gbx-status-live">Implemented</span> — isolated local state and lifecycle operations. |
| BigQuery host execution | <span class="gbx-status-live">Implemented</span> — opt-in `--host-executor`, `DbtHostHandler`, and governed host tools. |
| HostBroker and MCP server | <span class="gbx-status-live">Implemented</span> — host-owned broker tools with bounded access and audit records. |
| Snapshot collectors | <span class="gbx-status-live">Implemented</span> — Airflow 3, Dagster, and dbt artifact collectors. |
| Signed evidence | <span class="gbx-status-live">Implemented</span> — HMAC receipts when a signing key is configured, plus `verify_bundle` for fail-closed bundle checks. |
| Snowflake SPCS | <span class="gbx-status-live">Renderer</span> — service specifications and SQL/DDL output; no live executor. |
| Local conformance TCK | <span class="gbx-status-live">Implemented</span> — five-phase local suite for boundary and cleanup checks. |
| Snowflake and Databricks execution | <span class="gbx-status-planned">Planner only</span> — live host executors are not included. |
| Cloud TCK execution | <span class="gbx-status-planned">Not implemented</span> — the five-phase suite currently runs against the local substrate. |
{ .gbx-status-table }

## Read the architecture

Most code sandboxes can treat the Git checkout as the whole world. A data pipeline cannot: behavior also depends on mutable warehouse state, upstream run history, incremental inputs, credentials, and the clock. A repository and database URL alone do not make those dependencies safe or repeatable.

Glovebox models those dependencies as explicit boundaries. Agents use scoped tools, bounded snapshots, and ephemeral state while credentials and deterministic control-plane actions stay with a trusted host.

Start with the [architecture](architecture.md), compare [deployment patterns](deployments/index.md), or browse the [manifest](reference/manifest.md), [CLI](reference/cli.md), and [Python API](reference/python-api.md) references.

!!! info "Implementation status is adapter-specific"
    A manifest can describe a deployment pattern before a live executor exists. `glovebox plan` shows the intended lifecycle; only a bound host executor performs cloud operations. The guides distinguish available code from deployment steps that an operator still needs to provide.
