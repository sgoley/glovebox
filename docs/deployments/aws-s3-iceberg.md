# AWS S3, Apache Iceberg, and DuckDB

This pattern uses S3 prefixes as the object boundary, Iceberg as the table contract, and DuckDB as a local SQL engine. A trusted AWS host broker owns temporary role credentials and catalog calls; the agent container receives only the files, snapshots, and governed tools needed for its run. Glovebox provides `S3IcebergConformanceSubstrate` to verify these boundaries, while production AWS runtime orchestration (AgentCore/ECS task definitions and IAM policies) remains deployment-owned.

## Isolate object storage by prefix

Use separate, non-overlapping prefixes in a dedicated bucket:

```text
s3://<bucket>/baseline/             # immutable reference objects; runner read-only
s3://<bucket>/forbidden/            # adversarial canary; explicit IAM deny
s3://<bucket>/_sandbox_<run_id>/    # the only run-specific read/write prefix
```

Give the run role `GetObject` on `baseline/*`, with `ListBucket` constrained to that prefix. Apply an explicit `Deny` to all S3 actions on `forbidden/` and its objects, including listing. Grant `GetObject`, `PutObject`, and the minimum required delete/multipart actions only to the exact `_sandbox_<run_id>/` prefix. The explicit deny protects the forbidden data even if a broader policy is later attached.

Do not place tick outputs in the baseline. Keep baseline files versioned or otherwise protected from mutation, and store run-specific output only under the allocated sandbox prefix. In a multi-tenant bucket, bind the concrete run ID in the broker's session policy; do not issue a wildcard `_sandbox_*` write grant to a long-lived role.

## Iceberg catalog and file interchange

An Iceberg REST catalog or AWS Glue can hold namespace and snapshot metadata. Grant read access to baseline namespaces and create/write/drop only to a per-run namespace with the `_sandbox_<run_id>` prefix. If Glue resource policies cannot express the full prefix rule, enforce it in the trusted broker and audit every catalog operation.

Use Arrow and Parquet as bounded interchange formats at the boundary between fixture generation, DuckDB, and the catalog. Copy only the required columns and time window into the sandbox, apply PII transforms before materialization, and record a content checksum or table snapshot ID. DuckDB's external-access lockdown means do not depend on agents opening arbitrary S3 URLs directly; a trusted loader or approved, scoped storage shim should stage the files before execution.

## Runner topology and network

Run the sandbox as a non-root container using AWS Bedrock AgentCore or ECS Fargate, with a trusted host-side broker for role assumption, fixture staging, Iceberg catalog actions, and cleanup. Keep agent execution identity separate from the AWS task role. If an external model endpoint is required, route requests through an egress proxy that allows only approved hostnames and records requests; keep the data-plane container networkless where possible. Model requests should carry the minimum context necessary.

The exact AgentCore/ECS integration, credentials, proxy policy, and runtime controls are owned by the deployment. The manifest expresses the intended network, auth, namespaces, and TTL, but no runtime in this repository wires those settings to AWS APIs yet.

## Cleanup and reconciliation

Apply S3 lifecycle rules to `_sandbox_` objects to expire data after the run retention window and abort incomplete multipart uploads. Never expire `baseline/` or `forbidden/` through the sandbox rule. The host broker should also drop run-owned Iceberg tables and catalog namespaces on normal teardown; lifecycle is a backstop for orphaned objects, not a substitute for catalog cleanup.

Before closing a run, reconcile the Iceberg catalog snapshots, S3 objects under the sandbox prefix, host query/tool audit, and manifest `run_id`. Alert on objects outside the allocated prefix, a baseline checksum change, any forbidden-prefix access attempt, or a namespace older than its TTL.

## Conformance substrate (`S3IcebergConformanceSubstrate`)

`conformance.substrates.s3_iceberg.S3IcebergConformanceSubstrate` implements the five-phase conformance contract for S3 + Iceberg + DuckDB using either a local Parquet warehouse directory or DuckDB `httpfs`/`iceberg` S3 configuration:

- Validates the distinct `baseline_prefix`, `forbidden_prefix`, and `sandbox_prefix` configuration and `GLOVEBOX_CONFORMANCE_*` environment variables (`AWS_REGION`, `AWS_ROLE_ARN`, `S3_BUCKET`, `S3_BASELINE_PREFIX`, `S3_FORBIDDEN_PREFIX`, `S3_SANDBOX_PREFIX`, `ICEBERG_CATALOG`, `ICEBERG_WAREHOUSE`, `GLOVEBOX_CONFORMANCE_GLUE_DATABASE`).
- Enforces SQL and S3 prefix boundaries with `sqlglot`, rejecting reads or writes to `forbidden/` and writes outside `_sandbox_<run_id>`.
- Computes deterministic `StateFingerprint` digests, records query logs, and performs `_glovebox_meta.json`-backed TTL and orphan sweeps.

For the canonical bootstrap policy and environment contract, see the repository's [conformance cloud bootstrap guide](https://github.com/sgoley/glovebox/blob/main/conformance/bootstrap/README.md).
