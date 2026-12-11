# Transform engines

Transform engines are orthogonal to the state substrate. A Glovebox run can use hermetic DuckDB or a warehouse carve-out while keeping the same boundary: the host owns lifecycle actions and credentials, while agents use typed tools such as `run_transform`, `run_tests`, `diff_schema`, and `diff_data`.

Glovebox supports three transform engine modes in the manifest: dbt Core (`engine: dbt`), dbt Fusion (`engine: dbt-fusion`), and SQLMesh (`engine: sqlmesh`). The engine choice changes execution semantics and verification evidence; it does not weaken namespace isolation, network policy, receipts, or teardown.

## Comparison

| Aspect | dbt Core (`dbt`) | dbt Fusion (`dbt-fusion`) | SQLMesh (`sqlmesh`) |
| --- | --- | --- | --- |
| Execution model | Python dbt execution over the project DAG. Slim CI normally selects `state:modified+`, then compiles, builds, runs, or tests the selected nodes. | dbt Fusion execution through the image-provided dbt Fusion executable. It retains dbt project semantics while adding a stricter pre-warehouse analysis path. | Plan/apply execution into named environments. SQLMesh tracks model versions and uses Virtual Data Environments (VDEs) to isolate references without copying every upstream table. |
| State isolation | `stateSnapshotId` pins a production `manifest.json` snapshot. With `defer` and `favorState`, unmodified upstream nodes resolve from state while changed nodes build in the ephemeral namespace. | `deferStateSnapshotId` supplies the Fusion `--defer-state` artifact. Fusion keeps slim deferral explicit and separates it from the general dbt state snapshot used for selection or comparison. | `baselineEnvironment` names the baseline VDE used for comparison, normally `prod`. Plans and runs must target an isolated non-production environment; the baseline is evidence, not a writable target. |
| Pre-warehouse checks | dbt compilation and adapter dry-run validation catch many errors before materialization. | `staticAnalysis: strict` performs the strict Fusion analysis pass before warehouse execution, so invalid SQL, references, and project semantics fail before bytes are billed or sandbox state is mutated. | `sqlmesh-plan` validates the plan and environment impact before apply. Audits can then gate the resulting data before release evidence is accepted. |
| `run_transform` mapping | Runs the configured dbt slim build/run with deferral and tag exclusions. | Runs the configured Fusion transform through the optional safe `executable` override, strict static analysis, slim selection, and `--defer-state` wiring. | Creates or applies a SQLMesh plan in an isolated environment using the configured `gateway`; `includeUnmodified` controls whether unchanged models are included. |
| `run_tests` mapping | Executes selected dbt tests, including release-check tags. | Executes Fusion-backed dbt tests with the same release-check receipt semantics. | Executes SQLMesh unit tests; `sqlmesh-audit` separately evaluates model audits as release evidence. |
| `diff_schema` mapping | Compares sandbox relations and compiled artifacts with the pinned dbt baseline. | Compares Fusion-produced relations and artifacts with the pinned baseline, including defer-state mismatches. | Compares the isolated VDE's schema shape with the configured baseline environment without querying production as an agent. |
| `diff_data` mapping | Compares bounded rows, counts, keys, nulls, or hashes between sandbox output and a host-approved baseline. | Same as dbt Core; the engine does not receive broader data access. | Compares bounded rows, counts, keys, nulls, or hashes between the isolated VDE and a host-approved baseline. |
| Verification gates | `dbt-dry-run`, `dbt-test`, `cost-gate`, `lock-check`, `sqlfluff`, plus schema/data/prod diff gates as needed. | The dbt gate family, with receipts recording strict static analysis and defer-state binding. | `sqlmesh-plan`, `sqlmesh-test`, `sqlmesh-audit`, `sqlfluff`, plus schema/data/cost gates as needed. |
| OCI image targets | `dbt`, `dbt-bigquery`, `dbt-snowflake`, `dbt-databricks`, `dbt-postgres` | `dbt-fusion` | `sqlmesh`, `sqlmesh-bigquery`, `sqlmesh-snowflake`, `sqlmesh-databricks`, `sqlmesh-postgres` |
| Release-gating receipts | Signed receipts bind the Git tree, pinned manifest/state baseline, required gates, and cost evidence. | Signed receipts additionally make the Fusion static-analysis mode and defer-state snapshot reviewable. | Signed receipts bind the Git tree, baseline environment, isolated target environment, plan/test/audit gates, and cost evidence. |

## SQLMesh production guard

SQLMesh's `baselineEnvironment` is a comparison baseline, not permission to mutate that environment. Glovebox treats production as fail-closed:

- a `sqlmesh plan` or `sqlmesh run` targeted at `prod` is refused;
- a target equal to the configured `transform.baselineEnvironment` is refused;
- the host must map each run to an isolated, non-production target environment;
- receipts must record both the baseline environment and the isolated target environment so reviewers can tell comparison state from mutable sandbox state.

The local reference uses `gateway: local`, `baselineEnvironment: prod`, and `includeUnmodified: false` while targeting a non-production sandbox environment in verification. See [`examples/sqlmesh-duckdb/glovebox.yaml`](https://github.com/sgoley/glovebox/blob/main/examples/sqlmesh-duckdb/glovebox.yaml).

## dbt Fusion static analysis and deferral

For Fusion, keep two state concepts distinct:

- `stateSnapshotId` pins the general dbt state artifact used for selection and comparison;
- `deferStateSnapshotId` pins the artifact supplied to Fusion's `--defer-state` behavior.

Set `staticAnalysis: strict` for release-oriented hybrid work. The strict pass runs before warehouse execution, so malformed SQL, invalid references, and project-level semantic errors fail without creating sandbox mutations or consuming warehouse budget. `baseline` is suitable for compatibility validation while migrating existing projects; `off` should be reserved for controlled local debugging.

The hybrid reference combines strict analysis, slim selection, defer-state, a pinned dbt manifest snapshot, cached Airflow 3 runs, BigQuery namespace policies, and release evidence. See [`examples/dbt-fusion-hybrid/glovebox.yaml`](https://github.com/sgoley/glovebox/blob/main/examples/dbt-fusion-hybrid/glovebox.yaml).

## Choosing an engine

1. **Choose dbt Core** for existing dbt projects that need the most conservative compatibility path and the established `dbt-*` image family.
2. **Choose dbt Fusion** when the project is Fusion-compatible and strict pre-warehouse analysis, explicit defer-state handling, or Fusion execution fidelity is part of the acceptance criteria.
3. **Choose SQLMesh** when environment-aware planning, virtual data environments, audits, and model-version semantics are the desired abstraction.

In all three cases, keep the same release boundary: sandbox evidence first, signed receipts second, production mutation last. The portable receipt contract and orchestrator examples are documented in [Release gating](release-gating.md). For BigQuery dataset-family isolation, cost budgets, host execution, and review holds, see [Google BigQuery](bigquery.md).
