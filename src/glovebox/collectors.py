"""Concrete host-side collectors for read-only upstream operational snapshots."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Protocol

from glovebox.manifest import UpstreamSnapshot
from glovebox.protocols.snapshot import SnapshotArtifact, UpstreamSnapshotCollector

REDACTED = "[REDACTED]"
DEFAULT_REDACT_FIELDS = [
    "conf.api_key",
    "conf.token",
    "conf.password",
    "credentials.password",
    "credentials.token",
    "credentials.private_key",
    "headers.authorization",
    "api_key",
    "authorization",
    "*password*",
    "*secret*",
    "*token*",
]


class HttpClient(Protocol):
    """Small injectable HTTP contract used by the collectors."""

    def __call__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, dict[str, str], bytes]:
        """Perform one request and return status, response headers, and response bytes."""


def urllib_http_client(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
) -> tuple[int, dict[str, str], bytes]:
    """Default zero-dependency HTTP client backed by ``urllib.request``."""

    request = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), error.read()


def _path_matches(path: str, key: str, pattern: str) -> bool:
    path = path.lower()
    key = key.lower()
    pattern = pattern.lower()
    if "." in pattern:
        if fnmatchcase(path, pattern):
            return True
        path_parts = path.split(".")
        pattern_parts = pattern.split(".")
        if len(pattern_parts) > len(path_parts):
            return False
        return fnmatchcase(".".join(path_parts[-len(pattern_parts) :]), pattern)
    return fnmatchcase(key, pattern)


def redact_payload(payload: Any, redact_fields: list[str]) -> Any:
    """Return a copy of ``payload`` with dotted, leaf, and wildcard keys masked.

    Dotted patterns such as ``conf.api_key`` match at that path or below enclosing
    list/dict structure. Patterns without dots match leaf keys and may use glob
    wildcards such as ``*secret*``. Input objects are never mutated.
    """

    patterns = [str(field) for field in redact_fields if str(field).strip()]

    def walk(value: Any, path: tuple[str, ...]) -> Any:
        if isinstance(value, dict):
            redacted: dict[Any, Any] = {}
            key_value_entry = False
            if isinstance(value.get("key"), str) and "value" in value:
                entry_name = str(value["key"])
                entry_path = ".".join((*path, entry_name))
                key_value_entry = any(
                    _path_matches(entry_path, entry_name, pattern) for pattern in patterns
                )
            for key, item in value.items():
                key_text = str(key)
                child_path = (*path, key_text)
                dotted_path = ".".join(child_path)
                if key_value_entry and key == "value":
                    redacted[key] = REDACTED
                elif key_value_entry and key == "key":
                    redacted[key] = item
                elif any(_path_matches(dotted_path, key_text, pattern) for pattern in patterns):
                    redacted[key] = REDACTED
                else:
                    redacted[key] = walk(item, child_path)
            return redacted
        if isinstance(value, list):
            return [walk(item, path) for item in value]
        return value

    return walk(payload, ())


def write_readonly_snapshot(target_path: Path, data: Any) -> SnapshotArtifact:
    """Write canonical JSON or exact bytes atomically and mark the file read-only.

    Parent directories intentionally remain owner-writable so cache teardown can
    chmod and remove snapshot files without special privileges.
    """

    target_path = Path(target_path)
    if isinstance(data, Path):
        payload = data.read_bytes()
    elif isinstance(data, bytes | bytearray | memoryview):
        payload = bytes(data)
    else:
        payload = json.dumps(
            data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        dir=target_path.parent, prefix=f".{target_path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as temporary_file:
            temporary_file.write(payload)
        os.chmod(temporary_name, 0o444)
        os.replace(temporary_name, target_path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary_name)
        raise

    return SnapshotArtifact(
        snapshot_id=target_path.stem,
        source=target_path.parent.name,
        path=target_path,
        collected_at=datetime.now(UTC),
        metadata={"sha256": hashlib.sha256(payload).hexdigest(), "size_bytes": len(payload)},
    )


def _read_json_object(raw: bytes, description: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{description} did not return valid JSON") from error
    if not isinstance(value, dict):
        raise ValueError(f"{description} did not return a JSON object")
    return value


def _request_json(
    http_client: HttpClient,
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    description: str,
) -> tuple[dict[str, str], dict[str, Any]]:
    status, response_headers, response_body = http_client(method, url, headers, body)
    if status < 200 or status >= 300:
        raise ValueError(f"{description} request failed with HTTP status {status}")
    return response_headers, _read_json_object(response_body, description)


def _first_config(config: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in config and config[name] is not None:
            return config[name]
    return default


def _required_config(config: dict[str, Any], *names: str) -> Any:
    value = _first_config(config, *names)
    if value in (None, ""):
        raise ValueError(f"snapshot config requires one of: {', '.join(names)}")
    return value


def _secret_from_config(
    config: dict[str, Any],
    direct_names: tuple[str, ...],
    env_names: tuple[str, ...],
    default_env: str | None = None,
) -> str | None:
    direct = _first_config(config, *direct_names)
    if direct:
        return str(direct)
    env_name = _first_config(config, *env_names, default=default_env)
    if env_name:
        return os.environ.get(str(env_name))
    return None


def _merged_redact_fields(config: UpstreamSnapshot) -> list[str]:
    return list(dict.fromkeys([*DEFAULT_REDACT_FIELDS, *config.redact_fields]))


def _snapshot_file(config: UpstreamSnapshot, default_name: str) -> Path:
    mount_path = Path(config.mount_path)
    if mount_path.suffix:
        return mount_path
    return mount_path / default_name


def _artifact(
    written: SnapshotArtifact,
    config: UpstreamSnapshot,
    metadata: dict[str, Any] | None = None,
) -> SnapshotArtifact:
    merged_metadata = dict(written.metadata)
    if metadata:
        merged_metadata.update(metadata)
    return replace(written, snapshot_id=config.id, source=config.source, metadata=merged_metadata)


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class _CollectorBase(UpstreamSnapshotCollector):
    def redact(self, payload: dict[str, Any], fields: list[str]) -> dict[str, Any]:
        return redact_payload(payload, fields)

    def write_readonly_cache(
        self, artifacts: list[SnapshotArtifact], destination: Path
    ) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        for artifact in artifacts:
            if artifact.path.is_file():
                write_readonly_snapshot(
                    destination / artifact.path.name, artifact.path.read_bytes()
                )
        return destination


class Airflow3SnapshotCollector(_CollectorBase):
    """Read-only collector for the Airflow 3 JWT-authenticated REST API."""

    def __init__(self, http_client: HttpClient | None = None) -> None:
        self.http_client = http_client or urllib_http_client

    def collect(self, config: UpstreamSnapshot) -> list[SnapshotArtifact]:
        options = config.config
        base_url = str(_required_config(options, "base_url", "baseUrl")).rstrip("/")
        token = _secret_from_config(
            options,
            ("token", "access_token", "accessToken"),
            ("token_env", "tokenEnv"),
            "AIRFLOW_API_TOKEN",
        )
        if not token:
            username = _secret_from_config(
                options, ("username",), ("username_env", "usernameEnv"), "AIRFLOW_USERNAME"
            )
            password = _secret_from_config(
                options, ("password",), ("password_env", "passwordEnv"), "AIRFLOW_PASSWORD"
            )
            if not username or not password:
                raise ValueError(
                    "Airflow snapshot collection requires a token or username/password credentials"
                )
            auth_body = json.dumps({"username": username, "password": password}).encode("utf-8")
            _, auth_payload = _request_json(
                self.http_client,
                "POST",
                f"{base_url}/auth/token",
                {"Accept": "application/json", "Content-Type": "application/json"},
                auth_body,
                "Airflow token",
            )
            token_value = _first_config(
                auth_payload, "access_token", "accessToken", "token", "jwt"
            )
            if not token_value:
                raise ValueError("Airflow token response did not contain an access token")
            token = str(token_value)

        dag_ids_value = _first_config(options, "dag_ids", "dagIds")
        if dag_ids_value is None:
            single_dag = _first_config(options, "dag_id", "dagId")
            dag_ids_value = [single_dag] if single_dag else []
        if isinstance(dag_ids_value, str):
            dag_ids = [dag_ids_value]
        else:
            dag_ids = [str(dag_id) for dag_id in dag_ids_value]
        if not dag_ids:
            raise ValueError("Airflow snapshot config requires dag_id or dag_ids")

        max_items = config.max_items or int(_first_config(options, "limit", default=25))
        headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
        lookback_cutoff = (
            datetime.now(UTC) - timedelta(hours=config.lookback_hours)
            if config.lookback_hours
            else None
        )
        include_task_instances = bool(
            _first_config(options, "include_task_instances", "includeTaskInstances", default=True)
        )
        state_values = _first_config(
            options, "task_instance_states", "taskInstanceStates", default=["failed"]
        )
        if isinstance(state_values, str):
            state_values = [state_values]
        task_instance_states = {str(state).lower() for state in state_values}

        dag_runs: list[dict[str, Any]] = []
        for dag_id in dag_ids:
            encoded_dag = urllib.parse.quote(dag_id, safe="")
            dag_runs_url = (
                f"{base_url}/api/v2/dags/{encoded_dag}/dagRuns"
                f"?limit={max_items}&order_by=-logical_date"
            )
            _, payload = _request_json(
                self.http_client, "GET", dag_runs_url, headers, None, "Airflow DAG runs"
            )
            runs_value = _first_config(payload, "dag_runs", "dagRuns", "runs", default=[])
            if isinstance(runs_value, dict):
                runs = list(runs_value.values())
            else:
                runs = list(runs_value or [])
            for run_value in runs[:max_items]:
                if not isinstance(run_value, dict):
                    continue
                run = dict(run_value)
                run_time = _parse_datetime(
                    _first_config(run, "logical_date", "logicalDate", "start_date", "startDate")
                )
                if lookback_cutoff and run_time and run_time < lookback_cutoff:
                    continue
                state = str(run.get("state", "")).lower()
                if include_task_instances and (
                    "*" in task_instance_states or state in task_instance_states
                ):
                    run_id = _first_config(
                        run, "dag_run_id", "dagRunId", "run_id", "runId"
                    )
                    if run_id:
                        encoded_run = urllib.parse.quote(str(run_id), safe="")
                        task_instances_url = (
                            f"{base_url}/api/v2/dags/{encoded_dag}"
                            f"/dagRuns/{encoded_run}/taskInstances"
                        )
                        _, task_payload = _request_json(
                            self.http_client,
                            "GET",
                            task_instances_url,
                            headers,
                            None,
                            "Airflow task instances",
                        )
                        instances = _first_config(
                            task_payload, "task_instances", "taskInstances", default=[]
                        )
                        run["task_instances"] = list(instances or [])
                dag_runs.append(run)

        snapshot_payload = {
            "snapshot_id": config.id,
            "source": config.source,
            "collected_at": datetime.now(UTC).isoformat(),
            "dag_runs": dag_runs,
        }
        redacted = redact_payload(snapshot_payload, _merged_redact_fields(config))
        written = write_readonly_snapshot(_snapshot_file(config, "airflow-runs.json"), redacted)
        return [_artifact(written, config)]


class DagsterSnapshotCollector(_CollectorBase):
    """Read-only collector for Dagster's GraphQL API."""

    _RUNS_QUERY = """
query RecentRuns($limit: Int!) {
  runsOrError(limit: $limit) {
    __typename
    ... on Runs {
      results {
        runId
        pipelineName
        status
        startTime
        endTime
        tags { key value }
        runConfigYaml
        assetMaterializations { assetKey { path } timestamp }
      }
    }
    ... on PythonError { message stack }
  }
}
""".strip()

    _LOGS_QUERY = """
query RunFailureEvents($runId: ID!) {
  logsForRun(runId: $runId) {
    __typename
    ... on EventConnection {
      events {
        __typename
        message
        timestamp
        stepKey
        ... on ExecutionStepFailureEvent {
          stepKey
          message
          error { message stack }
        }
      }
    }
    ... on PythonError { message stack }
  }
}
""".strip()

    def __init__(self, http_client: HttpClient | None = None) -> None:
        self.http_client = http_client or urllib_http_client

    def _graphql(
        self,
        url: str,
        headers: dict[str, str],
        query: str,
        variables: dict[str, Any],
    ) -> dict[str, Any]:
        body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
        _, payload = _request_json(
            self.http_client, "POST", url, headers, body, "Dagster GraphQL"
        )
        if payload.get("errors"):
            raise ValueError("Dagster GraphQL returned errors")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ValueError("Dagster GraphQL response did not contain a data object")
        return data

    def collect(self, config: UpstreamSnapshot) -> list[SnapshotArtifact]:
        options = config.config
        graphql_url = str(_required_config(options, "graphql_url", "graphqlUrl", "url"))
        configured_headers = _first_config(options, "headers", default={}) or {}
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            **{str(key): str(value) for key, value in configured_headers.items()},
        }
        token = _secret_from_config(
            options,
            ("token", "access_token", "accessToken"),
            ("token_env", "tokenEnv"),
            "DAGSTER_CLOUD_API_TOKEN",
        )
        if token and not any(key.lower() == "authorization" for key in headers):
            headers["Authorization"] = f"Bearer {token}"

        max_items = config.max_items or int(_first_config(options, "limit", default=25))
        data = self._graphql(
            graphql_url, headers, self._RUNS_QUERY, {"limit": max_items}
        )
        runs_or_error = data.get("runsOrError")
        if not isinstance(runs_or_error, dict):
            raise ValueError("Dagster GraphQL response did not contain runsOrError")
        if runs_or_error.get("__typename") == "PythonError":
            raise ValueError("Dagster GraphQL could not read recent runs")
        runs_value = runs_or_error.get("results") or runs_or_error.get("runs") or []
        runs = [dict(run) for run in list(runs_value)[:max_items] if isinstance(run, dict)]

        capture_failures = bool(
            _first_config(options, "capture_failure_events", "captureFailureEvents", default=True)
        )
        failure_states_value = _first_config(
            options, "failure_states", "failureStates", default=["FAILURE"]
        )
        if isinstance(failure_states_value, str):
            failure_states_value = [failure_states_value]
        failure_states = {str(state).upper() for state in failure_states_value}

        if capture_failures:
            for run in runs:
                status = str(run.get("status", "")).upper()
                run_id = _first_config(run, "runId", "run_id", "id")
                if status not in failure_states or not run_id:
                    continue
                log_data = self._graphql(
                    graphql_url,
                    headers,
                    self._LOGS_QUERY,
                    {"runId": str(run_id)},
                )
                logs = log_data.get("logsForRun")
                events: list[Any] = []
                if isinstance(logs, dict):
                    events_value = logs.get("events", [])
                    if isinstance(events_value, list):
                        events = events_value
                elif isinstance(logs, list):
                    events = logs
                run["failure_events"] = [
                    event
                    for event in events
                    if isinstance(event, dict)
                    and (
                        event.get("__typename") == "ExecutionStepFailureEvent"
                        or event.get("error") is not None
                    )
                ]

        snapshot_payload = {
            "snapshot_id": config.id,
            "source": config.source,
            "collected_at": datetime.now(UTC).isoformat(),
            "runs": runs,
        }
        redacted = redact_payload(snapshot_payload, _merged_redact_fields(config))
        written = write_readonly_snapshot(_snapshot_file(config, "dagster-runs.json"), redacted)
        return [_artifact(written, config)]


class DbtArtifactsSnapshotCollector(_CollectorBase):
    """Copy pinned dbt artifacts from a host directory or HTTP/presigned URLs."""

    DEFAULT_ARTIFACTS = ["manifest.json", "run_results.json", "catalog.json"]

    def __init__(self, http_client: HttpClient | None = None) -> None:
        self.http_client = http_client or urllib_http_client

    @staticmethod
    def _validate_artifact_name(name: str) -> str:
        path = Path(name)
        if not name or path.is_absolute() or ".." in path.parts:
            raise ValueError(f"unsafe dbt artifact name: {name!r}")
        return name

    @staticmethod
    def _normalize_etag(value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if normalized.startswith("W/"):
            normalized = normalized[2:].strip()
        return normalized.strip('"')

    @staticmethod
    def _pin_for(options: dict[str, Any], artifact_name: str) -> dict[str, Any]:
        pin: dict[str, Any] = {}
        configured_pin = options.get("pin")
        if isinstance(configured_pin, dict):
            artifact_pin = configured_pin.get(artifact_name)
            if isinstance(artifact_pin, dict):
                pin.update(
                    {
                        key: value
                        for key, value in configured_pin.items()
                        if not isinstance(value, dict)
                    }
                )
                pin.update(artifact_pin)
            else:
                pin.update(configured_pin)
        pins = _first_config(options, "pins", "artifact_pins", "artifactPins", default={})
        if isinstance(pins, dict) and isinstance(pins.get(artifact_name), dict):
            pin.update(pins[artifact_name])
        for key in ("expected_etag", "expectedEtag"):
            if options.get(key):
                pin.setdefault("etag", options[key])
        for key in ("expected_sha256", "expectedSha256"):
            if options.get(key):
                pin.setdefault("sha256", options[key])
        return pin

    @staticmethod
    def _pin_value(pin: dict[str, Any], *names: str) -> str | None:
        for name in names:
            value = pin.get(name)
            if value:
                return str(value).lower() if "sha" in name else str(value)
        return None

    @staticmethod
    def _redact_json_bytes(raw: bytes, fields: list[str]) -> bytes:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return raw
        redacted = redact_payload(payload, fields)
        if redacted == payload:
            return raw
        return json.dumps(
            redacted, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")

    def _fetch_artifact(
        self,
        artifact_name: str,
        source_dir: Path | None,
        base_url: str | None,
        artifact_urls: dict[str, str],
        headers: dict[str, str],
    ) -> tuple[bytes, str | None]:
        if source_dir is not None:
            source_path = source_dir / artifact_name
            if not source_path.is_file():
                raise ValueError(f"dbt artifact is missing from source directory: {artifact_name}")
            return source_path.read_bytes(), None

        url = artifact_urls.get(artifact_name)
        if url is None:
            if not base_url:
                raise ValueError(
                    "dbt artifact collection requires source_dir, base_url, or artifact_urls"
                )
            encoded_name = urllib.parse.quote(artifact_name, safe="/")
            url = f"{base_url.rstrip('/')}/{encoded_name}"
        status, response_headers, response_body = self.http_client(
            "GET", url, dict(headers), None
        )
        if status < 200 or status >= 300:
            raise ValueError(f"dbt artifact fetch failed with HTTP status {status}")
        normalized_headers = {
            str(key).lower(): str(value) for key, value in response_headers.items()
        }
        return response_body, normalized_headers.get("etag")

    def collect(self, config: UpstreamSnapshot) -> list[SnapshotArtifact]:
        options = config.config
        artifact_names = [
            self._validate_artifact_name(str(name))
            for name in (config.artifacts or self.DEFAULT_ARTIFACTS)
        ]
        source_dir_value = _first_config(
            options, "source_dir", "sourceDir", "baseline_dir", "baselineDir"
        )
        source_dir = Path(str(source_dir_value)) if source_dir_value else None
        base_url_value = _first_config(options, "base_url", "baseUrl", "uri", "url")
        base_url = str(base_url_value) if base_url_value else None
        configured_urls = _first_config(options, "artifact_urls", "artifactUrls", default={}) or {}
        artifact_urls = {str(key): str(value) for key, value in configured_urls.items()}
        configured_headers = _first_config(options, "headers", default={}) or {}
        headers = {str(key): str(value) for key, value in configured_headers.items()}
        if source_dir is None and not base_url and not artifact_urls:
            raise ValueError(
                "dbt artifact collection requires source_dir, base_url, or artifact_urls"
            )

        fetched: list[tuple[str, bytes, str | None, str]] = []
        redact_fields = _merged_redact_fields(config)
        for artifact_name in artifact_names:
            raw, etag = self._fetch_artifact(
                artifact_name, source_dir, base_url, artifact_urls, headers
            )
            source_sha256 = hashlib.sha256(raw).hexdigest()
            pin = self._pin_for(options, artifact_name)
            expected_sha256 = self._pin_value(
                pin, "sha256", "sha", "expected_sha256", "expectedSha256"
            )
            if expected_sha256 and source_sha256.lower() != expected_sha256.lower():
                raise ValueError(f"sha256 pin mismatch for dbt artifact {artifact_name}")
            expected_etag = self._pin_value(pin, "etag", "expected_etag", "expectedEtag")
            if expected_etag and source_dir is None:
                actual_etag = self._normalize_etag(etag)
                expected_normalized = self._normalize_etag(expected_etag)
                if actual_etag is None or actual_etag != expected_normalized:
                    raise ValueError(f"ETag pin mismatch for dbt artifact {artifact_name}")
            written_bytes = self._redact_json_bytes(raw, redact_fields)
            fetched.append((artifact_name, written_bytes, etag, source_sha256))

        mount_path = Path(config.mount_path)
        mount_path.mkdir(parents=True, exist_ok=True)
        artifacts: list[SnapshotArtifact] = []
        index_entries: list[dict[str, Any]] = []
        for artifact_name, payload, etag, source_sha256 in fetched:
            target_path = mount_path / artifact_name
            written = write_readonly_snapshot(target_path, payload)
            written_sha256 = str(written.metadata["sha256"])
            entry: dict[str, Any] = {
                "artifact": artifact_name,
                "sha256": written_sha256,
                "etag": etag,
                "size_bytes": len(payload),
            }
            if written_sha256 != source_sha256:
                entry["source_sha256"] = source_sha256
            index_entries.append(entry)
            artifacts.append(_artifact(written, config, dict(entry)))

        index_payload = {
            "snapshot_id": config.id,
            "source": config.source,
            "collected_at": datetime.now(UTC).isoformat(),
            "artifacts": index_entries,
        }
        index_written = write_readonly_snapshot(mount_path / "snapshot_index.json", index_payload)
        artifacts.append(_artifact(index_written, config))
        return artifacts


@dataclass(frozen=True)
class SnapshotAttestation:
    """Integrity and freshness attestation for a collected upstream snapshot."""

    snapshot_id: str
    source: str
    collected_at: str
    artifacts: dict[str, str]
    max_staleness_seconds: int | None = None
    digest: str = ""


def _attestation_digest(payload: Mapping[str, Any]) -> str:
    """SHA-256 over the canonical JSON of an attestation, excluding ``digest``."""

    material = {key: value for key, value in payload.items() if key != "digest"}
    canonical = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_snapshot_attestation(
    snapshot: UpstreamSnapshot,
    artifacts: Sequence[SnapshotArtifact],
    *,
    collected_at: datetime | None = None,
    max_staleness_seconds: int | None = None,
) -> dict[str, Any]:
    """Build a signed-by-digest freshness attestation for snapshot artifacts."""

    max_staleness = (
        max_staleness_seconds
        if max_staleness_seconds is not None
        else getattr(snapshot, "max_staleness_seconds", None)
    )

    artifact_digests: dict[str, str] = {}
    timestamps: list[datetime] = []
    for artifact in artifacts:
        digest = artifact.metadata.get("sha256")
        if not digest:
            digest = hashlib.sha256(artifact.path.read_bytes()).hexdigest()
        artifact_digests[artifact.path.name] = str(digest)
        if artifact.collected_at is not None:
            collected = artifact.collected_at
            if collected.tzinfo is None:
                collected = collected.replace(tzinfo=UTC)
            timestamps.append(collected)

    if collected_at is not None:
        moment = collected_at
    elif timestamps:
        moment = min(timestamps)
    else:
        moment = datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    collected_at_iso = moment.astimezone(UTC).isoformat()

    payload: dict[str, Any] = {
        "snapshot_id": snapshot.id,
        "source": snapshot.source,
        "collected_at": collected_at_iso,
        "artifacts": artifact_digests,
        "max_staleness_seconds": max_staleness,
        "digest": "",
    }
    payload["digest"] = _attestation_digest(payload)
    return payload


def write_snapshot_attestation(
    target_dir: str | Path,
    attestation: Mapping[str, Any],
    *,
    filename: str = "snapshot-attestation.json",
) -> Path:
    """Write an attestation as a canonical read-only JSON file."""

    target_path = Path(target_dir) / filename
    write_readonly_snapshot(target_path, dict(attestation))
    return target_path


def verify_snapshot_attestation(
    attestation: Mapping[str, Any],
    *,
    max_age_seconds: int | None = None,
    now_utc: datetime | None = None,
    base_dir: str | Path | None = None,
) -> list[str]:
    """Verify attestation integrity, freshness, and on-disk artifact hashes.

    Returns a list of error strings; an empty list means the attestation is valid.
    """

    errors: list[str] = []
    for required in ("snapshot_id", "source", "collected_at", "artifacts", "digest"):
        if required not in attestation or attestation.get(required) in (None, ""):
            if required == "artifacts" and attestation.get(required) == {}:
                continue
            errors.append(f"Missing required attestation field: {required}")

    if attestation.get("digest") != _attestation_digest(attestation):
        errors.append("Attestation digest mismatch — attestation was tampered")

    now = now_utc or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    collected_raw = attestation.get("collected_at")
    collected: datetime | None = None
    if isinstance(collected_raw, str) and collected_raw:
        try:
            collected = datetime.fromisoformat(collected_raw.replace("Z", "+00:00"))
        except ValueError:
            collected = None
        if collected is not None and collected.tzinfo is None:
            collected = collected.replace(tzinfo=UTC)
    if collected is None:
        errors.append(f"Unparseable collected_at timestamp: {collected_raw!r}")
    else:
        age_seconds = (now - collected).total_seconds()
        if age_seconds < -300:
            errors.append(
                f"Attestation collected_at is {abs(age_seconds):.0f}s in the future — clock anomaly"
            )
        ttls = [
            ttl
            for ttl in (attestation.get("max_staleness_seconds"), max_age_seconds)
            if ttl is not None
        ]
        if ttls:
            effective_ttl = min(ttls)
            if age_seconds > effective_ttl:
                errors.append(
                    f"Snapshot attestation is stale: age {age_seconds:.0f}s exceeds "
                    f"max staleness {effective_ttl}s"
                )

    if base_dir is not None and isinstance(attestation.get("artifacts"), Mapping):
        base = Path(base_dir)
        for name, digest in attestation["artifacts"].items():
            artifact_path = base / str(name)
            if not artifact_path.is_file():
                errors.append(f"Attested artifact is missing on disk: {name}")
                continue
            actual = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
            if actual != str(digest):
                errors.append(f"Artifact hash mismatch for {name}: on-disk content was modified")

    return errors


def get_snapshot_collector(
    snapshot: UpstreamSnapshot, *, http_client: HttpClient | None = None
) -> UpstreamSnapshotCollector:
    """Return the concrete collector for a manifest upstream snapshot definition."""

    collectors = {
        "airflow-runs": Airflow3SnapshotCollector,
        "dagster-runs": DagsterSnapshotCollector,
        "dbt-artifacts": DbtArtifactsSnapshotCollector,
    }
    try:
        collector_type = collectors[snapshot.source]
    except KeyError as error:
        raise ValueError(
            f"no snapshot collector is implemented for source {snapshot.source!r}"
        ) from error
    return collector_type(http_client=http_client)
