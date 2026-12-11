---
name: glovebox-deploy
description: Use this skill whenever a platform or data engineer needs to deploy, select, or threat-model a Glovebox topology across DuckDB, Snowflake SPCS, S3 and Iceberg, BigQuery, or Databricks Unity Catalog. Trigger on sandbox infrastructure, IAM boundaries, image publishing, network egress, warehouse cost caps, TTL, or orphan cleanup—even when the request is framed as “just wire up a preview environment.”
---

# Deploy Glovebox with containment

Choose the narrowest topology that provides the required engine fidelity. Read [topologies.md](references/topologies.md) for per-platform boundaries and preflight probes.

## Establish the deployment boundary

1. Start with `network: none`, no credentials in the sandbox, immutable `baseline`, inaccessible `forbidden`, and one run-owned write namespace.
2. Keep provisioning, credential brokering, snapshot collection, teardown, and sweeping in the trusted harness. Give an agent only typed governed tools, scoped reads, and writes inside its ephemeral namespace.
3. Set explicit resource ceilings, `ttlMinutes`, namespace prefix, and an orphan sweeper. Put cleanup in the control plane so it still runs after a crashed container.
4. Validate the profile and render deployment inputs. Review every generated privilege and namespace before applying it. Glovebox's public spec is abstract: current README identifies local DuckDB as executable and cloud executors as roadmap. Treat a rendered SPCS bundle or conformance topology as infrastructure input, not proof that a live adapter is complete.

## Select a topology

- Choose **Local DuckDB 2.0** for fast, hermetic, offline development and reproducible tests.
- Choose **Snowflake SPCS** for in-account execution. Prefer `two-service` and Cortex with zero internet egress; use `single-service` only with a narrowly scoped role and supervised runs.
- Choose **S3 + Iceberg + DuckDB / AgentCore** when object-store and Iceberg behavior are the fidelity requirement. Isolate prefixes and add an explicit deny on `forbidden/`.
- Choose **BigQuery** when dataset and query semantics matter. Keep namespace families atomic and cap billed bytes.
- Choose **Databricks Unity Catalog** when UC/Delta/Iceberg semantics matter. Keep baseline and sandbox schemas separate and use `SHALLOW CLONE` where supported by the table format.

## Apply and verify

For SPCS, mirror the image, render with `glovebox spcs render`, review the service specs and SQL, upload rendered specs, then apply the reviewed `deploy.sql`. The SPCS mirror script's `--dry-run` previews pull/tag/push operations; it does not deploy a service.

For any cloud-shaped profile, prove the baseline is read-only, the forbidden canary is inaccessible, writes cannot escape the run namespace, cost and statement limits are enforced, and the teardown/sweep can reclaim only owned resources. Record whether each check was executed against a live substrate or only inspected in configuration. Do not claim cloud lifecycle support from a valid manifest or a dry-run plan.
