---
name: glovebox-usage
description: Use this skill whenever an engineer or coding agent needs to add Glovebox to a data repository, compose `glovebox.yaml` overlays, validate or inspect a manifest, launch hardened sandboxes, seed PII-safe fixtures, run verification or bundle release gates, or reason about pins, lock checks, holds, sweeps, sessions, and dbt slim runs. Apply it even when the request says only “sandbox this pipeline” or “make a safe preview environment.”
---

# Use Glovebox in a downstream repository

Help the user instantiate and operate Glovebox cleanly and honestly. Read [manifest-patterns.md](references/manifest-patterns.md) when composing overlays or setting lifecycle fields.

## Start from the downstream repository

1. Read the repository's existing pipeline layout and determine whether it needs local hermetic execution, a cloud-shaped profile (`bigquery`, `snowflake`, `databricks`), or both.
2. Use the published OCI image closest to its adapter, such as `ghcr.io/<owner>/glovebox:dbt-bigquery`; add only project dependencies and project files in a downstream Dockerfile. Keep credentials out of the image, manifest, and workspace.
3. Create `glovebox.yaml` with `specVersion: v1alpha1`, a stable project name, a local profile, and policy overlays. Use `extends` for shared manifests. Paths are relative to the manifest that declares them; overlays merge left to right, nested objects merge recursively, and lists replace earlier lists.
4. Validate and plan before executing:

   ```bash
   uv run glovebox validate glovebox.yaml
   uv run glovebox info glovebox.yaml
   uv run glovebox plan glovebox.yaml --profile local
   ```

## Launch, seed, run, and verify

- **Hardened container launch:** `uv run glovebox launch glovebox.yaml --profile local --workspace . --fixtures ./fixtures --state-dir ./.glovebox/state` (preview with `--dry-run`). Automatically selects `docker`, `podman`, or `apple-container` (`--runtime`), enforces `--network none`, `--read-only`, `--cap-drop ALL`, fail-closed env validation, and bridges `HostBroker` over `/run/glovebox/broker.sock`.
- **Local DuckDB lifecycle:** `uv run glovebox up glovebox.yaml --profile local`, `reset`, and `down`. For cloud profiles, pass `--host-executor` (or `GLOVEBOX_HOST_EXECUTOR=1`) only on the trusted host; it is refused inside containers.
- **PII-safe fixture seeding:** `uv run glovebox seed --source-duckdb ... | --source-dir ... --out-dir ./fixtures/seeded --tables t1,t2 [--pii-rules ...] [--foreign-keys ...] [--sample-rows 1000]` materializes deterministic HMAC-SHA256 sanitized, read-only (`0o444`) Parquet files with `snapshot-attestation.json`.
- **Agent execution:** `uv run glovebox run glovebox.yaml --goal "..." --driver subprocess|claude|openai|gemini|litellm|openai-compatible [--driver-model ...] [--driver-base-url ...] [--driver-api-key-env ...]` runs the Director + Worker loop against `HostBroker` (or `--dry-run` to inspect wiring).
- **Verification and release gating:**
  - `uv run glovebox verify glovebox.yaml --profile local --sign-key-env GLOVEBOX_SIGNING_KEY` runs declared gates and emits `receipts/bundle.json`.
  - `uv run glovebox verify-bundle --bundle .glovebox/artifacts/receipts/bundle.json --audit-log .glovebox/artifacts/tool-audit.jsonl --require-audit-chain` fails closed (`exit 1`) on missing signatures, tampered receipts, broken audit chains, stale snapshots, or mismatched Git/image bindings.
  - `uv run glovebox inspect --bundle ... --audit-log ... --format text|markdown|json` summarizes bundle status, tool usage, delegations, costs, and diffs.

Never claim a passing verification result from manifest validation or a `--dry-run` plan; report the exact commands executed and their exit status.

## Configure intent, time, and evidence

Use one immutable pin `T` across source, production manifest, and warehouse state when comparing a candidate. Populate `pin.gitCommitSha` and/or `pin.gitTreeSha`, manifest identity fields, and `pin.timeTravelAt` as available. A profile's `timeTravelAt` can override the global timestamp. Use a Git tree digest to identify source content when merge commits may differ.

For dbt, set `transform.stateSnapshotId` and keep `defer: true`, `favorState: true`, and the default `selection: state:modified+` when state is valid.

## Operational subcommands

- `glovebox lock-check [manifest] [--repo-dir DIR] [--base-ref REF] [--mode strict|warn]` — check dependency lockfile drift.
- `glovebox sweep [manifest] --profile PROFILE [--prefix P] [--max-age-minutes N] [--execute] [--host-executor]` — plan or delete expired unheld sandboxes.
- `glovebox hold [manifest] --profile PROFILE --run-id RUN_ID --retain-hours N [--host-executor]` — extend TTL retention for PR review.
- `glovebox session {init,handoff,check} ...` — manage sequential workspace patches, `handoff.md`, and `sandbox-check.json`.
- `glovebox snapshot pull [manifest] [--id ID] [--out-dir DIR]` — collect configured read-only upstream snapshots.

When the request concerns cloud infrastructure, SPCS, or CI/orchestrator gating, hand off to `glovebox-deploy`; for Director/Worker policy or acceptance checks, hand off to `glovebox-steer` or `glovebox-eval`.
