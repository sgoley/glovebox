---
name: glovebox-deploy
description: Use this skill whenever a platform or data engineer needs to deploy, select, or threat-model a Glovebox topology across DuckDB, Snowflake SPCS, S3 and Iceberg, BigQuery, or Databricks Unity Catalog, or wire CI/orchestrator bundle release gates. Trigger on sandbox infrastructure, IAM boundaries, image publishing, Cosign/SBOM supply chain, network egress, warehouse cost caps, TTL, or orphan cleanup—even when the request is framed as “just wire up a preview environment.”
---

# Deploy Glovebox with containment

Choose the narrowest topology that provides the required engine fidelity. Read [topologies.md](references/topologies.md) for per-platform boundaries and preflight probes.

## Establish the deployment boundary

1. Start with `network: none`, no credentials in the sandbox, immutable `baseline`, inaccessible `forbidden`, and one run-owned write namespace.
2. Keep provisioning, credential brokering, snapshot collection, teardown, and sweeping in the trusted harness. Use `glovebox launch` (`SandboxLauncher`) to run isolated containers (`docker`, `podman`, or `apple-container`) over the `HostBrokerBridge` Unix domain socket (`/run/glovebox/broker.sock`) instead of mounting cloud credentials or `DOCKER_HOST`.
3. Set explicit resource ceilings, `ttlMinutes`, namespace prefix, and an orphan sweeper (`glovebox sweep --execute --host-executor`). Put cleanup in the control plane so it still runs after a crashed container.
4. Keep `--host-executor` (`GLOVEBOX_HOST_EXECUTOR=1`) strictly on the trusted host; Glovebox refuses it whenever `GLOVEBOX_IN_SANDBOX=1` is detected.

## Select a topology and live executor

- **Local DuckDB 2.0:** fast, hermetic, offline development and reproducible tests (`up`, `reset`, `down`, `launch`, `seed`).
- **Snowflake SPCS + `SnowflakeExecutor`:** in-account execution with `spcs render` (`two-service` recommended, Cortex inference, zero egress) and live `SnowflakeExecutor` (`provision_clone`, `execute_readonly`, `hold_ttl`, `teardown`, `sweep_orphans`, `reconcile_jobs` via `QUERY_TAG`), plus `SnowflakeConformanceSubstrate` for TCK validation.
- **S3 + Iceberg + DuckDB / AgentCore:** `S3IcebergConformanceSubstrate` enforces `baseline/`, `forbidden/`, and `_sandbox_<run_id>/` SQL and prefix boundaries using DuckDB `httpfs`/`iceberg` or a local warehouse; production AgentCore/ECS IAM and task wiring remain deployment-owned.
- **Google BigQuery (`BigQueryExecutor`):** atomic `_sandbox_<run_id>` dataset families, `maxBytesBilled` + cumulative `maxTotalBytesBilled` caps, `INFORMATION_SCHEMA.JOBS` reconciliation, and `BigQueryConformanceSubstrate`.
- **Databricks Unity Catalog (`DatabricksExecutor`):** live schema `SHALLOW CLONE` provisioning with `DBPROPERTIES` TTL/hold tags, `sqlglot`-checked `execute_readonly`, `sweep_orphans`, and `DatabricksConformanceSubstrate`.

## Release gating, shims, and supply chain

- **GitHub Actions:** use `.github/actions/verify-bundle` (inputs: `bundle-path`, `audit-log-path`, `signing-key`, `require-audit-chain`, `require-runtime-attestation`, `required-image-digest`, `max-snapshot-age-seconds`, `post-pr-comment`) or `glovebox verify-bundle` + `glovebox inspect --format markdown` to fail closed before merge/deploy.
- **Orchestrator shims:** wire production gates without custom boilerplate using `verify_bundle_for_airflow` / `make_airflow_bundle_gate` (`glovebox.shims.airflow`), `verify_bundle_for_dagster` / `to_dagster_asset_check_result` (`glovebox.shims.dagster`), or `verify_bundle_for_prefect` / `make_prefect_bundle_gate` (`glovebox.shims.prefect`).
- **Supply chain:** container images in `.github/workflows/images.yml` are signed with keyless Cosign OIDC and emit build-provenance + SBOM attestations (pin digests in `required-image-digest`); Python releases publish via PyPI Trusted Publishing on `v*` tags (`.github/workflows/release.yml`).

## Apply and verify

For SPCS, mirror the image, render with `glovebox spcs render`, review the service specs and SQL, upload rendered specs, then apply the reviewed `deploy.sql`.

For any cloud profile, prove the baseline is read-only, the forbidden canary is inaccessible, writes cannot escape the run namespace, cost and statement limits are enforced, and the teardown/sweep can reclaim only owned resources. Record whether each check ran against a live substrate or only in configuration/dry-run mode.
