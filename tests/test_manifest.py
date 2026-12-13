from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from glovebox.manifest import (
    AgentRuntimeConfig,
    GloveboxManifest,
    LockCheckConfig,
    NamespacePolicyConfig,
    OrphanSweepPolicy,
    PinConfig,
    ProfileConfig,
    SessionsConfig,
    SeverityPolicyConfig,
    ToolPolicy,
    TransformConfig,
    UpstreamSnapshot,
    VerifyGate,
    load_manifest,
    validate_manifest_dict,
)


def write(path: Path, data: dict) -> None:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def minimal_manifest(name: str = "unit-test") -> dict:
    return {
        "specVersion": "v1alpha1",
        "name": name,
        "defaultProfile": "local",
        "profiles": {
            "local": {
                "engine": "duckdb",
                "mode": "hermetic",
                "network": "none",
                "auth": "none",
                "limits": {"memoryMb": 512, "threads": 1},
                "engineOptions": {"hardened": True},
            }
        },
    }


def test_pydantic_parses_camel_case_aliases() -> None:
    manifest = GloveboxManifest.model_validate(minimal_manifest())
    assert manifest.spec_version == "v1alpha1"
    assert manifest.default_profile == "local"
    assert manifest.profiles["local"].limits is not None
    assert manifest.profiles["local"].limits.memory_mb == 512
    assert manifest.profiles["local"].engine_options == {"hardened": True}


def test_extends_deep_merges_left_to_right_and_lists_replace(tmp_path: Path) -> None:
    write(
        tmp_path / "base.yaml",
        {
            **minimal_manifest("base"),
            "runtime": {
                "base": "example/base:latest",
                "features": ["base-feature"],
                "mounts": {"workspace": "/base-workspace", "fixtures": "/fixtures"},
            },
            "verify": [{"type": "pytest", "name": "unit"}],
        },
    )
    write(
        tmp_path / "overlay.yaml",
        {
            "specVersion": "v1alpha1",
            "name": "overlay",
            "runtime": {
                "features": ["overlay-feature"],
                "mounts": {"workspace": "/overlay-workspace"},
            },
            "profiles": {
                "local": {
                    "engine": "duckdb",
                    "mode": "hermetic",
                    "limits": {"memoryMb": 768},
                }
            },
        },
    )
    child = minimal_manifest("child")
    child["extends"] = ["./base.yaml", "./overlay.yaml"]
    child["profiles"]["local"]["limits"] = {"threads": 2}
    write(tmp_path / "child.yaml", child)

    manifest = load_manifest(tmp_path / "child.yaml")

    assert manifest.name == "child"
    assert manifest.runtime is not None
    assert manifest.runtime.features == ["overlay-feature"]
    assert manifest.runtime.mounts is not None
    assert manifest.runtime.mounts.workspace == "/overlay-workspace"
    assert manifest.runtime.mounts.fixtures == "/fixtures"
    limits = manifest.profiles["local"].limits
    assert limits is not None
    assert limits.memory_mb == 768
    assert limits.threads == 2
    assert len(manifest.verify) == 1


def test_extends_cycle_detection(tmp_path: Path) -> None:
    write(tmp_path / "a.yaml", {"extends": ["./b.yaml"]})
    write(tmp_path / "b.yaml", {"extends": ["./a.yaml"]})

    with pytest.raises(ValueError, match="Circular extends chain"):
        load_manifest(tmp_path / "a.yaml")


def test_invalid_unknown_field_is_rejected(tmp_path: Path) -> None:
    data = minimal_manifest()
    data["unknownField"] = True
    assert any("additional" in error.lower() for error in validate_manifest_dict(data))

    write(tmp_path / "invalid.yaml", data)
    with pytest.raises(ValueError, match="Invalid Glovebox manifest"):
        load_manifest(tmp_path / "invalid.yaml")


def test_upstream_snapshot_parses_and_read_only_is_fixed() -> None:
    snapshot = UpstreamSnapshot.model_validate(
        {
            "id": "dbt-metadata",
            "source": "dbt-artifacts",
            "mountPath": "/fixtures/snapshots/dbt",
            "artifacts": ["manifest.json", "run_results.json"],
            "lookbackHours": 24,
            "maxItems": 20,
            "maxStalenessSeconds": 3600,
            "redactFields": ["user", "host"],
        }
    )
    assert snapshot.read_only is True
    assert snapshot.mount_path == "/fixtures/snapshots/dbt"
    assert snapshot.max_staleness_seconds == 3600

    with pytest.raises(ValidationError):
        UpstreamSnapshot.model_validate(
            {
                "id": "dbt-metadata",
                "source": "dbt-artifacts",
                "mountPath": "/fixtures/snapshots/dbt",
                "maxStalenessSeconds": 0,
            }
        )

    with pytest.raises(ValidationError):
        UpstreamSnapshot.model_validate(
            {
                "id": "dbt-metadata",
                "source": "dbt-artifacts",
                "mountPath": "/fixtures/snapshots/dbt",
                "readOnly": False,
            }
        )


def test_tool_policy_defaults_and_governed_mode_rejects_raw_sql() -> None:
    policy = ToolPolicy()
    assert policy.mode == "governed-tools-only"
    assert policy.allow_raw_sql is False
    assert policy.allow_live_upstream_apis is False
    assert policy.max_preview_rows == 50
    assert policy.audit_log_path == "/artifacts/tool-audit.jsonl"

    with pytest.raises(ValidationError, match="allowRawSql must be false"):
        ToolPolicy.model_validate({"mode": "governed-tools-only", "allowRawSql": True})

    bounded = ToolPolicy.model_validate({"mode": "bounded-sql", "allowRawSql": True})
    assert bounded.allow_raw_sql is True


def test_orphan_sweep_policy_defaults_and_profile_wiring() -> None:
    sweep = OrphanSweepPolicy()
    assert sweep.enabled is True
    assert sweep.namespace_prefix is None
    assert sweep.max_age_minutes == 180

    data = minimal_manifest()
    data["profiles"]["local"]["orphanSweep"] = {
        "enabled": True,
        "namespacePrefix": "_sandbox_test",
        "maxAgeMinutes": 30,
    }
    manifest = GloveboxManifest.model_validate(data)
    assert manifest.profiles["local"].orphan_sweep is not None
    assert manifest.profiles["local"].orphan_sweep.namespace_prefix == "_sandbox_test"


def test_manifest_wires_upstream_snapshots_and_effective_tool_policy() -> None:
    data = minimal_manifest()
    data["upstreamSnapshots"] = [
        {
            "id": "airflow-context",
            "source": "airflow-runs",
            "mountPath": "/fixtures/snapshots/airflow",
            "maxStalenessSeconds": 1800,
        }
    ]
    data["sessions"] = {
        "protectedPaths": [".github/workflows/**", "glovebox.yaml"],
        "allowProtectedPaths": ["glovebox.yaml"],
    }
    data["toolPolicy"] = {
        "mode": "governed-tools-only",
        "allowRawSql": False,
        "allowLiveUpstreamApis": False,
        "allowedAgentTools": ["inspect_upstream_snapshot", "run_tests"],
    }
    manifest = GloveboxManifest.model_validate(data)
    assert manifest.upstream_snapshots[0].id == "airflow-context"
    assert manifest.upstream_snapshots[0].max_staleness_seconds == 1800
    assert manifest.sessions is not None
    assert manifest.sessions.protected_paths == [".github/workflows/**", "glovebox.yaml"]
    assert manifest.sessions.allow_protected_paths == ["glovebox.yaml"]
    assert validate_manifest_dict(data) == []
    assert manifest.tool_policy is not None
    assert manifest.effective_tool_policy.allowed_agent_tools == [
        "inspect_upstream_snapshot",
        "run_tests",
    ]

    data.pop("toolPolicy")
    manifest = GloveboxManifest.model_validate(data)
    assert manifest.tool_policy is None
    assert manifest.effective_tool_policy.mode == "governed-tools-only"

    defaults = SessionsConfig()
    assert defaults.protected_paths == []
    assert defaults.allow_protected_paths == []


def agents_data() -> dict:
    data = minimal_manifest("agents-test")
    data["toolPolicy"] = {
        "mode": "governed-tools-only",
        "allowedAgentTools": [
            "inspect_upstream_snapshot",
            "run_transform",
            "run_tests",
            "preview_sample",
        ],
    }
    data["agents"] = {
        "topology": "dual-layer",
        "director": {
            "model": "frontier-director",
            "operations": ["plan", "read", "review", "delegate"],
            "allowedTools": ["inspect_upstream_snapshot", "run_tests"],
            "writablePaths": [],
            "maxConcurrentWorkers": 2,
            "maxDelegationDepth": 1,
            "prompt": {"base": "builtin://director", "mode": "append"},
        },
        "workers": {
            "retriever": {
                "model": "fast-worker",
                "operations": ["retrieve", "read"],
                "allowedTools": ["inspect_upstream_snapshot", "preview_sample"],
                "writablePaths": [],
                "prompt": {"base": "builtin://worker-retriever"},
            },
            "writer": {
                "model": "code-worker",
                "operations": ["read", "write"],
                "allowedTools": ["run_transform", "run_tests"],
                "writablePaths": ["/workspace"],
                "prompt": {"base": "builtin://worker-writer"},
            },
        },
    }
    return data


def test_agents_config_parses_aliases_defaults_and_prompts() -> None:
    manifest = GloveboxManifest.model_validate(agents_data())
    assert manifest.agents is not None
    assert manifest.agents.topology == "dual-layer"
    director = manifest.agents.director
    assert director is not None
    assert director.model == "frontier-director"
    assert director.provider == "host-default"
    assert director.max_concurrent_workers == 2
    assert director.max_delegation_depth == 1
    assert director.prompt is not None
    assert director.prompt.mode == "append"
    writer = manifest.agents.workers["writer"]
    assert writer.operations == ["read", "write"]
    assert writer.writable_paths == ["/workspace"]
    assert writer.allowed_tools == ["run_transform", "run_tests"]


def test_runtime_guardrail_and_agent_budget_aliases():
    data = agents_data()
    data["toolPolicy"].update(
        {
            "untrustedBoundary": False,
            "spillMaxBytes": 4096,
            "failLoopThreshold": 4,
            "antiPollThreshold": 6,
            "requireReceiptsForCompletion": False,
        }
    )
    data["agents"]["budgets"] = {"taskMaxTokens": 2000, "wrapUpReserveTokens": 100}
    data["agents"]["projection"] = {"lineageDepth": 2, "maxFacts": 3, "maxSnapshots": 4}
    data["agents"]["director"]["fallbackModels"] = ["backup"]
    manifest = GloveboxManifest.model_validate(data)
    assert manifest.effective_tool_policy.untrusted_boundary is False
    assert manifest.effective_tool_policy.spill_max_bytes == 4096
    assert manifest.agents.budgets.task_max_tokens == 2000
    assert manifest.agents.projection.lineage_depth == 2
    assert manifest.agents.director.fallback_models == ["backup"]


def test_budget_reserve_must_be_below_task_cap():
    data = agents_data()
    data["agents"]["budgets"] = {"taskMaxTokens": 1000, "wrapUpReserveTokens": 1000}
    with pytest.raises(ValidationError, match="wrapUpReserveTokens"):
        GloveboxManifest.model_validate(data)


def test_agents_reject_director_privilege_escalation() -> None:
    data = agents_data()
    data["agents"]["director"]["allowedTools"].append("bounded_readonly_query")
    with pytest.raises(ValidationError, match="outside.*allowedAgentTools"):
        GloveboxManifest.model_validate(data)


def test_agents_reject_worker_privilege_escalation() -> None:
    data = agents_data()
    data["agents"]["workers"]["retriever"]["allowedTools"].append("bounded_readonly_query")
    with pytest.raises(ValidationError, match="outside.*allowedAgentTools"):
        GloveboxManifest.model_validate(data)


def test_read_only_worker_rejects_writable_paths() -> None:
    data = agents_data()
    data["agents"]["workers"]["retriever"]["writablePaths"] = ["/workspace"]
    with pytest.raises(ValidationError, match="read-only but declares writablePaths"):
        GloveboxManifest.model_validate(data)


@pytest.mark.parametrize("tool", ["run_transform", "checkpoint_save", "checkpoint_restore"])
def test_read_only_worker_rejects_mutating_tools(tool: str) -> None:
    data = agents_data()
    data["toolPolicy"]["allowedAgentTools"].extend(["checkpoint_save", "checkpoint_restore"])
    data["agents"]["workers"]["retriever"]["allowedTools"] = [tool]
    with pytest.raises(ValidationError, match="read-only but declares mutating tools"):
        GloveboxManifest.model_validate(data)


def test_new_manifest_blocks_and_profile_policies_parse_aliases() -> None:
    data = minimal_manifest()
    data.update(
        {
            "pin": {
                "gitCommitSha": "commit-a",
                "gitTreeSha": "tree-a",
                "baseRef": "release",
                "manifestUri": "artifact://manifest",
                "manifestEtag": "etag-a",
                "manifestSha256": "a" * 64,
                "timeTravelAt": "2025-01-02T03:04:05Z",
            },
            "transform": {
                "engine": "dbt",
                "projectDir": "transformations",
                "stateSnapshotId": "state-a",
                "defer": False,
                "favorState": False,
                "selection": "state:modified+",
                "excludeTags": ["slow"],
                "keepModifiedExcludedTags": False,
                "requiresFullTriggers": ["vars_drift"],
            },
            "lockCheck": {
                "enabled": True,
                "mode": "warn",
                "baseRef": "release",
                "files": ["uv.lock"],
            },
            "sessions": {
                "mode": "chain",
                "parentChangePatch": "../parent/change.patch",
                "handoffPath": "artifacts/handoff.md",
                "emitChangePatch": True,
                "changePatchPath": "artifacts/change.patch",
                "emitSandboxCheck": True,
                "sandboxCheckPath": "artifacts/sandbox-check.json",
                "maxChainDepth": 4,
            },
            "agents": {"runtime": {"adapter": "subprocess", "host": "container", "maxSteps": 8}},
            "verify": [
                {
                    "type": "dbt-dry-run",
                    "selector": "state:modified+",
                    "vars": {"run_date": "2025-01-02"},
                    "exclude": ["tag:slow"],
                    "severityPolicy": {"failOnWarn": True},
                },
                {"type": "prod-diff"},
                {"type": "lock-check"},
            ],
        }
    )
    profile = data["profiles"]["local"]
    profile.update(
        {
            "namespaceSuffixes": ["", "_modeled"],
            "namespacePolicies": {
                "external": {
                    "externalTable": True,
                    "blockAdHocQueries": True,
                    "requiredPredicates": ["event_date"],
                    "redirectDdlNamespace": "sandbox",
                }
            },
            "retainHours": 72,
            "timeTravelAt": "2025-01-02T03:04:05Z",
        }
    )

    manifest = GloveboxManifest.model_validate(data)
    assert isinstance(manifest.pin, PinConfig)
    assert manifest.pin.git_tree_sha == "tree-a"
    assert manifest.pin.time_travel_at is not None
    assert isinstance(manifest.transform, TransformConfig)
    assert manifest.transform.requires_full_triggers == ["vars_drift"]
    assert isinstance(manifest.lock_check, LockCheckConfig)
    assert manifest.lock_check.files == ["uv.lock"]
    assert isinstance(manifest.sessions, SessionsConfig)
    assert manifest.sessions.max_chain_depth == 4
    assert isinstance(manifest.agents.runtime, AgentRuntimeConfig)
    assert manifest.agents.runtime.max_steps == 8
    local = manifest.profiles["local"]
    assert isinstance(local, ProfileConfig)
    assert local.namespace_suffixes == ["", "_modeled"]
    assert isinstance(local.namespace_policies["external"], NamespacePolicyConfig)
    assert local.namespace_policies["external"].required_predicates == ["event_date"]
    assert local.retain_hours == 72
    assert local.time_travel_at is not None
    assert [gate.type for gate in manifest.verify] == ["dbt-dry-run", "prod-diff", "lock-check"]
    assert isinstance(manifest.verify[0].severity_policy, SeverityPolicyConfig)
    assert manifest.verify[0].severity_policy.fail_on_warn is True


def test_new_manifest_models_remain_closed_and_validate_enum_values() -> None:
    with pytest.raises(ValidationError):
        PinConfig.model_validate({"unexpected": True})
    with pytest.raises(ValidationError):
        TransformConfig.model_validate({"requiresFullTriggers": ["unknown-trigger"]})
    with pytest.raises(ValidationError):
        VerifyGate.model_validate({"type": "not-a-gate"})
    with pytest.raises(ValidationError):
        SessionsConfig.model_validate({"maxChainDepth": 0})


def test_transform_supports_fusion_sqlmesh_fields_and_schema_sync() -> None:
    fusion = TransformConfig.model_validate(
        {
            "engine": "dbt-fusion",
            "executable": "dbtf",
            "staticAnalysis": "strict",
            "deferStateSnapshotId": "baseline-state",
        }
    )
    assert fusion.engine == "dbt-fusion"
    assert fusion.executable == "dbtf"
    assert fusion.static_analysis == "strict"
    assert fusion.defer_state_snapshot_id == "baseline-state"

    sqlmesh = TransformConfig.model_validate(
        {
            "engine": "sqlmesh",
            "executable": "sqlmesh",
            "gateway": "local",
            "baselineEnvironment": "stable",
            "includeUnmodified": True,
        }
    )
    assert sqlmesh.engine == "sqlmesh"
    assert sqlmesh.gateway == "local"
    assert sqlmesh.baseline_environment == "stable"
    assert sqlmesh.include_unmodified is True

    root = Path(__file__).resolve().parents[1]
    assert (root / "src/glovebox/glovebox.schema.json").read_bytes() == (
        root / "spec/glovebox.schema.json"
    ).read_bytes()


@pytest.mark.parametrize("executable", ["../dbt", "/usr/bin/dbt", "dbt;echo", ".."])
def test_transform_rejects_unsafe_executable_override(executable: str) -> None:
    with pytest.raises(ValidationError, match="safe basename"):
        TransformConfig.model_validate({"executable": executable})
