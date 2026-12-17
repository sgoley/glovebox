# Release gating

Glovebox replaces persistent `beta` and `staging` warehouse environments with an **ephemeral sandbox → signed receipt → direct PR to `main`** workflow:

1. A pull request pins the proposed Git tree and the production baseline/manifest.
2. The trusted host provisions a short-lived warehouse carve-out, such as the BigQuery, Snowflake, or Databricks profiles.
3. dbt slim deferral and release checks run against that sandbox. The host signs every receipt and writes `receipts/bundle.json`.
4. CI (`glovebox verify-bundle` or `.github/actions/verify-bundle`) or an orchestrator shim verifies the bundle fail-closed before production mutation runs.
5. The PR merges directly to `main`; the ephemeral family is torn down or held briefly for review.

The sandbox proves behavior; the signed bundle proves *which code, baseline, and gates* produced that evidence.

## CLI verification and inspection

Verify a signed bundle fail-closed from any CI job or release step with `glovebox verify-bundle`:

```bash
export GLOVEBOX_SIGNING_KEY="..."
glovebox verify-bundle \
  --bundle .glovebox/artifacts/receipts/bundle.json \
  --audit-log .glovebox/artifacts/tool-audit.jsonl \
  --signing-key-env GLOVEBOX_SIGNING_KEY \
  --require-audit-chain \
  --require-runtime-attestation \
  --required-image-digest "sha256:..." \
  --max-snapshot-age 3600 \
  --expected-git-sha "$GITHUB_SHA" \
  --manifest glovebox.yaml \
  --markdown-out summary.md
```

Inspect a bundle and hash-chained `tool-audit.jsonl` (without failing on unsigned local runs, or while reporting signature/chain diagnostics, tool usage, worker delegations, costs, and prod diffs) with `glovebox inspect`:

```bash
glovebox inspect \
  --bundle .glovebox/artifacts/receipts/bundle.json \
  --audit-log .glovebox/artifacts/tool-audit.jsonl \
  --signing-key-env GLOVEBOX_SIGNING_KEY \
  --format markdown
```

## Reusable GitHub Action

Use `.github/actions/verify-bundle` in pull-request or release workflows to verify a `ChangeBundle` fail-closed and upsert a Markdown summary comment on the PR:

```yaml
jobs:
  verify-sandbox-bundle:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: actions/checkout@v4
      - uses: actions/download-artifact@v4
        with:
          name: glovebox-artifacts
          path: .glovebox/artifacts
      - uses: sgoley/glovebox/.github/actions/verify-bundle@main
        with:
          bundle-path: .glovebox/artifacts/receipts/bundle.json
          audit-log-path: .glovebox/artifacts/tool-audit.jsonl
          signing-key: ${{ secrets.GLOVEBOX_SIGNING_KEY }}
          require-audit-chain: "true"
          require-runtime-attestation: "true"
          required-image-digest: ${{ vars.GLOVEBOX_REQUIRED_IMAGE_DIGEST }}
          max-snapshot-age-seconds: "3600"
          post-pr-comment: "true"
```

Published container images in `.github/workflows/images.yml` carry keyless Cosign OIDC signatures plus build-provenance and SBOM attestations, so `required-image-digest` can pin an attested digest before production deploy. Python releases publish via PyPI Trusted Publishing on `v*` tags (`.github/workflows/release.yml`).

## Verification contract

At the Python boundary, `glovebox.receipts.verify_bundle` returns a `GateVerdict` (`passed`, `missing_gates`, `failed_gates`, `tampered_receipts`, `errors`):

```text
verify_bundle(
    bundle_or_path,
    *,
    secret_key=None,
    signature_verifier=None,
    expected_tree_sha=None,
    expected_commit_sha=None,
    expected_baseline_sha=None,
    min_outer_sandbox_version=None,
    required_image_digest=None,
    required_selftest_checks=None,
    required_gates=None,
    allow_unsigned=False,
    patch_path=None,
    writable_paths=None,
    protected_paths=None,
    allow_protected_paths=None,
    enforce_patch_airlock=False,
    audit_log_path=None,
    require_audit_chain=False,
    max_snapshot_age_seconds=None,
    require_snapshot_attestations=False,
    snapshot_base_dir=None,
    now_utc=None,
) -> GateVerdict
```

Keep `allow_unsigned=False` in release automation. Populate `ChangeBundle.runtime_attestation` via `collect_runtime_attestation(...)` before signing, and pin `min_outer_sandbox_version`, `required_image_digest`, `required_selftest_checks`, `require_audit_chain=True`, `patch_path` + `writable_paths`, and `max_snapshot_age_seconds` + `require_snapshot_attestations=True`.

## Ready-to-use orchestrator shims

Glovebox ships thin fail-closed gate helpers under `glovebox.shims.{airflow,dagster,prefect}` so orchestrators do not duplicate `verify_bundle` plumbing. Each reads `GLOVEBOX_SIGNING_KEY` (or a custom `signing_key_env`) by default and raises `BundleGateError` when verification fails.

### Airflow 3 (`glovebox.shims.airflow`)

Use `verify_bundle_for_airflow` or `make_airflow_bundle_gate` as the gating task before `dbt build`:

```python
import os
import subprocess
from airflow.sdk import dag, task
from glovebox.shims.airflow import verify_bundle_for_airflow

@dag(dag_id="glovebox_release_gate", schedule=None, catchup=False)
def glovebox_release_gate():
    @task
    def verify_gate() -> dict:
        return verify_bundle_for_airflow(
            "/artifacts/receipts/bundle.json",
            audit_log_path="/artifacts/tool-audit.jsonl",
            require_audit_chain=True,
            required_image_digest=os.environ["GLOVEBOX_REQUIRED_IMAGE_DIGEST"],
            expected_tree_sha=os.environ["GLOVEBOX_EXPECTED_TREE_SHA"],
            required_gates=["dbt-dry-run", "dbt-test", "cost-gate"],
            max_snapshot_age_seconds=3600,
            require_snapshot_attestations=True,
        )

    @task
    def production_dbt_build(gate: dict) -> None:
        assert gate["verified"] is True
        subprocess.run(["dbt", "build", "--target", "prod"], check=True)

    production_dbt_build(verify_gate())

glovebox_release_gate()
```

### Dagster (`glovebox.shims.dagster`)

Use `verify_bundle_for_dagster` together with `to_dagster_asset_check_result` for blocking asset checks (or pass `raise_on_failure=True` inside an `@op`):

```python
import os
from dagster import asset_check
from glovebox.shims.dagster import to_dagster_asset_check_result, verify_bundle_for_dagster

@asset_check(asset="orders_mart", blocking=True)
def glovebox_bundle_check():
    result = verify_bundle_for_dagster(
        "/artifacts/receipts/bundle.json",
        audit_log_path="/artifacts/tool-audit.jsonl",
        require_audit_chain=True,
        required_image_digest=os.environ["GLOVEBOX_REQUIRED_IMAGE_DIGEST"],
        required_gates=["dbt-dry-run", "dbt-test", "cost-gate"],
    )
    return to_dagster_asset_check_result(result)
```

### Prefect (`glovebox.shims.prefect`)

Use `verify_bundle_for_prefect` or `make_prefect_bundle_gate` inside a Prefect `@flow`:

```python
import os
from prefect import flow, task
from glovebox.shims.prefect import verify_bundle_for_prefect

@task
def verify_gate() -> dict:
    return verify_bundle_for_prefect(
        "/artifacts/receipts/bundle.json",
        audit_log_path="/artifacts/tool-audit.jsonl",
        require_audit_chain=True,
        required_image_digest=os.environ["GLOVEBOX_REQUIRED_IMAGE_DIGEST"],
        required_gates=["dbt-dry-run", "dbt-test", "cost-gate"],
    )

@flow
def glovebox_release_flow() -> dict:
    return verify_gate()
```

## PR review retention

On a trusted CI runner, retain an ephemeral sandbox family for PR review instead of running a standing staging warehouse:

```yaml
- name: Hold sandbox family for PR review
  env:
    RUN_ID: ${{ github.event.pull_request.number }}-${{ github.sha }}
  run: |
    glovebox hold examples/bigquery-dbt-hybrid/glovebox.yaml \
      --profile warehouse-sandbox \
      --run-id "$RUN_ID" \
      --retain-hours 48 \
      --host-executor
```
