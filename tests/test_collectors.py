import hashlib
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from glovebox.collectors import (
    Airflow3SnapshotCollector,
    DagsterSnapshotCollector,
    DbtArtifactsSnapshotCollector,
    build_snapshot_attestation,
    get_snapshot_collector,
    redact_payload,
    verify_snapshot_attestation,
    write_readonly_snapshot,
    write_snapshot_attestation,
)
from glovebox.manifest import UpstreamSnapshot


def json_bytes(payload: dict) -> bytes:
    return json.dumps(payload).encode("utf-8")


def make_snapshot(
    source: str,
    mount_path: Path,
    *,
    config: dict | None = None,
    artifacts: list[str] | None = None,
    max_items: int | None = None,
    redact_fields: list[str] | None = None,
) -> UpstreamSnapshot:
    data = {
        "id": "test-snapshot",
        "source": source,
        "mountPath": str(mount_path),
        "config": config or {},
    }
    if artifacts is not None:
        data["artifacts"] = artifacts
    if max_items is not None:
        data["maxItems"] = max_items
    if redact_fields is not None:
        data["redactFields"] = redact_fields
    return UpstreamSnapshot.model_validate(data)


def file_mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_redact_payload_supports_dotted_paths_lists_wildcards_and_does_not_mutate() -> None:
    original = {
        "conf": {"api_key": "root-api-secret", "safe": "visible"},
        "runs": [
            {"conf": {"api_key": "nested-api-secret"}, "token": "nested-token"},
            {"client_secret": "wildcard-secret", "details": {"password": "nested-password"}},
        ],
        "headers": {"authorization": "Bearer header-secret"},
    }

    redacted = redact_payload(
        original,
        ["conf.api_key", "token", "*secret*", "*password*", "headers.authorization"],
    )

    assert original["conf"]["api_key"] == "root-api-secret"
    assert original["runs"][0]["token"] == "nested-token"
    assert redacted["conf"] == {"api_key": "[REDACTED]", "safe": "visible"}
    assert redacted["runs"][0]["conf"]["api_key"] == "[REDACTED]"
    assert redacted["runs"][0]["token"] == "[REDACTED]"
    assert redacted["runs"][1]["client_secret"] == "[REDACTED]"
    assert redacted["runs"][1]["details"]["password"] == "[REDACTED]"
    assert redacted["headers"]["authorization"] == "[REDACTED]"
    assert redact_payload({"runs": [{"conf": {"token": "nested"}}]}, ["conf.*"]) == {
        "runs": [{"conf": {"token": "[REDACTED]"}}]
    }

    serialized = json.dumps(redacted)
    for leaked in (
        "root-api-secret",
        "nested-api-secret",
        "nested-token",
        "wildcard-secret",
        "nested-password",
        "header-secret",
    ):
        assert leaked not in serialized


def test_write_readonly_snapshot_writes_canonical_json_digest_size_and_mode(tmp_path: Path) -> None:
    payload = {"z": 2, "a": {"nested": True}}
    target = tmp_path / "nested" / "snapshot.json"

    artifact = write_readonly_snapshot(target, payload)

    expected = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert target.read_bytes() == expected
    assert artifact.metadata["sha256"] == hashlib.sha256(expected).hexdigest()
    assert artifact.metadata["size_bytes"] == len(expected)
    assert file_mode(target) == 0o444


def test_airflow_collector_uses_jwt_v2_api_fetches_failed_tasks_and_redacts(
    tmp_path: Path,
) -> None:
    calls = []

    def fake_http_client(method, url, headers, body):
        calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        if url == "https://airflow.example/auth/token":
            assert method == "POST"
            assert json.loads(body.decode("utf-8")) == {
                "username": "airflow-user",
                "password": "airflow-password",
            }
            return 200, {}, json_bytes({"access_token": "jwt-token"})
        if url == (
            "https://airflow.example/api/v2/dags/example_dag/dagRuns"
            "?limit=2&order_by=-logical_date"
        ):
            assert method == "GET"
            assert headers["Authorization"] == "Bearer jwt-token"
            return 200, {}, json_bytes(
                {
                    "dag_runs": [
                        {
                            "dag_run_id": "run-success",
                            "state": "success",
                            "conf": {"api_key": "success-api-secret"},
                        },
                        {
                            "dag_run_id": "run-failed",
                            "state": "failed",
                            "conf": {"token": "failed-token-secret", "password": "failed-password"},
                        },
                    ]
                }
            )
        if url == (
            "https://airflow.example/api/v2/dags/example_dag"
            "/dagRuns/run-failed/taskInstances"
        ):
            assert headers["Authorization"] == "Bearer jwt-token"
            return 200, {}, json_bytes(
                {
                    "task_instances": [
                        {
                            "task_id": "extract",
                            "state": "failed",
                            "conf": {"password": "task-password"},
                        }
                    ]
                }
            )
        raise AssertionError(f"unexpected request: {method} {url}")

    target = tmp_path / "airflow-runs.json"
    snapshot = make_snapshot(
        "airflow-runs",
        target,
        max_items=2,
        config={
            "base_url": "https://airflow.example",
            "username": "airflow-user",
            "password": "airflow-password",
            "dag_ids": ["example_dag"],
        },
    )

    artifacts = Airflow3SnapshotCollector(http_client=fake_http_client).collect(snapshot)

    assert len(artifacts) == 1
    assert [call["method"] for call in calls] == ["POST", "GET", "GET"]
    assert calls[0]["url"].endswith("/auth/token")
    assert calls[2]["url"].endswith("/dagRuns/run-failed/taskInstances")
    output = json.loads(target.read_text(encoding="utf-8"))
    assert len(output["dag_runs"]) == 2
    assert output["dag_runs"][1]["task_instances"][0]["task_id"] == "extract"
    assert output["dag_runs"][0]["conf"]["api_key"] == "[REDACTED]"
    assert output["dag_runs"][1]["conf"]["token"] == "[REDACTED]"
    assert output["dag_runs"][1]["conf"]["password"] == "[REDACTED]"
    serialized = json.dumps(output)
    for secret in (
        "jwt-token",
        "airflow-password",
        "success-api-secret",
        "failed-token-secret",
        "failed-password",
        "task-password",
    ):
        assert secret not in serialized
    assert file_mode(target) == 0o444
    assert artifacts[0].metadata["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()


def test_airflow_collector_accepts_presupplied_token_without_auth_request(tmp_path: Path) -> None:
    calls = []

    def fake_http_client(method, url, headers, body):
        calls.append(url)
        assert headers["Authorization"] == "Bearer supplied-token"
        return 200, {}, json_bytes({"dag_runs": []})

    target = tmp_path / "airflow-runs.json"
    snapshot = make_snapshot(
        "airflow-runs",
        target,
        config={
            "base_url": "https://airflow.example",
            "token": "supplied-token",
            "dag_id": "example_dag",
        },
    )

    Airflow3SnapshotCollector(http_client=fake_http_client).collect(snapshot)

    assert len(calls) == 1
    assert "/auth/token" not in calls[0]
    assert "/api/v2/dags/example_dag/dagRuns" in calls[0]


def test_dagster_collector_captures_failed_step_events_and_redacts_tags_and_config(
    tmp_path: Path,
) -> None:
    queries = []

    def fake_http_client(method, url, headers, body):
        assert method == "POST"
        assert url == "https://dagster.example/graphql"
        assert headers["Authorization"] == "Bearer dagster-token"
        request = json.loads(body.decode("utf-8"))
        queries.append(request)
        if "runsOrError" in request["query"]:
            assert request["variables"] == {"limit": 2}
            return 200, {}, json_bytes(
                {
                    "data": {
                        "runsOrError": {
                            "__typename": "Runs",
                            "results": [
                                {
                                    "runId": "run-1",
                                    "pipelineName": "pipeline",
                                    "status": "FAILURE",
                                    "tags": [
                                        {"key": "owner", "value": "data"},
                                        {"key": "api_token", "value": "tag-secret"},
                                    ],
                                    "config": {"password": "config-secret", "safe": True},
                                },
                                {
                                    "runId": "run-2",
                                    "pipelineName": "pipeline",
                                    "status": "SUCCESS",
                                    "tags": [],
                                },
                            ],
                        }
                    }
                }
            )
        if "logsForRun" in request["query"]:
            assert request["variables"] == {"runId": "run-1"}
            return 200, {}, json_bytes(
                {
                    "data": {
                        "logsForRun": {
                            "events": [
                                {
                                    "__typename": "ExecutionStepFailureEvent",
                                    "stepKey": "extract",
                                    "message": "extract failed",
                                    "error": {"message": "boom", "stack": ["frame"]},
                                },
                                {"__typename": "ExecutionStepStartEvent", "message": "started"},
                            ]
                        }
                    }
                }
            )
        raise AssertionError("unexpected GraphQL query")

    target = tmp_path / "dagster-runs.json"
    snapshot = make_snapshot(
        "dagster-runs",
        target,
        max_items=2,
        config={"graphql_url": "https://dagster.example/graphql", "token": "dagster-token"},
    )

    DagsterSnapshotCollector(http_client=fake_http_client).collect(snapshot)

    assert len(queries) == 2
    output = json.loads(target.read_text(encoding="utf-8"))
    failed_run = output["runs"][0]
    assert failed_run["failure_events"] == [
        {
            "__typename": "ExecutionStepFailureEvent",
            "stepKey": "extract",
            "message": "extract failed",
            "error": {"message": "boom", "stack": ["frame"]},
        }
    ]
    assert failed_run["tags"][1]["value"] == "[REDACTED]"
    assert failed_run["config"]["password"] == "[REDACTED]"
    assert "failure_events" not in output["runs"][1]
    serialized = json.dumps(output)
    assert "tag-secret" not in serialized
    assert "config-secret" not in serialized
    assert "dagster-token" not in serialized
    assert file_mode(target) == 0o444


def test_dbt_collector_copies_local_artifacts_writes_sha_index_and_readonly_modes(
    tmp_path: Path,
) -> None:
    source = tmp_path / "baseline"
    source.mkdir()
    manifest_bytes = b'{"nodes":{"model.example":{}},"metadata":{"dbt_version":"1.8"}}'
    run_results_bytes = b'{"results":[{"status":"success"}]}'
    (source / "manifest.json").write_bytes(manifest_bytes)
    (source / "run_results.json").write_bytes(run_results_bytes)
    mount = tmp_path / "snapshots" / "dbt"
    snapshot = make_snapshot(
        "dbt-artifacts",
        mount,
        artifacts=["manifest.json", "run_results.json"],
        config={"source_dir": str(source)},
    )

    artifacts = DbtArtifactsSnapshotCollector().collect(snapshot)

    assert (mount / "manifest.json").read_bytes() == manifest_bytes
    assert (mount / "run_results.json").read_bytes() == run_results_bytes
    assert file_mode(mount / "manifest.json") == 0o444
    assert file_mode(mount / "run_results.json") == 0o444
    assert file_mode(mount / "snapshot_index.json") == 0o444
    index = json.loads((mount / "snapshot_index.json").read_text(encoding="utf-8"))
    entries = {entry["artifact"]: entry for entry in index["artifacts"]}
    assert entries["manifest.json"]["sha256"] == hashlib.sha256(manifest_bytes).hexdigest()
    assert entries["manifest.json"]["size_bytes"] == len(manifest_bytes)
    assert entries["run_results.json"]["sha256"] == hashlib.sha256(run_results_bytes).hexdigest()
    assert len(artifacts) == 3


def test_dbt_collector_redacts_sensitive_json_fields_before_caching(tmp_path: Path) -> None:
    source = tmp_path / "baseline"
    source.mkdir()
    (source / "manifest.json").write_text(
        json.dumps({"credentials": {"password": "db-password", "user": "db-user"}}),
        encoding="utf-8",
    )
    mount = tmp_path / "snapshots" / "dbt"
    snapshot = make_snapshot(
        "dbt-artifacts",
        mount,
        artifacts=["manifest.json"],
        config={"source_dir": str(source)},
        redact_fields=["credentials.password"],
    )

    DbtArtifactsSnapshotCollector().collect(snapshot)

    output = json.loads((mount / "manifest.json").read_text(encoding="utf-8"))
    assert output["credentials"]["password"] == "[REDACTED]"
    assert output["credentials"]["user"] == "db-user"
    assert "db-password" not in (mount / "manifest.json").read_text(encoding="utf-8")


def test_dbt_collector_http_fetch_passes_with_matching_etag_and_sha256(tmp_path: Path) -> None:
    artifact_bytes = b'{"nodes":{}}'
    artifact_sha = hashlib.sha256(artifact_bytes).hexdigest()
    requests = []

    def fake_http_client(method, url, headers, body):
        requests.append((method, url, headers, body))
        return 200, {"ETag": '"pinned-etag"'}, artifact_bytes

    mount = tmp_path / "snapshots" / "dbt"
    snapshot = make_snapshot(
        "dbt-artifacts",
        mount,
        artifacts=["manifest.json"],
        config={
            "base_url": "https://artifacts.example/dbt",
            "pin": {"etag": "pinned-etag", "sha256": artifact_sha},
        },
    )

    DbtArtifactsSnapshotCollector(http_client=fake_http_client).collect(snapshot)

    assert requests == [
        ("GET", "https://artifacts.example/dbt/manifest.json", {}, None)
    ]
    assert (mount / "manifest.json").read_bytes() == artifact_bytes
    index = json.loads((mount / "snapshot_index.json").read_text(encoding="utf-8"))
    assert index["artifacts"][0]["etag"] == '"pinned-etag"'
    assert index["artifacts"][0]["sha256"] == artifact_sha


def test_dbt_collector_fails_closed_on_mismatched_etag(tmp_path: Path) -> None:
    artifact_bytes = b'{"nodes":{}}'

    def fake_http_client(method, url, headers, body):
        return 200, {"ETag": '"actual-etag"'}, artifact_bytes

    mount = tmp_path / "snapshots" / "dbt"
    snapshot = make_snapshot(
        "dbt-artifacts",
        mount,
        artifacts=["manifest.json"],
        config={
            "base_url": "https://artifacts.example/dbt",
            "pin": {"manifest.json": {"etag": "expected-etag"}},
        },
    )

    with pytest.raises(ValueError, match="ETag pin mismatch"):
        DbtArtifactsSnapshotCollector(http_client=fake_http_client).collect(snapshot)
    assert not (mount / "manifest.json").exists()


def test_dbt_collector_fails_closed_on_mismatched_sha256(tmp_path: Path) -> None:
    artifact_bytes = b'{"nodes":{}}'

    def fake_http_client(method, url, headers, body):
        return 200, {}, artifact_bytes

    mount = tmp_path / "snapshots" / "dbt"
    snapshot = make_snapshot(
        "dbt-artifacts",
        mount,
        artifacts=["manifest.json"],
        config={
            "base_url": "https://artifacts.example/dbt",
            "expected_sha256": "0" * 64,
        },
    )

    with pytest.raises(ValueError, match="sha256 pin mismatch"):
        DbtArtifactsSnapshotCollector(http_client=fake_http_client).collect(snapshot)
    assert not (mount / "manifest.json").exists()


def test_get_snapshot_collector_maps_supported_sources(tmp_path: Path) -> None:
    airflow = make_snapshot("airflow-runs", tmp_path / "airflow.json")
    dagster = make_snapshot("dagster-runs", tmp_path / "dagster.json")
    dbt = make_snapshot("dbt-artifacts", tmp_path / "dbt")

    assert isinstance(get_snapshot_collector(airflow), Airflow3SnapshotCollector)
    assert isinstance(get_snapshot_collector(dagster), DagsterSnapshotCollector)
    assert isinstance(get_snapshot_collector(dbt), DbtArtifactsSnapshotCollector)

    unsupported = make_snapshot("custom", tmp_path / "custom.json")
    with pytest.raises(ValueError, match="no snapshot collector"):
        get_snapshot_collector(unsupported)


def collect_dbt_snapshot(tmp_path: Path):
    source = tmp_path / "baseline"
    source.mkdir(exist_ok=True)
    (source / "manifest.json").write_bytes(b'{"nodes":{}}')
    mount = tmp_path / "snapshots" / "dbt"
    snapshot = make_snapshot(
        "dbt-artifacts",
        mount,
        artifacts=["manifest.json"],
        config={"source_dir": str(source)},
    )
    artifacts = DbtArtifactsSnapshotCollector().collect(snapshot)
    return snapshot, artifacts, mount


def test_build_snapshot_attestation_digests_artifacts_and_verifies_fresh(tmp_path: Path) -> None:
    snapshot, artifacts, mount = collect_dbt_snapshot(tmp_path)

    attestation = build_snapshot_attestation(snapshot, artifacts)

    assert attestation["snapshot_id"] == snapshot.id
    assert attestation["source"] == "dbt-artifacts"
    assert attestation["digest"]
    assert attestation["artifacts"]["manifest.json"] == hashlib.sha256(
        (mount / "manifest.json").read_bytes()
    ).hexdigest()
    assert verify_snapshot_attestation(attestation, base_dir=mount) == []


def test_write_snapshot_attestation_is_readonly(tmp_path: Path) -> None:
    snapshot, artifacts, _mount = collect_dbt_snapshot(tmp_path)
    attestation = build_snapshot_attestation(snapshot, artifacts)

    target = write_snapshot_attestation(tmp_path / "snapshots" / "dbt", attestation)

    assert target.name == "snapshot-attestation.json"
    assert file_mode(target) == 0o444
    loaded = json.loads(target.read_text(encoding="utf-8"))
    assert loaded["digest"] == attestation["digest"]
    assert verify_snapshot_attestation(loaded) == []


def test_verify_snapshot_attestation_stale_via_snapshot_ttl(tmp_path: Path) -> None:
    snapshot, artifacts, _mount = collect_dbt_snapshot(tmp_path)
    old_time = datetime.now(UTC) - timedelta(seconds=7200)
    attestation = build_snapshot_attestation(
        snapshot, artifacts, collected_at=old_time, max_staleness_seconds=3600
    )

    errors = verify_snapshot_attestation(attestation)
    assert any("stale" in error for error in errors)


def test_verify_snapshot_attestation_stale_via_max_age_override(tmp_path: Path) -> None:
    snapshot, artifacts, _mount = collect_dbt_snapshot(tmp_path)
    old_time = datetime.now(UTC) - timedelta(seconds=100)
    attestation = build_snapshot_attestation(snapshot, artifacts, collected_at=old_time)

    assert verify_snapshot_attestation(attestation, max_age_seconds=200) == []
    errors = verify_snapshot_attestation(attestation, max_age_seconds=50)
    assert any("stale" in error for error in errors)


def test_verify_snapshot_attestation_detects_tampered_digest(tmp_path: Path) -> None:
    snapshot, artifacts, _mount = collect_dbt_snapshot(tmp_path)
    attestation = build_snapshot_attestation(snapshot, artifacts)
    tampered = dict(attestation)
    tampered["source"] = "custom"

    errors = verify_snapshot_attestation(tampered)
    assert any("digest mismatch" in error for error in errors)


def test_verify_snapshot_attestation_detects_on_disk_hash_mismatch(tmp_path: Path) -> None:
    snapshot, artifacts, mount = collect_dbt_snapshot(tmp_path)
    attestation = build_snapshot_attestation(snapshot, artifacts)
    target = mount / "manifest.json"
    target.chmod(0o644)
    target.write_bytes(b'{"nodes":{"evil":{}}}')

    errors = verify_snapshot_attestation(attestation, base_dir=mount)
    assert any("hash mismatch" in error for error in errors)


def test_verify_snapshot_attestation_detects_missing_artifact_and_bad_timestamp(
    tmp_path: Path,
) -> None:
    snapshot, artifacts, mount = collect_dbt_snapshot(tmp_path)
    attestation = build_snapshot_attestation(snapshot, artifacts)

    errors = verify_snapshot_attestation(attestation, base_dir=tmp_path / "empty")
    assert any("missing on disk" in error for error in errors)

    broken = dict(attestation)
    broken["collected_at"] = "not-a-timestamp"
    broken["digest"] = ""
    errors = verify_snapshot_attestation(broken)
    assert any("Unparseable" in error for error in errors)

    future = dict(attestation)
    future["collected_at"] = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    future["digest"] = ""
    errors = verify_snapshot_attestation(future)
    assert any("future" in error for error in errors)
