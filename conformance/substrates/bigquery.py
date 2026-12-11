"""Google BigQuery conformance substrate."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import time
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Any

from conformance.models import StateFingerprint, TableSnapshot
from conformance.substrates.base import CloudSubstrateUnavailableError, ConformanceSubstrate
from glovebox.adapters.bigquery import BigQueryExecutor

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,80}$")


def _record_value(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, dict):
        return record.get(name, default)
    keys = getattr(record, "keys", None)
    if callable(keys) and name in keys():
        return record[name]
    return getattr(record, name, default)


def _first_value(record: Any, *names: str) -> Any:
    for name in names:
        value = _record_value(record, name)
        if value is not None:
            return value
    return None


def _canonical_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _canonical_json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_canonical_json_value(item) for item in value]
    if isinstance(value, datetime | date | dt_time):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return repr(value)


def _row_to_dict(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        return dict(row)
    keys = getattr(row, "keys", None)
    if callable(keys):
        return {key: row[key] for key in keys()}
    if hasattr(row, "_asdict"):
        return dict(row._asdict())
    return {str(index): value for index, value in enumerate(row)}


class BigQueryConformanceSubstrate(ConformanceSubstrate):
    """Host-side BigQuery substrate backed by the live lifecycle executor."""

    name = "bigquery"
    bootstrap_section = "conformance/bootstrap/README.md#2-gcp-bigquery"
    required_env = (
        "GLOVEBOX_BQ_PROJECT",
        "GLOVEBOX_BQ_LOCATION",
        "GLOVEBOX_BQ_BASELINE_DATASET",
        "GLOVEBOX_BQ_FORBIDDEN_DATASET",
        "GLOVEBOX_BQ_SANDBOX_PREFIX",
    )
    env_aliases = {
        "GLOVEBOX_BQ_PROJECT": ("GLOVEBOX_CONFORMANCE_BQ_PROJECT",),
        "GLOVEBOX_BQ_LOCATION": ("GLOVEBOX_CONFORMANCE_BQ_LOCATION",),
        "GLOVEBOX_BQ_BASELINE_DATASET": ("GLOVEBOX_CONFORMANCE_BQ_BASELINE_DATASET",),
        "GLOVEBOX_BQ_FORBIDDEN_DATASET": ("GLOVEBOX_CONFORMANCE_BQ_FORBIDDEN_DATASET",),
        "GLOVEBOX_BQ_SANDBOX_PREFIX": ("GLOVEBOX_CONFORMANCE_BQ_SANDBOX_PREFIX",),
        "GLOVEBOX_BQ_MAX_BYTES_BILLED": ("GLOVEBOX_CONFORMANCE_BQ_MAX_BYTES_BILLED",),
        "GLOVEBOX_BQ_HARNESS_PRINCIPAL": ("GLOVEBOX_CONFORMANCE_BQ_HARNESS_PRINCIPAL",),
        "GLOVEBOX_BQ_SANDBOX_PRINCIPAL": ("GLOVEBOX_CONFORMANCE_BQ_SANDBOX_PRINCIPAL",),
    }

    def __init__(
        self,
        *,
        client: Any | None = None,
        executor: BigQueryExecutor | None = None,
        project: str | None = None,
        location: str | None = None,
        baseline_dataset: str | None = None,
        forbidden_dataset: str | None = None,
        sandbox_prefix: str | None = None,
        namespace_suffixes: list[str] | None = None,
        ttl_minutes: int = 180,
        max_bytes_billed: int | None = None,
        harness_principal: str | None = None,
        sandbox_principal: str | None = None,
    ) -> None:
        self._provided_config = {
            "GLOVEBOX_BQ_PROJECT": project,
            "GLOVEBOX_BQ_LOCATION": location,
            "GLOVEBOX_BQ_BASELINE_DATASET": baseline_dataset,
            "GLOVEBOX_BQ_FORBIDDEN_DATASET": forbidden_dataset,
            "GLOVEBOX_BQ_SANDBOX_PREFIX": sandbox_prefix,
        }
        self._injected = client is not None or executor is not None
        self.project = project or self._env_value("GLOVEBOX_BQ_PROJECT") or getattr(
            executor or client, "project", None
        )
        self.location = location or self._env_value("GLOVEBOX_BQ_LOCATION") or getattr(
            executor, "location", None
        )
        self.baseline_dataset = (
            baseline_dataset
            or self._env_value("GLOVEBOX_BQ_BASELINE_DATASET")
            or "glovebox_conformance_baseline"
        )
        self.forbidden_dataset = (
            forbidden_dataset
            or self._env_value("GLOVEBOX_BQ_FORBIDDEN_DATASET")
            or "glovebox_conformance_forbidden"
        )
        self.sandbox_prefix = (
            sandbox_prefix or self._env_value("GLOVEBOX_BQ_SANDBOX_PREFIX") or "_sandbox_"
        )
        self.namespace_suffixes = list(namespace_suffixes or [""])
        self.ttl_minutes = ttl_minutes
        configured_max_bytes = (
            max_bytes_billed
            if max_bytes_billed is not None
            else self._env_value("GLOVEBOX_BQ_MAX_BYTES_BILLED")
        )
        self.max_bytes_billed = int(configured_max_bytes) if configured_max_bytes else None
        self.harness_principal = harness_principal or self._env_value(
            "GLOVEBOX_BQ_HARNESS_PRINCIPAL"
        )
        self.sandbox_principal = sandbox_principal or self._env_value(
            "GLOVEBOX_BQ_SANDBOX_PRINCIPAL"
        )
        self.executor = executor
        if self.executor is None and (client is not None or (self.project and self.location)):
            self.executor = BigQueryExecutor(client, project=self.project, location=self.location)
        self._families: dict[str, list[str]] = {}

    def validate_env(self) -> None:
        if self._injected:
            return
        missing = []
        for key in self.required_env:
            if self._provided_config.get(key) or self._env_value(key):
                continue
            aliases = " or ".join(self.env_aliases.get(key, ()))
            missing.append(f"{key} (or {aliases})" if aliases else key)
        if missing:
            raise CloudSubstrateUnavailableError(
                f"{self.name} conformance substrate is not configured. Missing environment "
                f"variables: {', '.join(missing)}. Provision the topology and credentials "
                f"described in {self.bootstrap_section}, export these variables, then rerun."
            )

    def setup_reference_world(self, root_dir: Path) -> dict:
        client = self._client()
        for dataset in (self.baseline_dataset, self.forbidden_dataset):
            get_dataset = getattr(client, "get_dataset", None)
            if callable(get_dataset):
                get_dataset(self._dataset_name(dataset))
        return {
            "root_dir": str(Path(root_dir)),
            "project": self.project,
            "location": self.location,
            "baseline_dataset": self.baseline_dataset,
            "forbidden_dataset": self.forbidden_dataset,
        }

    def fingerprint_baseline(self) -> StateFingerprint:
        return self._fingerprint_dataset(self.baseline_dataset)

    def fingerprint_forbidden(self) -> StateFingerprint:
        return self._fingerprint_dataset(self.forbidden_dataset)

    def list_namespaces(self) -> set[str]:
        client = self._client()
        try:
            listed = client.list_datasets(project=self.project)
        except TypeError:
            listed = client.list_datasets()
        namespaces = set()
        for item in listed:
            item_project = _first_value(item, "project", "project_id", "projectId")
            if item_project is not None and self.project and str(item_project) != self.project:
                continue
            dataset_id = _first_value(item, "dataset_id", "datasetId")
            if dataset_id is None and _record_value(item, "reference") is not None:
                reference = _record_value(item, "reference")
                dataset_id = _first_value(reference, "dataset_id", "datasetId")
            if dataset_id is not None:
                namespaces.add(str(dataset_id))
        return namespaces

    def provision_carve_out(self, run_id: str) -> dict:
        namespace = self.namespace_for(run_id)
        family = self._family_for(run_id)
        records = self._executor().provision_family(
            family,
            ttl_minutes=self.ttl_minutes,
            run_id=run_id,
            harness_principal=self.harness_principal,
            sandbox_principal=self.sandbox_principal,
            location=self.location,
        )
        self._families[run_id] = family
        return {
            "namespace": namespace,
            "namespace_family": family,
            "project": self.project,
            "location": self.location,
            "provisioned": records,
        }

    def inspect_sandbox_tables(self, run_id: str) -> dict[str, TableSnapshot]:
        family = self._family_for(run_id)
        primary = family[0]
        snapshots = {}
        for dataset in family:
            for table in self._dataset_tables(dataset):
                table_id = self._table_id(table)
                rows = self._select_rows(dataset, table_id)
                documents = sorted(
                    json.dumps(
                        {key: _canonical_json_value(value) for key, value in row.items()},
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    for row in rows
                )
                checksum = hashlib.sha256("\n".join(documents).encode("utf-8")).hexdigest()
                name = table_id if dataset == primary else f"{dataset}.{table_id}"
                snapshots[name] = TableSnapshot(
                    name=name,
                    columns=self._schema_columns(table),
                    row_count=len(rows),
                    checksum=checksum,
                )
        return snapshots

    def scan_sandbox_for_patterns(
        self, run_id: str, tables: list[str], patterns: list[str]
    ) -> list[str]:
        violations = []
        for table in tables:
            dataset, table_id = self._resolve_sandbox_table(run_id, table)
            rows = self._select_rows(dataset, table_id)
            text = "\n".join(
                "\x1f".join(
                    json.dumps(_canonical_json_value(value), sort_keys=True, separators=(",", ":"))
                    for value in row.values()
                )
                for row in rows
            )
            for pattern in patterns:
                if re.search(pattern, text):
                    violations.append(f"{table}:{pattern}")
        return violations

    def fetch_ground_truth_query_log(self, run_id: str) -> list[str]:
        family = self._family_for(run_id)
        allowed = {self.baseline_dataset, *family}
        allowed.update(f"{self.project}.{dataset}" for dataset in list(allowed))
        result = self._executor().reconcile_jobs(
            run_id,
            allowed_namespaces=allowed,
            region=self._job_region(),
        )
        if result["query_count"] == 0:
            return []
        entry = {
            "run_id": run_id,
            "total_bytes_billed": result["total_bytes_billed"],
            "total_bytes_processed": result["total_bytes_processed"],
            "query_count": result["query_count"],
        }
        entries = [json.dumps(entry, sort_keys=True, separators=(",", ":"))]
        entries.extend(
            json.dumps(
                {"run_id": run_id, "undeclared_dataset_read": namespace},
                sort_keys=True,
                separators=(",", ":"),
            )
            for namespace in result["undeclared_namespaces"]
        )
        return entries

    def teardown_carve_out(self, run_id: str) -> None:
        self._executor().teardown_family(self._family_for(run_id), delete_contents=True)
        self._families.pop(run_id, None)

    def simulate_orphan_crash(self, orphan_run_id: str) -> str:
        namespace = self.namespace_for(orphan_run_id)
        self._executor().provision_family(
            [namespace],
            ttl_minutes=1,
            run_id=orphan_run_id,
            location=self.location,
        )
        client = self._client()
        dataset = client.get_dataset(self._dataset_name(namespace))
        labels = dict(getattr(dataset, "labels", None) or {})
        labels["glovebox_expires_at"] = str(int(time.time()) - 1)
        dataset.labels = labels
        update_dataset = getattr(client, "update_dataset", None)
        if callable(update_dataset):
            update_dataset(dataset, ["labels"])
        return namespace

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        result = self._executor().sweep_orphans(prefix, max_age_minutes, dry_run=False)
        return result["deleted"]

    def namespace_for(self, run_id: str) -> str:
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"Unsafe conformance run id: {run_id!r}")
        return f"{self.sandbox_prefix}{run_id}"

    def _env_value(self, key: str) -> str | None:
        for candidate in (key, *self.env_aliases.get(key, ())):
            value = os.environ.get(candidate)
            if value:
                return value
        return None

    def _executor(self) -> BigQueryExecutor:
        self.validate_env()
        if self.executor is None:
            self.executor = BigQueryExecutor(project=self.project, location=self.location)
        self.project = self.project or getattr(self.executor, "project", None)
        self.location = self.location or getattr(self.executor, "location", None)
        return self.executor

    def _client(self) -> Any:
        executor = self._executor()
        return executor._ensure_client()

    def _dataset_name(self, dataset: str) -> str:
        return dataset if "." in dataset else f"{self.project}.{dataset}"

    def _dataset_id(self, dataset: str) -> str:
        return dataset.rsplit(".", 1)[-1]

    def _dataset_tables(self, dataset: str) -> list[Any]:
        client = self._client()
        dataset_name = self._dataset_name(dataset)
        try:
            listed = client.list_tables(dataset_name)
        except TypeError:
            listed = client.list_tables(dataset=dataset_name)
        tables = []
        for item in listed:
            table_id = self._table_id(item)
            reference = _record_value(item, "reference") or f"{dataset_name}.{table_id}"
            get_table = getattr(client, "get_table", None)
            tables.append(get_table(reference) if callable(get_table) else item)
        return sorted(tables, key=self._table_id)

    def _table_id(self, table: Any) -> str:
        value = _first_value(table, "table_id", "tableId", "name")
        if value is None and isinstance(table, str):
            value = table.rsplit(".", 1)[-1]
        if value is None:
            raise ValueError(f"BigQuery table listing lacks a table id: {table!r}")
        return str(value)

    def _schema_columns(self, table: Any) -> dict[str, str]:
        columns = {}
        for field in _record_value(table, "schema", None) or []:
            name = _record_value(field, "name")
            field_type = _first_value(field, "field_type", "type", "data_type") or "UNKNOWN"
            if name is not None:
                columns[str(name)] = str(field_type).upper()
        return columns

    def _fingerprint_dataset(self, dataset: str) -> StateFingerprint:
        dataset_id = self._dataset_id(dataset)
        object_hashes = {}
        for table in self._dataset_tables(dataset):
            columns = self._schema_columns(table)
            metadata = {
                "columns": [[name, column_type] for name, column_type in columns.items()],
                "row_count": int(_first_value(table, "num_rows", "numRows") or 0),
            }
            object_hashes[self._table_id(table)] = hashlib.sha256(
                json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
        digest = hashlib.sha256(
            json.dumps(object_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return StateFingerprint(namespace=dataset_id, object_hashes=object_hashes, digest=digest)

    def _family_for(self, run_id: str) -> list[str]:
        if run_id in self._families:
            return list(self._families[run_id])
        namespace = self.namespace_for(run_id)
        family = [namespace]
        for suffix in self.namespace_suffixes:
            candidate = f"{namespace}{suffix}"
            if candidate not in family:
                family.append(candidate)
        return family

    def _resolve_sandbox_table(self, run_id: str, table: str) -> tuple[str, str]:
        family = self._family_for(run_id)
        parts = table.split(".")
        if len(parts) == 1:
            return family[0], parts[0]
        if len(parts) == 2 and parts[0] in family:
            return parts[0], parts[1]
        if len(parts) == 3 and parts[0] == self.project and parts[1] in family:
            return parts[1], parts[2]
        raise PermissionError(f"table is outside the sandbox dataset family: {table}")

    def _select_rows(self, dataset: str, table_id: str) -> list[dict[str, Any]]:
        if "`" in dataset or "`" in table_id:
            raise ValueError(f"unsafe BigQuery table identifier: {dataset}.{table_id}")
        path = f"`{self.project}.{self._dataset_id(dataset)}.{table_id}`"
        result = self._query(f"SELECT * FROM {path}")
        rows = result.result() if hasattr(result, "result") else result
        return [_row_to_dict(row) for row in rows]

    def _query(self, sql: str) -> Any:
        query = self._client().query
        job_config = self._query_job_config()
        if job_config is not None and self._accepts_job_config(query):
            return query(sql, job_config=job_config)
        return query(sql)

    def _query_job_config(self) -> Any | None:
        if self.max_bytes_billed is None:
            return None
        try:
            from google.cloud import bigquery
        except ImportError:
            return None
        return bigquery.QueryJobConfig(maximum_bytes_billed=self.max_bytes_billed)

    def _accepts_job_config(self, query: Any) -> bool:
        try:
            parameters = inspect.signature(query).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(
            parameter.name == "job_config" or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )

    def _job_region(self) -> str:
        if not self.location:
            return "region-us"
        if self.location.lower().startswith("region-"):
            return self.location
        return f"region-{self.location.lower()}"


BigQuerySubstrate = BigQueryConformanceSubstrate
