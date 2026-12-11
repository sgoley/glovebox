"""Credential-free BigQuery carve-out planner and host-side executor."""

from __future__ import annotations

import re
import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from glovebox.adapters.base import _RUN_ID, CloudCarveOutAdapter, check_namespace_policy
from glovebox.manifest import Profile
from glovebox.protocols.engine import EngineState

_SWEEP_PREFIX = re.compile(r"^_[a-z0-9_]+_$|^sandbox_[a-z0-9_]*$")
_REGION = re.compile(r"[A-Za-z0-9-]+")


def _sanitize_bq_label(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9_-]+", "-", str(value).lower())
    normalized = normalized.strip("-_")[:63]
    return normalized or "run"


sanitize_bq_label = _sanitize_bq_label


def _same_access_entry(left: Any, right: Any) -> bool:
    return all(
        _first_value(left, name) == _first_value(right, name)
        for name in ("role", "entity_type", "entity_id")
    )


def _value(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, dict):
        return record.get(name, default)
    keys = getattr(record, "keys", None)
    if callable(keys) and name in keys():
        return record[name]
    return getattr(record, name, default)


def _first_value(record: Any, *names: str) -> Any:
    for name in names:
        value = _value(record, name)
        if value is not None:
            return value
    return None


def _epoch_seconds(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp())
    if isinstance(value, str):
        if value.isdigit():
            return _epoch_seconds(int(value))
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return None
    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric > 1_000_000_000_000_000:
            numeric /= 1_000_000
        elif numeric > 1_000_000_000_000:
            numeric /= 1_000
        return int(numeric)
    return None


class BigQueryExecutor:
    """Host-side BigQuery lifecycle executor using an injected or lazily created client."""

    def __init__(
        self,
        client: Any | None = None,
        *,
        project: str | None = None,
        location: str | None = None,
    ) -> None:
        self._client = client
        self.project = project or getattr(client, "project", None)
        self.location = location
        self.last_query_metadata: dict[str, Any] = {}

    def provision_family(
        self,
        datasets: list[str],
        *,
        ttl_minutes: int,
        git_sha: str | None = None,
        run_id: str,
        retain_hours: int | None = None,
        harness_principal: str | None = None,
        sandbox_principal: str | None = None,
        location: str | None = None,
        allowed_prefix: str = "_sandbox_",
    ) -> list[dict[str, Any]]:
        """Create a dataset family with expiration, partition-retention, and IAM guardrails."""
        if not _SWEEP_PREFIX.fullmatch(allowed_prefix):
            raise ValueError(f"unsafe sandbox dataset prefix: {allowed_prefix!r}")
        client = self._ensure_client()
        expiration_ms = int((retain_hours * 3_600_000) if retain_hours else ttl_minutes * 60_000)
        expires_at = int(time.time()) + expiration_ms // 1000
        label_run_id = _sanitize_bq_label(run_id)
        provisioned = []
        for item in datasets:
            project, dataset_id = self._split_dataset(item)
            dataset = self._new_dataset(project, dataset_id, location or self.location)
            dataset.default_table_expiration_ms = expiration_ms
            # BigQuery otherwise drops historical partitions even when tables are retained.
            dataset.default_partition_expiration_ms = None
            glovebox_labels = {
                "glovebox_run_id": label_run_id,
                "glovebox_expires_at": str(expires_at),
                "glovebox_hold": "true" if retain_hours else "false",
            }
            if git_sha:
                glovebox_labels["glovebox_git_sha"] = git_sha
            dataset.labels = dict(glovebox_labels)
            grant_sandbox = bool(sandbox_principal and dataset_id.startswith(allowed_prefix))
            if grant_sandbox:
                dataset.access_entries = [self._access_entry(str(sandbox_principal))]
            created = client.create_dataset(dataset, exists_ok=True)

            target_dataset = None
            get_dataset = getattr(client, "get_dataset", None)
            if callable(get_dataset):
                try:
                    target_dataset = get_dataset(self._dataset_reference(project, dataset_id))
                except (AttributeError, TypeError, KeyError):
                    target_dataset = None
            if target_dataset is None:
                target_dataset = created or dataset

            labels = dict(getattr(target_dataset, "labels", None) or {})
            labels.update(glovebox_labels)
            target_dataset.labels = labels
            target_dataset.default_table_expiration_ms = expiration_ms
            target_dataset.default_partition_expiration_ms = None

            update_fields = [
                "labels",
                "default_table_expiration_ms",
                "default_partition_expiration_ms",
            ]
            if grant_sandbox:
                desired_entry = self._access_entry(str(sandbox_principal))
                existing_entries = list(getattr(target_dataset, "access_entries", None) or [])
                if not any(_same_access_entry(entry, desired_entry) for entry in existing_entries):
                    existing_entries.append(desired_entry)
                target_dataset.access_entries = existing_entries
                update_fields.append("access_entries")

            update_dataset = getattr(client, "update_dataset", None)
            if callable(update_dataset):
                update_dataset(target_dataset, update_fields)

            provisioned.append(
                {
                    "project": project,
                    "dataset": dataset_id,
                    "location": getattr(target_dataset, "location", None)
                    or getattr(dataset, "location", None),
                    "default_table_expiration_ms": expiration_ms,
                    "default_partition_expiration_ms": None,
                    "expires_at": expires_at,
                    "hold": bool(retain_hours),
                    "harness_principal": harness_principal,
                    "sandbox_principal": sandbox_principal if grant_sandbox else None,
                }
            )
        return provisioned

    def execute_readonly(
        self,
        sql: str,
        *,
        run_id: str,
        max_bytes_billed: int | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Execute one read-only query with cost labels and return rows plus job metadata."""
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("execute_readonly requires a non-empty SQL string")
        labels = {"glovebox_run_id": _sanitize_bq_label(run_id)}
        job_config = self._query_job_config(max_bytes_billed=max_bytes_billed, labels=labels)
        client = self._ensure_client()
        job = client.query(sql, job_config=job_config)

        if hasattr(job, "result"):
            if timeout_seconds is not None:
                try:
                    fetched = job.result(timeout=timeout_seconds)
                except TypeError:
                    fetched = job.result()
            else:
                fetched = job.result()
        else:
            fetched = job

        if fetched is None:
            fetched = []
        rows = []
        for row in fetched:
            items = getattr(row, "items", None)
            rows.append(dict(items()) if callable(items) else dict(row))

        job_id = _first_value(job, "job_id", "jobId")
        total_bytes_billed = int(_first_value(job, "total_bytes_billed", "totalBytesBilled") or 0)
        total_bytes_processed = int(
            _first_value(job, "total_bytes_processed", "totalBytesProcessed") or 0
        )
        self.last_query_metadata = {
            "job_id": job_id,
            "total_bytes_billed": total_bytes_billed,
            "total_bytes_processed": total_bytes_processed,
            "labels": dict(labels),
        }
        return {
            "rows": rows,
            "job_id": job_id,
            "total_bytes_billed": total_bytes_billed,
            "total_bytes_processed": total_bytes_processed,
            "labels": dict(labels),
        }

    def hold_family(self, datasets: list[str], *, retain_hours: int) -> list[dict[str, Any]]:
        """Extend a dataset family's retention hold without enabling partition expiration."""
        client = self._ensure_client()
        expiration_ms = retain_hours * 3_600_000
        expires_at = int(time.time()) + retain_hours * 3_600
        held = []
        for item in datasets:
            project, dataset_id = self._split_dataset(item)
            reference = self._dataset_reference(project, dataset_id)
            try:
                dataset = client.get_dataset(reference)
            except (AttributeError, TypeError):
                dataset = self._new_dataset(project, dataset_id, self.location)
            labels = dict(getattr(dataset, "labels", None) or {})
            labels["glovebox_hold"] = "true"
            labels["glovebox_expires_at"] = str(expires_at)
            dataset.labels = labels
            dataset.default_table_expiration_ms = expiration_ms
            dataset.default_partition_expiration_ms = None
            client.update_dataset(
                dataset,
                ["labels", "default_table_expiration_ms", "default_partition_expiration_ms"],
            )
            held.append(
                {
                    "project": project,
                    "dataset": dataset_id,
                    "default_table_expiration_ms": expiration_ms,
                    "default_partition_expiration_ms": None,
                    "expires_at": expires_at,
                    "hold": True,
                }
            )
        return held

    def teardown_family(self, datasets: list[str], *, delete_contents: bool = True) -> list[str]:
        """Delete every dataset in a family, tolerating datasets that are already gone."""
        client = self._ensure_client()
        deleted = []
        for item in datasets:
            project, dataset_id = self._split_dataset(item)
            client.delete_dataset(
                self._dataset_reference(project, dataset_id),
                delete_contents=delete_contents,
                not_found_ok=True,
            )
            deleted.append(dataset_id)
        return deleted

    def sweep_orphans(
        self,
        prefix: str,
        max_age_minutes: int,
        *,
        dry_run: bool = True,
        respect_holds: bool = True,
        now_epoch: int | None = None,
    ) -> dict[str, list[str]]:
        """Dry-run or execute deletion of expired sandbox datasets matching a strict prefix."""
        if not _SWEEP_PREFIX.fullmatch(prefix):
            raise ValueError(f"unsafe orphan sweep prefix: {prefix!r}")
        if max_age_minutes < 1:
            raise ValueError("max_age_minutes must be at least 1")
        client = self._ensure_client()
        now = int(time.time()) if now_epoch is None else now_epoch
        result: dict[str, list[str]] = {"candidates": [], "deleted": [], "held": []}

        try:
            listed = client.list_datasets(project=self.project)
        except TypeError:
            listed = client.list_datasets()

        for item in listed:
            dataset_id = _first_value(item, "dataset_id", "datasetId")
            if dataset_id is None and _value(item, "reference") is not None:
                dataset_id = _value(_value(item, "reference"), "dataset_id")
            if not dataset_id or not str(dataset_id).startswith(prefix):
                continue
            dataset_id = str(dataset_id)
            project = _first_value(item, "project") or self.project
            try:
                item = client.get_dataset(self._dataset_reference(str(project), dataset_id))
            except AttributeError:
                pass
            except Exception as exc:
                if "NotFound" not in type(exc).__name__ and not isinstance(exc, KeyError):
                    raise
                continue
            labels = dict(_value(item, "labels", None) or {})
            expires_at = _epoch_seconds(labels.get("glovebox_expires_at"))
            created_at = _epoch_seconds(
                _first_value(item, "created", "creation_time", "created_at", "created_ms")
            )
            hold_active = (
                respect_holds
                and labels.get("glovebox_hold") == "true"
                and expires_at is not None
                and expires_at > now
            )
            if hold_active:
                result["held"].append(dataset_id)
                continue

            age_expired = created_at is not None and created_at + max_age_minutes * 60 <= now
            expiration_expired = expires_at is not None and expires_at <= now
            if not (age_expired or expiration_expired):
                continue

            result["candidates"].append(dataset_id)
            if not dry_run:
                client.delete_dataset(
                    self._dataset_reference(str(project), dataset_id),
                    delete_contents=True,
                    not_found_ok=True,
                )
                result["deleted"].append(dataset_id)
        return result

    def reconcile_jobs(
        self,
        run_id: str,
        *,
        allowed_namespaces: set[str],
        region: str = "region-us",
    ) -> dict[str, Any]:
        """Aggregate labeled job cost and flag reads outside declared namespaces."""
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"invalid run identifier for job reconciliation: {run_id!r}")
        if not _REGION.fullmatch(region):
            raise ValueError(f"invalid BigQuery job region: {region!r}")
        client = self._ensure_client()
        label_run_id = _sanitize_bq_label(run_id)
        sql = f"""
SELECT job_id, total_bytes_billed, total_bytes_processed, referenced_tables
FROM `{region}`.INFORMATION_SCHEMA.JOBS
WHERE EXISTS (
  SELECT 1
  FROM UNNEST(labels) AS label
  WHERE label.key = 'glovebox_run_id' AND label.value = '{label_run_id}'
)
"""
        query_result = client.query(sql)
        rows = query_result.result() if hasattr(query_result, "result") else query_result

        total_bytes_billed = 0
        total_bytes_processed = 0
        query_count = 0
        undeclared: set[str] = set()
        for row in rows:
            total_bytes_billed += int(
                _first_value(row, "total_bytes_billed", "totalBytesBilled") or 0
            )
            total_bytes_processed += int(
                _first_value(row, "total_bytes_processed", "totalBytesProcessed") or 0
            )
            query_count += int(_first_value(row, "query_count", "queryCount") or 1)
            references = (
                _first_value(row, "referenced_tables", "referencedTables", "references") or []
            )
            for reference in references:
                dataset = _first_value(reference, "dataset_id", "datasetId", "dataset")
                project = _first_value(reference, "project_id", "projectId", "project")
                if dataset is None:
                    continue
                dataset = str(dataset)
                qualified = f"{project}.{dataset}" if project else dataset
                if dataset not in allowed_namespaces and qualified not in allowed_namespaces:
                    undeclared.add(qualified)
        return {
            "total_bytes_billed": total_bytes_billed,
            "total_bytes_processed": total_bytes_processed,
            "query_count": query_count,
            "undeclared_namespaces": sorted(undeclared),
        }

    def _query_job_config(
        self, *, max_bytes_billed: int | None, labels: dict[str, str]
    ) -> Any:
        bigquery = self._sdk_bigquery()
        if bigquery is not None:
            return bigquery.QueryJobConfig(
                maximum_bytes_billed=max_bytes_billed,
                labels=labels,
            )
        return SimpleNamespace(maximum_bytes_billed=max_bytes_billed, labels=dict(labels))

    def _ensure_client(self) -> Any:
        if self._client is None:
            from google.cloud import bigquery

            self._client = bigquery.Client(project=self.project, location=self.location)
            self.project = self.project or getattr(self._client, "project", None)
        return self._client

    def _sdk_bigquery(self) -> Any | None:
        if self._client is not None and not type(self._client).__module__.startswith(
            "google.cloud.bigquery"
        ):
            return None
        try:
            from google.cloud import bigquery
        except ImportError:
            return None
        return bigquery

    def _split_dataset(self, dataset: str) -> tuple[str, str]:
        value = str(dataset)
        if "." in value:
            project, dataset_id = value.rsplit(".", 1)
        else:
            project, dataset_id = self.project, value
        if not project or not dataset_id:
            raise ValueError(f"BigQuery dataset requires project and dataset id: {dataset!r}")
        return str(project), str(dataset_id)

    def _dataset_reference(self, project: str, dataset_id: str) -> Any:
        bigquery = self._sdk_bigquery()
        if bigquery is not None:
            return bigquery.DatasetReference(project, dataset_id)
        return SimpleNamespace(project=project, dataset_id=dataset_id)

    def _new_dataset(self, project: str, dataset_id: str, location: str | None) -> Any:
        reference = self._dataset_reference(project, dataset_id)
        bigquery = self._sdk_bigquery()
        if bigquery is not None:
            dataset = bigquery.Dataset(reference)
        else:
            dataset = SimpleNamespace(
                project=project,
                dataset_id=dataset_id,
                reference=reference,
                access_entries=[],
            )
        dataset.location = location
        return dataset

    def _access_entry(self, principal: str) -> Any:
        entity_type = "userByEmail"
        entity_id = principal
        for prefix, kind in (
            ("user:", "userByEmail"),
            ("serviceAccount:", "userByEmail"),
            ("group:", "groupByEmail"),
            ("domain:", "domain"),
        ):
            if principal.startswith(prefix):
                entity_type = kind
                entity_id = principal.removeprefix(prefix)
                break
        bigquery = self._sdk_bigquery()
        if bigquery is not None:
            return bigquery.AccessEntry("roles/bigquery.dataEditor", entity_type, entity_id)
        return SimpleNamespace(
            role="roles/bigquery.dataEditor", entity_type=entity_type, entity_id=entity_id
        )


class BigQueryEngineAdapter(CloudCarveOutAdapter):
    """BigQuery dataset clone/hybrid planner with cost and TTL guardrails."""

    engine_name = "bigquery"
    default_orphan_prefix = "_sandbox_"

    def __init__(
        self,
        profile: Profile,
        *,
        run_id: str | None = None,
        template_vars: dict[str, Any] | None = None,
        executor: BigQueryExecutor | None = None,
    ) -> None:
        super().__init__(profile, run_id=run_id, template_vars=template_vars)
        self.executor = executor
        self.last_query_metadata: dict[str, Any] = {}

    @classmethod
    def from_profile(
        cls,
        profile: Profile,
        *,
        run_id: str | None = None,
        template_vars: dict[str, Any] | None = None,
        executor: BigQueryExecutor | None = None,
    ) -> BigQueryEngineAdapter:
        return cls(profile, run_id=run_id, template_vars=template_vars, executor=executor)

    @property
    def project(self) -> str:
        return str(self.engine_options.get("project") or "<project>")

    @property
    def location(self) -> str:
        return str(self.engine_options.get("location") or "<location>")

    @property
    def qualified_dataset(self) -> str:
        return f"{self.project}.{self.target_namespace}"

    @property
    def qualified_datasets(self) -> list[str]:
        return [f"{self.project}.{dataset}" for dataset in self.namespace_family]

    @property
    def executor_datasets(self) -> list[str]:
        if self.project == "<project>":
            return list(self.namespace_family)
        return list(self.qualified_datasets)

    def plan_provision(self) -> list[str]:
        ttl_ms = int(self.profile.ttl_minutes or 0) * 60 * 1000
        sources = self._source_namespaces("sourceDatasets", "sourceNamespaces", "sourceDataset")
        source_text = ", ".join(sources) or "configured baseline datasets"
        steps = []
        for qualified in self.qualified_datasets:
            steps.append(
                f"create ephemeral BigQuery dataset {qualified} in location {self.location} "
                f"with default_table_expiration_ms={ttl_ms} and "
                "default_partition_expiration_ms=NULL "
                "(never expire historical partitions on write)"
            )
        steps.extend(
            [
                f"zero-copy clone or snapshot tables from {source_text} "
                f"into {self.target_namespace}",
                "enforce read-only access to upstream datasets declared in readOnlyNamespaces: "
                f"{self._read_only_namespaces_text()}",
            ]
        )
        limit_parts = self._limit_parts()
        if limit_parts:
            steps.append("enforce BigQuery query and run cost caps " + " ".join(limit_parts))
        else:
            steps.append("enforce host-broker BigQuery cost caps before executing any query")
        return steps

    def plan_teardown(self) -> list[str]:
        steps = [
            f"delete BigQuery dataset {qualified} with deleteContents=true"
            for qualified in self.qualified_datasets
        ]
        steps.append(f"verify no tables or snapshots remain under {self.target_namespace}")
        return steps

    def plan_orphan_sweep(self, prefix: str, max_age_minutes: int) -> list[str]:
        self._validate_sweep_arguments(prefix, max_age_minutes)
        return [
            f"list BigQuery datasets in project {self.project} with dataset_id prefix {prefix}",
            "delete matching datasets older than "
            f"{max_age_minutes} minutes with deleteContents=true",
        ]

    def provision(self) -> EngineState:
        if self.executor is None:
            self._raise_unbound("provision the carve-out")
        location = None if self.location == "<location>" else self.location
        records = self.executor.provision_family(
            self.executor_datasets,
            ttl_minutes=int(self.profile.ttl_minutes or 0),
            git_sha=self.engine_options.get("gitSha") or self.engine_options.get("git_sha"),
            run_id=self.run_id,
            retain_hours=self.retain_hours,
            harness_principal=self.engine_options.get("harnessPrincipal")
            or self.engine_options.get("harness_principal"),
            sandbox_principal=self.engine_options.get("sandboxPrincipal")
            or self.engine_options.get("sandbox_principal"),
            location=location,
            allowed_prefix=self.orphan_prefix,
        )
        return EngineState(
            engine=self.engine_name,
            mode=self.profile.mode,
            ready=True,
            location=self.target_namespace,
            metadata={
                "bound": True,
                "runId": self.run_id,
                "namespaceFamily": list(self.namespace_family),
                "provisioned": records,
            },
        )

    def execute_readonly(self, sql: str) -> list[dict[str, Any]]:
        self.validate_readonly_sql(sql)
        check_namespace_policy(sql, self.namespace_policies)
        if self.executor is None:
            self._raise_unbound("execute read-only SQL")
        self.last_query_metadata = {}
        limits = self.profile.limits
        result = self.executor.execute_readonly(
            sql,
            run_id=self.run_id,
            max_bytes_billed=limits.max_bytes_billed if limits else None,
            timeout_seconds=limits.timeout_seconds if limits else None,
        )
        if isinstance(result, dict) and "rows" in result:
            self.last_query_metadata = {
                "job_id": result.get("job_id"),
                "total_bytes_billed": int(result.get("total_bytes_billed") or 0),
                "total_bytes_processed": int(result.get("total_bytes_processed") or 0),
                "labels": dict(result.get("labels") or {}),
            }
            return list(result["rows"])
        self.last_query_metadata = dict(getattr(self.executor, "last_query_metadata", None) or {})
        return list(result)

    def teardown(self) -> None:
        if self.executor is None:
            self._raise_unbound("tear down the carve-out")
        self.executor.teardown_family(self.executor_datasets, delete_contents=True)

    def hold(self, retain_hours: int | None = None) -> list[dict[str, Any]]:
        if self.executor is None:
            self._raise_unbound("hold the carve-out for extended review")
        hours = retain_hours or self.retain_hours
        if hours is None or hours < 1:
            raise ValueError("retain_hours must be at least 1")
        return self.executor.hold_family(self.executor_datasets, retain_hours=hours)

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        self._validate_sweep_arguments(prefix, max_age_minutes)
        if self.executor is None:
            self._raise_unbound("sweep orphaned cloud namespaces")
        result = self.executor.sweep_orphans(prefix, max_age_minutes, dry_run=False)
        return result["deleted"]

    def status(self) -> EngineState:
        state = super().status()
        if self.executor is None:
            return state
        metadata = dict(state.metadata)
        metadata["bound"] = True
        return EngineState(
            engine=state.engine,
            mode=state.mode,
            ready=state.ready,
            location=state.location,
            metadata=metadata,
        )
