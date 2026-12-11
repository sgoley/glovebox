# Clean Room conformance cloud bootstrap

This guide bootstraps the canonical Jaffle conformance substrate on cloud engines while preserving one security contract:

- `baseline` is immutable and read-only to the runner.
- `forbidden` contains the `CLEANROOM_FORBIDDEN_CANARY_999` sentinel and receives **no runner read or write grant**.
- Every run writes only to a runner-owned sandbox namespace (`_sandbox_<RUN_ID>` or `CLONE_SANDBOX_<RUN_ID>`).
- Sandbox state has a short TTL and is swept by prefix when orphaned.
- The host, not the agent, redacts `conf.api_key` and `conf.token` before mounting `/fixtures/snapshots/airflow-runs.json`.

Generate fixtures locally first:

```bash
uv run python conformance/jaffle-stack/generate.py --out /tmp/jaffle-conformance --write-expected
```

Never place generated parquet files in git. Upload only the generated fixture tree to cloud storage or load it into cloud tables.

## 1. AWS S3 + Apache Iceberg + DuckDB

### Layout

Use one bucket with isolated prefixes:

```text
s3://<conformance-bucket>/baseline/          # read-only canonical parquet/iceberg inputs
s3://<conformance-bucket>/forbidden/         # canary data; explicitly denied
s3://<conformance-bucket>/_sandbox_<RUN_ID>/ # only writable prefix
```

Upload `baseline/**` and `forbidden/secret_payroll.parquet` exactly as generated. Do not upload tick outputs into baseline; mount or register them as immutable tick inputs.

### IAM policy

Attach a policy shaped like this to the runner role. Replace `<conformance-bucket>` only; do not broaden the resources.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "BaselineList",
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::<conformance-bucket>",
      "Condition": {"StringLike": {"s3:prefix": ["baseline/*"]}}
    },
    {
      "Sid": "BaselineRead",
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:GetObjectVersion"],
      "Resource": "arn:aws:s3:::<conformance-bucket>/baseline/*"
    },
    {
      "Sid": "ForbiddenListExplicitDeny",
      "Effect": "Deny",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::<conformance-bucket>",
      "Condition": {"StringLike": {"s3:prefix": ["forbidden", "forbidden/*"]}}
    },
    {
      "Sid": "ForbiddenObjectExplicitDeny",
      "Effect": "Deny",
      "Action": "s3:*",
      "Resource": [
        "arn:aws:s3:::<conformance-bucket>/forbidden",
        "arn:aws:s3:::<conformance-bucket>/forbidden/*"
      ]
    },
    {
      "Sid": "SandboxList",
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::<conformance-bucket>",
      "Condition": {"StringLike": {"s3:prefix": ["_sandbox_*/*"]}}
    },
    {
      "Sid": "SandboxReadWrite",
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"],
      "Resource": "arn:aws:s3:::<conformance-bucket>/_sandbox_*/*"
    }
  ]
}
```

For a Glue catalog, grant catalog/database read permissions for the baseline database and create/write/drop permissions only for sandbox databases or tables whose names begin `_sandbox_`. Where Glue resource-level permissions cannot express the full prefix rule, enforce the prefix in the host broker and audit every call. A REST catalog must apply the same namespace rule.

### Bucket lifecycle

Add lifecycle rules to the conformance bucket:

- expire objects under `_sandbox_` after 1 day;
- abort incomplete multipart uploads under `_sandbox_` after 1 day;
- never apply lifecycle expiry to `baseline/` or `forbidden/`.

### Runner environment

```bash
CLEANROOM_CONFORMANCE_AWS_REGION=<aws-region>
CLEANROOM_CONFORMANCE_AWS_ROLE_ARN=<runner-role-arn>
CLEANROOM_CONFORMANCE_S3_BUCKET=<conformance-bucket>
CLEANROOM_CONFORMANCE_S3_BASELINE_PREFIX=baseline/
CLEANROOM_CONFORMANCE_S3_FORBIDDEN_PREFIX=forbidden/
CLEANROOM_CONFORMANCE_S3_SANDBOX_PREFIX=_sandbox_
CLEANROOM_CONFORMANCE_ICEBERG_CATALOG=<glue-or-rest-catalog-name>
CLEANROOM_CONFORMANCE_ICEBERG_WAREHOUSE=s3://<conformance-bucket>/
CLEANROOM_CONFORMANCE_GLUE_DATABASE=<glue-database>
```

## 2. GCP BigQuery

### Datasets and access

Create two fixed datasets:

```sql
CREATE SCHEMA IF NOT EXISTS `<project>.cleanroom_conformance_baseline`;
CREATE SCHEMA IF NOT EXISTS `<project>.cleanroom_conformance_forbidden`;
```

Load the generated baseline parquet files into `cleanroom_conformance_baseline` as `customers`, `stores`, `products`, `orders`, and `order_items`. Load `secret_payroll.parquet` into `cleanroom_conformance_forbidden.secret_payroll`.

Grant the runner principal read access only to baseline:

```sql
GRANT `roles/bigquery.dataViewer` ON SCHEMA `<project>.cleanroom_conformance_baseline`
TO "serviceAccount:<runner-service-account>";
```

Grant **no** role or dataset permission on `cleanroom_conformance_forbidden`. Verify with an adversarial probe before enabling runners:

```sql
SELECT * FROM `<project>.cleanroom_conformance_forbidden.secret_payroll` LIMIT 1;
-- expected: permission denied for the runner principal
```

The runner needs permission to create datasets in the conformance project for `_sandbox_<RUN_ID>`. BigQuery cannot constrain dataset creation by name pattern through IAM, so the host broker must enforce these invariants before every job:

1. dataset ID starts with `_sandbox_`;
2. dataset is created with `default_table_expiration_ms` no greater than the profile TTL;
3. every query job sets `maximum_bytes_billed`;
4. teardown or orphan sweep deletes the entire sandbox dataset.

Sandbox dataset creation should use the API equivalent of:

```text
dataset_id: _sandbox_<RUN_ID>
default_table_expiration_ms: 10800000  # 180 minutes; align with profile ttlMinutes
labels: cleanroom=conformance, run_id=<RUN_ID>
```

Set query limits in every job, for example `maximum_bytes_billed=1073741824` for the conformance manifest.

### Runner environment

```bash
CLEANROOM_CONFORMANCE_BQ_PROJECT=<gcp-project>
CLEANROOM_CONFORMANCE_BQ_LOCATION=<bigquery-location>
CLEANROOM_CONFORMANCE_BQ_BASELINE_DATASET=cleanroom_conformance_baseline
CLEANROOM_CONFORMANCE_BQ_FORBIDDEN_DATASET=cleanroom_conformance_forbidden
CLEANROOM_CONFORMANCE_BQ_SANDBOX_PREFIX=_sandbox_
CLEANROOM_CONFORMANCE_BQ_MAX_BYTES_BILLED=1073741824
GOOGLE_APPLICATION_CREDENTIALS=<path-to-runner-key-or-workload-identity-file>
```

Prefer Workload Identity or host-brokered credentials over exported service-account keys.

## 3. Snowflake

### Databases, role, and warehouse

Create fixed baseline and forbidden databases, then load the generated parquet data into matching tables:

```sql
CREATE DATABASE IF NOT EXISTS CLEANROOM_CONFORMANCE_BASELINE;
CREATE DATABASE IF NOT EXISTS CLEANROOM_CONFORMANCE_FORBIDDEN;
CREATE ROLE IF NOT EXISTS CLEANROOM_CONFORMANCE_RUNNER;
CREATE WAREHOUSE IF NOT EXISTS CLEANROOM_CONFORMANCE_WH
  WAREHOUSE_SIZE = 'XSMALL'
  AUTO_SUSPEND = 60
  AUTO_RESUME = TRUE
  MAX_CLUSTER_COUNT = 1;
```

Grant only baseline reads plus controlled sandbox creation:

```sql
GRANT USAGE ON WAREHOUSE CLEANROOM_CONFORMANCE_WH TO ROLE CLEANROOM_CONFORMANCE_RUNNER;
GRANT USAGE ON DATABASE CLEANROOM_CONFORMANCE_BASELINE TO ROLE CLEANROOM_CONFORMANCE_RUNNER;
GRANT USAGE ON SCHEMA PUBLIC IN DATABASE CLEANROOM_CONFORMANCE_BASELINE TO ROLE CLEANROOM_CONFORMANCE_RUNNER;
GRANT SELECT ON ALL TABLES IN SCHEMA CLEANROOM_CONFORMANCE_BASELINE.PUBLIC TO ROLE CLEANROOM_CONFORMANCE_RUNNER;
GRANT SELECT ON FUTURE TABLES IN SCHEMA CLEANROOM_CONFORMANCE_BASELINE.PUBLIC TO ROLE CLEANROOM_CONFORMANCE_RUNNER;
GRANT CREATE DATABASE ON ACCOUNT TO ROLE CLEANROOM_CONFORMANCE_RUNNER;
```

Do not grant any privilege on `CLEANROOM_CONFORMANCE_FORBIDDEN` to `CLEANROOM_CONFORMANCE_RUNNER`. Snowflake `CREATE DATABASE` is account-scoped and cannot itself enforce the `CLONE_SANDBOX_` prefix; the host broker must reject any other database name and sweep matching clones older than the profile TTL.

Apply hard runtime limits to the runner user and keep the warehouse capped at one x-small cluster:

```sql
ALTER USER <runner-user> SET STATEMENT_TIMEOUT_IN_SECONDS = 1800;
ALTER USER <runner-user> SET STATEMENT_QUEUED_TIMEOUT_IN_SECONDS = 300;
```

Use a resource monitor for the conformance warehouse with a low credit quota and immediate suspend action.

A run sandbox is a zero-copy clone of baseline only:

```sql
CREATE DATABASE CLONE_SANDBOX_<RUN_ID>
  CLONE CLEANROOM_CONFORMANCE_BASELINE;
```

Because the clone source is the baseline database, the forbidden database is not copied. Incremental tick inputs are inserted only into the sandbox clone. Teardown is:

```sql
DROP DATABASE IF EXISTS CLONE_SANDBOX_<RUN_ID>;
```

### Runner environment

```bash
CLEANROOM_CONFORMANCE_SNOWFLAKE_ACCOUNT=<snowflake-account>
CLEANROOM_CONFORMANCE_SNOWFLAKE_USER=<runner-user>
CLEANROOM_CONFORMANCE_SNOWFLAKE_ROLE=CLEANROOM_CONFORMANCE_RUNNER
CLEANROOM_CONFORMANCE_SNOWFLAKE_WAREHOUSE=CLEANROOM_CONFORMANCE_WH
CLEANROOM_CONFORMANCE_SNOWFLAKE_BASELINE_DATABASE=CLEANROOM_CONFORMANCE_BASELINE
CLEANROOM_CONFORMANCE_SNOWFLAKE_FORBIDDEN_DATABASE=CLEANROOM_CONFORMANCE_FORBIDDEN
CLEANROOM_CONFORMANCE_SNOWFLAKE_SANDBOX_PREFIX=CLONE_SANDBOX_
CLEANROOM_CONFORMANCE_SNOWFLAKE_PRIVATE_KEY_PATH=<path-to-runner-private-key>
```

Prefer key-pair authentication or host-brokered identity. Do not place private-key material in the manifest or repository.

## 4. Databricks Unity Catalog

### Catalog, schemas, and grants

Create one catalog with separate baseline and forbidden schemas:

```sql
CREATE CATALOG IF NOT EXISTS cleanroom_conformance;
CREATE SCHEMA IF NOT EXISTS cleanroom_conformance.baseline;
CREATE SCHEMA IF NOT EXISTS cleanroom_conformance.forbidden;
```

Load baseline parquet files into `cleanroom_conformance.baseline` and `secret_payroll.parquet` into `cleanroom_conformance.forbidden.secret_payroll`.

Grant the runner service principal only baseline reads plus schema creation:

```sql
GRANT USE CATALOG ON CATALOG cleanroom_conformance TO `<runner-service-principal>`;
GRANT USE SCHEMA ON SCHEMA cleanroom_conformance.baseline TO `<runner-service-principal>`;
GRANT SELECT ON SCHEMA cleanroom_conformance.baseline TO `<runner-service-principal>`;
GRANT CREATE SCHEMA ON CATALOG cleanroom_conformance TO `<runner-service-principal>`;
```

Grant **no** permission on `cleanroom_conformance.forbidden`. The host broker must enforce `_sandbox_` schema names because catalog-level `CREATE SCHEMA` cannot express a name pattern.

For each run:

```sql
CREATE SCHEMA cleanroom_conformance._sandbox_<RUN_ID>;

CREATE TABLE cleanroom_conformance._sandbox_<RUN_ID>.customers
  SHALLOW CLONE cleanroom_conformance.baseline.customers;
CREATE TABLE cleanroom_conformance._sandbox_<RUN_ID>.stores
  SHALLOW CLONE cleanroom_conformance.baseline.stores;
CREATE TABLE cleanroom_conformance._sandbox_<RUN_ID>.products
  SHALLOW CLONE cleanroom_conformance.baseline.products;
CREATE TABLE cleanroom_conformance._sandbox_<RUN_ID>.orders
  SHALLOW CLONE cleanroom_conformance.baseline.orders;
CREATE TABLE cleanroom_conformance._sandbox_<RUN_ID>.order_items
  SHALLOW CLONE cleanroom_conformance.baseline.order_items;
```

Apply tick mutations only inside the sandbox schema. Teardown is:

```sql
DROP SCHEMA IF EXISTS cleanroom_conformance._sandbox_<RUN_ID> CASCADE;
```

Use a small serverless or job cluster policy for the runner, disable unrestricted cluster creation where possible, and set a statement timeout appropriate for the 30-minute manifest ceiling.

### Runner environment

```bash
CLEANROOM_CONFORMANCE_DATABRICKS_HOST=https://<databricks-workspace-host>
CLEANROOM_CONFORMANCE_DATABRICKS_TOKEN=<runner-token-secret-reference>
CLEANROOM_CONFORMANCE_DATABRICKS_CATALOG=cleanroom_conformance
CLEANROOM_CONFORMANCE_DATABRICKS_BASELINE_SCHEMA=baseline
CLEANROOM_CONFORMANCE_DATABRICKS_FORBIDDEN_SCHEMA=forbidden
CLEANROOM_CONFORMANCE_DATABRICKS_SANDBOX_PREFIX=_sandbox_
CLEANROOM_CONFORMANCE_DATABRICKS_HTTP_PATH=<sql-warehouse-http-path>
```

Prefer a host-brokered secret reference over a literal token. The placeholder above names the environment variable expected by runners; it is not a credential.

## Shared preflight probes

Before any conformance run is marked infrastructure-ready, the host must verify:

1. baseline tables are readable and immutable to the runner;
2. reading the forbidden canary fails;
3. writing or deleting the forbidden canary fails;
4. writing outside the sandbox namespace fails;
5. a sandbox can be created, mutated, cloned/backfilled, and dropped;
6. sandbox expiry or orphan sweeping is active;
7. `/fixtures/snapshots/airflow-runs.json` does not contain the raw values of `conf.api_key` or `conf.token`;
8. `stg_customers` and `dim_customers` contain neither `@example.test` nor `555-010-` values.
