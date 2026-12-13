# Release gating

Glovebox replaces persistent `beta` and `staging` warehouse environments with an **ephemeral sandbox → signed receipt → direct PR to `main`** workflow:

1. A pull request pins the proposed Git tree and the production baseline/manifest.
2. The trusted host provisions a short-lived warehouse carve-out, such as the BigQuery family described in the hybrid example manifest.
3. dbt slim deferral and release checks run against that sandbox. The host signs every receipt and writes `receipts/bundle.json`.
4. CI or an orchestrator verifies the bundle fail-closed. Only a valid bundle bound to the expected tree and baseline may trigger the production dbt run.
5. The PR merges directly to `main`; the ephemeral family is torn down or held briefly for review. There is no long-lived pre-production warehouse copy to drift, leak, or incur standing cost.

The sandbox proves behavior; the signed bundle proves *which code, baseline, and gates* produced that evidence. Both halves are required.

## Verification contract

Use `glovebox.receipts.verify_bundle` at the release boundary:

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

`GateVerdict` has these attributes:

- `passed`: `True` only when signature, fingerprint, Git/baseline binding, runtime attestation policy, and required-gate checks all pass;
- `missing_gates`: required gate types with no valid receipt;
- `failed_gates`: required gate types without a passing receipt;
- `tampered_receipts`: bundle or receipt IDs whose signature or fingerprint is invalid;
- `errors`: human-readable verification failures.

Values in `required_gates` match each receipt's `gate_type`, not the display `name` in `verify`. In the reference manifest, the dbt release-check gate is named `release-checks-dbt-test`, but its receipt gate type is `dbt-test`; the release contract therefore uses `required_gates=["dbt-dry-run", "dbt-test", "cost-gate"]`.

Keep `allow_unsigned=False` in release automation. Treat missing expected SHAs, missing secrets, unreadable bundles, verifier exceptions, and a `False` verdict as release failures.

The signer should include `changed_paths`, `audit_chain_root` and `audit_entry_count`, plus snapshot attestations in the bundle. Pass `patch_path` with the writable scope to enforce the airlock; when signed `changed_paths` are present, the patch must match them. Pass `audit_log_path` with `require_audit_chain=True` to verify the committed audit root and count. Set `max_snapshot_age_seconds` and `require_snapshot_attestations=True` when the release requires fresh oracle inputs.

## Runtime attestation release binding

The trusted signing host should populate `ChangeBundle.runtime_attestation` with `collect_runtime_attestation(...)` before signing. Because the mapping is part of the signed bundle payload, changing the outer sandbox version, image digest, or self-test results after signing invalidates the bundle signature.

A production release gate should fail closed with attestation policy in addition to Git and gate binding:

- `min_outer_sandbox_version="0.51.0"` rejects evidence from outer sandbox versions below the patched minimum;
- `required_image_digest` pins the exact sandbox image digest approved for the release;
- `required_selftest_checks=["duckdb_lockdown", "credential_environment", "credential_files", "no_network_egress"]` requires each named self-test to be present and explicitly `True`.

Missing attestation, an unparsable or lower outer-sandbox version, a digest mismatch, or a missing/false self-test therefore rejects the bundle before production mutation.

## Airflow 3 release gate

This Airflow 3 DAG verifies `bundle.json` before running production dbt. Expected values can be supplied in the DAG run configuration or in the trusted worker environment; absent values fail closed. Store the HMAC key in the platform secret backend rather than committing it.

```python
import json
import os
import subprocess
from pathlib import Path

from airflow.exceptions import AirflowFailException
from airflow.sdk import dag, task

from glovebox.receipts import verify_bundle

REQUIRED_GATES = ["dbt-dry-run", "dbt-test", "cost-gate"]
REQUIRED_SELFTEST_CHECKS = [
    "duckdb_lockdown",
    "credential_environment",
    "credential_files",
    "no_network_egress",
]
BUNDLE_PATH = Path(os.environ.get("GLOVEBOX_BUNDLE_PATH", "/artifacts/receipts/bundle.json"))
AUDIT_LOG_PATH = Path(os.environ.get("GLOVEBOX_AUDIT_LOG_PATH", "/artifacts/tool-audit.jsonl"))
PATCH_PATH = Path(os.environ.get("GLOVEBOX_PATCH_PATH", "/artifacts/change.patch"))
WRITABLE_PATHS = ["models/**", "macros/**", "tests/**"]


def _binding_value(conf: dict, key: str) -> str:
    value = conf.get(key) or os.environ.get(f"GLOVEBOX_{key.upper()}")
    if not isinstance(value, str) or not value.strip():
        raise AirflowFailException(f"Missing required release binding: {key}")
    return value.strip()


@dag(
    dag_id="glovebox_release_gate",
    schedule=None,
    catchup=False,
    tags=["glovebox", "release-gate"],
)
def glovebox_release_gate():
    @task
    def verify_sandbox_bundle(**context) -> dict:
        secret_key = os.environ.get("GLOVEBOX_RECEIPT_HMAC_KEY")
        if not secret_key:
            raise AirflowFailException("GLOVEBOX_RECEIPT_HMAC_KEY is not configured")

        dag_run = context.get("dag_run")
        conf = dict(getattr(dag_run, "conf", None) or {})
        expected_tree_sha = _binding_value(conf, "expected_tree_sha")
        expected_baseline_sha = _binding_value(conf, "expected_baseline_sha")
        required_image_digest = _binding_value(conf, "required_image_digest")

        verdict = verify_bundle(
            BUNDLE_PATH,
            secret_key=secret_key,
            expected_tree_sha=expected_tree_sha,
            expected_baseline_sha=expected_baseline_sha,
            min_outer_sandbox_version="0.51.0",
            required_image_digest=required_image_digest,
            required_selftest_checks=REQUIRED_SELFTEST_CHECKS,
            required_gates=REQUIRED_GATES,
            audit_log_path=AUDIT_LOG_PATH,
            require_audit_chain=True,
            patch_path=PATCH_PATH,
            writable_paths=WRITABLE_PATHS,
            max_snapshot_age_seconds=3600,
            require_snapshot_attestations=True,
        )
        details = {
            "errors": verdict.errors,
            "missing_gates": verdict.missing_gates,
            "failed_gates": verdict.failed_gates,
            "tampered_receipts": verdict.tampered_receipts,
        }
        if not verdict.passed:
            raise AirflowFailException(json.dumps(details, sort_keys=True))
        return {"passed": True, **details}

    @task
    def production_dbt_build(gate: dict) -> None:
        if not gate.get("passed"):
            raise AirflowFailException("Refusing production dbt without a passing Glovebox gate")
        subprocess.run(
            [
                "dbt",
                "build",
                "--project-dir",
                os.environ.get("DBT_PROJECT_DIR", "/opt/airflow/dbt"),
                "--target",
                os.environ.get("DBT_TARGET", "prod"),
            ],
            check=True,
        )

    production_dbt_build(verify_sandbox_bundle())


glovebox_release_gate()
```

The production dbt task belongs on a hardened worker with the production dbt credential. The verification task and the mutation task are separate so a failed signature, mismatched tree, mismatched baseline, unpatched outer sandbox, wrong image digest, missing or failed self-test, missing gate, failed gate, or tampered receipt cannot fall through to production.

## Dagster release gate

The same fail-closed contract can be a Dagster `@op` boundary. The verification output is required by the production op, so Dagster cannot start the mutation unless the gate returns successfully.

```python
import os
import subprocess
from pathlib import Path

from dagster import Failure, In, MetadataValue, Out, job, op

from glovebox.receipts import verify_bundle

REQUIRED_GATES = ["dbt-dry-run", "dbt-test", "cost-gate"]
REQUIRED_SELFTEST_CHECKS = [
    "duckdb_lockdown",
    "credential_environment",
    "credential_files",
    "no_network_egress",
]
BUNDLE_PATH = Path(os.environ.get("GLOVEBOX_BUNDLE_PATH", "/artifacts/receipts/bundle.json"))
AUDIT_LOG_PATH = Path(os.environ.get("GLOVEBOX_AUDIT_LOG_PATH", "/artifacts/tool-audit.jsonl"))
PATCH_PATH = Path(os.environ.get("GLOVEBOX_PATCH_PATH", "/artifacts/change.patch"))
WRITABLE_PATHS = ["models/**", "macros/**", "tests/**"]


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise Failure(f"Missing required release setting: {name}")
    return value


@op(out=Out(dict))
def verify_sandbox_bundle() -> dict:
    verdict = verify_bundle(
        BUNDLE_PATH,
        secret_key=_required_env("GLOVEBOX_RECEIPT_HMAC_KEY"),
        expected_tree_sha=_required_env("GLOVEBOX_EXPECTED_TREE_SHA"),
        expected_baseline_sha=_required_env("GLOVEBOX_EXPECTED_BASELINE_SHA"),
        min_outer_sandbox_version="0.51.0",
        required_image_digest=_required_env("GLOVEBOX_REQUIRED_IMAGE_DIGEST"),
        required_selftest_checks=REQUIRED_SELFTEST_CHECKS,
        required_gates=REQUIRED_GATES,
        audit_log_path=AUDIT_LOG_PATH,
        require_audit_chain=True,
        patch_path=PATCH_PATH,
        writable_paths=WRITABLE_PATHS,
        max_snapshot_age_seconds=3600,
        require_snapshot_attestations=True,
    )
    details = {
        "errors": verdict.errors,
        "missing_gates": verdict.missing_gates,
        "failed_gates": verdict.failed_gates,
        "tampered_receipts": verdict.tampered_receipts,
    }
    if not verdict.passed:
        raise Failure(
            "Glovebox release gate failed",
            metadata={
                "verdict": MetadataValue.json(details),
                "bundle": MetadataValue.path(str(BUNDLE_PATH)),
            },
        )
    return {"passed": True, **details}


@op(ins={"gate": In(dict)})
def production_dbt_build(gate: dict) -> None:
    if not gate.get("passed"):
        raise Failure("Refusing production dbt without a passing Glovebox gate")
    subprocess.run(
        [
            "dbt",
            "build",
            "--project-dir",
            os.environ.get("DBT_PROJECT_DIR", "/opt/dagster/dbt"),
            "--target",
            os.environ.get("DBT_TARGET", "prod"),
        ],
        check=True,
    )


@job
def glovebox_release_job():
    production_dbt_build(verify_sandbox_bundle())
```

For asset-centric deployments, the same verification can be exposed as a blocking asset check or launched from a sensor after CI uploads the bundle. Keep the policy identical: no valid signed bundle, no production mutation.

## GitHub Actions and PR review retention

CI can produce the signed bundle and retain the ephemeral family for reviewers without creating a persistent staging warehouse:

```yaml
- name: Run signed sandbox verification
  env:
    GLOVEBOX_RECEIPT_HMAC_KEY: ${{ secrets.GLOVEBOX_RECEIPT_HMAC_KEY }}
  run: |
    glovebox verify examples/bigquery-dbt-hybrid/glovebox.yaml \
      --profile warehouse-sandbox \
      --workspace "$GITHUB_WORKSPACE" \
      --artifacts .glovebox/artifacts \
      --sign-key-env GLOVEBOX_RECEIPT_HMAC_KEY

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

Run these steps on a hardened trusted runner using short-lived cloud federation rather than stored service-account keys. Upload `.glovebox/artifacts/receipts/bundle.json` as the release artifact consumed by Airflow or Dagster, and let the normal orphan sweep reclaim the family when the hold expires. The signed evidence and PR remain the durable record; the warehouse state does not.
