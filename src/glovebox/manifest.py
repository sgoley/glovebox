"""Typed v1alpha1 manifest model and inheritance-aware loader."""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

import yaml
from jsonschema import Draft202012Validator
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,62}$"


class GloveboxModel(BaseModel):
    """Base model matching the schema's closed-object contract."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Mounts(GloveboxModel):
    workspace: str = "/workspace"
    fixtures: str = "/fixtures"
    state: str = "/state"
    artifacts: str = "/artifacts"


class AgentSlot(GloveboxModel):
    enabled: bool = False
    read_only_paths: list[str] = Field(default_factory=list, alias="readOnlyPaths")
    writable_paths: list[str] = Field(default_factory=list, alias="writablePaths")


class RuntimeConfig(GloveboxModel):
    base: str | None = None
    features: list[str] = Field(default_factory=list)
    mounts: Mounts | None = None
    agent_slot: AgentSlot | None = Field(default=None, alias="agentSlot")


class Tick(GloveboxModel):
    id: str = Field(pattern=NAME_PATTERN)
    at: datetime
    fixtures: list[str] = Field(default_factory=list)
    description: str | None = None


class TimeConfig(GloveboxModel):
    as_of: datetime | None = Field(default=None, alias="asOf")
    timezone: str = "UTC"
    ticks: list[Tick] = Field(default_factory=list)


class PiiRule(GloveboxModel):
    match: str
    action: Literal["pass", "redact", "salted_hash", "format_preserving_fake", "date_shift", "drop"]
    params: dict[str, Any] = Field(default_factory=dict)


class PiiPolicy(GloveboxModel):
    default: Literal["pass", "redact", "salted_hash", "format_preserving_fake", "drop"] = "pass"
    rules: list[PiiRule] = Field(default_factory=list)


class SamplingAnchor(GloveboxModel):
    table: str | None = None
    filter: str | None = None
    limit: int | None = Field(default=None, ge=1)


class SeedingConfig(GloveboxModel):
    strategy: (
        Literal["golden-slices", "referential-sample", "profiled-synthetic", "empty", "custom"]
        | None
    ) = None
    immutable_snapshot: bool = Field(default=True, alias="immutableSnapshot")
    anchor: SamplingAnchor | None = None
    fixtures: list[str] = Field(default_factory=list)


class DataConfig(GloveboxModel):
    schema_source: (
        Literal["ddl", "dbt-manifest", "information-schema", "iceberg-metadata", "custom"] | None
    ) = Field(default=None, alias="schemaSource")
    schema_path: str | None = Field(default=None, alias="schemaPath")
    pii_policy: PiiPolicy | None = Field(default=None, alias="piiPolicy")
    seeding: SeedingConfig | None = None


class OrchestratorShimConfig(GloveboxModel):
    kind: Literal["none", "airflow", "dagster", "prefect"] | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class StorageBucket(GloveboxModel):
    name: str
    mode: Literal["ro", "rw"]
    seed_path: str | None = Field(default=None, alias="seedPath")


class StorageShimConfig(GloveboxModel):
    kind: Literal["none", "local-fs", "minio-ephemeral"] | None = None
    buckets: list[StorageBucket] = Field(default_factory=list)


class HttpReplayConfig(GloveboxModel):
    mode: Literal["disabled", "replay", "record"] | None = None
    cassette_dir: str | None = Field(default=None, alias="cassetteDir")


class ShimsConfig(GloveboxModel):
    orchestrator: OrchestratorShimConfig | None = None
    storage: StorageShimConfig | None = None
    http_replay: HttpReplayConfig | None = Field(default=None, alias="httpReplay")


class UpstreamSnapshot(GloveboxModel):
    id: str = Field(pattern=NAME_PATTERN)
    source: Literal[
        "airflow-runs",
        "dagster-runs",
        "prefect-runs",
        "dbt-artifacts",
        "warehouse-metadata",
        "catalog-lineage",
        "custom",
    ]
    mount_path: str = Field(alias="mountPath")
    read_only: Literal[True] = Field(default=True, alias="readOnly")
    artifacts: list[str] = Field(default_factory=list)
    lookback_hours: int | None = Field(default=None, ge=1, alias="lookbackHours")
    max_items: int | None = Field(default=None, ge=1, alias="maxItems")
    max_staleness_seconds: int | None = Field(
        default=None, ge=1, alias="maxStalenessSeconds"
    )
    redact_fields: list[str] = Field(default_factory=list, alias="redactFields")
    config: dict[str, Any] = Field(default_factory=dict)


HarnessOwnedAction = Literal[
    "provision_carve_out",
    "pull_upstream_snapshots",
    "apply_guardrails",
    "teardown_carve_out",
    "sweep_orphans",
]

AgentToolName = Literal[
    "inspect_upstream_snapshot",
    "run_transform",
    "run_tests",
    "diff_schema",
    "diff_data",
    "preview_sample",
    "lint_sql",
    "checkpoint_save",
    "checkpoint_restore",
    "bounded_readonly_query",
]


AgentOperation = Literal["retrieve", "read", "write", "verify"]
DirectorOperation = Literal["plan", "read", "retrieve", "write", "verify", "review", "delegate"]


class PromptConfig(GloveboxModel):
    base: str | None = None
    mode: Literal["append", "replace"] = "append"
    path: str | None = None
    inline: str | None = None
    variables: dict[str, str] = Field(default_factory=dict)


class DirectorAgentConfig(GloveboxModel):
    model: str
    provider: str = "host-default"
    options: dict[str, Any] = Field(default_factory=dict)
    fallback_models: list[str] = Field(default_factory=list, alias="fallbackModels")
    operations: list[DirectorOperation] = Field(
        default_factory=lambda: ["plan", "read", "review", "delegate"]
    )
    allowed_tools: list[AgentToolName] = Field(default_factory=list, alias="allowedTools")
    writable_paths: list[str] = Field(default_factory=list, alias="writablePaths")
    max_concurrent_workers: int = Field(default=3, ge=1, alias="maxConcurrentWorkers")
    max_delegation_depth: int = Field(default=1, ge=0, le=2, alias="maxDelegationDepth")
    prompt: PromptConfig | None = None


class WorkerAgentConfig(GloveboxModel):
    model: str
    provider: str = "host-default"
    options: dict[str, Any] = Field(default_factory=dict)
    fallback_models: list[str] = Field(default_factory=list, alias="fallbackModels")
    description: str | None = None
    operations: list[AgentOperation] = Field(min_length=1)
    allowed_tools: list[AgentToolName] = Field(default_factory=list, alias="allowedTools")
    writable_paths: list[str] = Field(default_factory=list, alias="writablePaths")
    prompt: PromptConfig | None = None


class AgentBudgetsConfig(GloveboxModel):
    task_max_tokens: int = Field(default=500000, ge=1000, alias="taskMaxTokens")
    task_max_turns: int = Field(default=60, ge=1, alias="taskMaxTurns")
    intent_max_tokens: int = Field(default=80000, ge=500, alias="intentMaxTokens")
    intent_max_turns: int = Field(default=15, ge=1, alias="intentMaxTurns")
    wrap_up_reserve_tokens: int = Field(default=40000, ge=0, alias="wrapUpReserveTokens")
    wrap_up_reserve_turns: int = Field(default=5, ge=0, alias="wrapUpReserveTurns")

    @model_validator(mode="after")
    def reserve_below_task_caps(self) -> AgentBudgetsConfig:
        if self.wrap_up_reserve_tokens and self.wrap_up_reserve_tokens >= self.task_max_tokens:
            raise ValueError("wrapUpReserveTokens must be below taskMaxTokens")
        if self.wrap_up_reserve_turns and self.wrap_up_reserve_turns >= self.task_max_turns:
            raise ValueError("wrapUpReserveTurns must be below taskMaxTurns")
        return self


class ProjectionConfig(GloveboxModel):
    lineage_depth: int = Field(default=1, ge=0, le=5, alias="lineageDepth")
    max_facts: int = Field(default=12, ge=1, alias="maxFacts")
    max_snapshots: int = Field(default=8, ge=1, alias="maxSnapshots")


class AgentRuntimeConfig(GloveboxModel):
    adapter: Literal["generic-mcp", "claude-agent-sdk", "codex", "subprocess", "custom"] = (
        "generic-mcp"
    )
    host: Literal["local", "container", "agentcore", "spcs", "custom"] = "local"
    max_steps: int = Field(default=40, ge=1, alias="maxSteps")
    config: dict[str, Any] = Field(default_factory=dict)


class AgentsConfig(GloveboxModel):
    topology: Literal["single-agent", "dual-layer"] = "dual-layer"
    runtime: AgentRuntimeConfig | None = None
    director: DirectorAgentConfig | None = None
    workers: dict[str, WorkerAgentConfig] = Field(default_factory=dict)
    budgets: AgentBudgetsConfig | None = None
    projection: ProjectionConfig | None = None


class PinConfig(GloveboxModel):
    git_commit_sha: str | None = Field(default=None, alias="gitCommitSha")
    git_tree_sha: str | None = Field(default=None, alias="gitTreeSha")
    base_ref: str = Field(default="main", alias="baseRef")
    manifest_uri: str | None = Field(default=None, alias="manifestUri")
    manifest_etag: str | None = Field(default=None, alias="manifestEtag")
    manifest_sha256: str | None = Field(default=None, alias="manifestSha256")
    time_travel_at: datetime | None = Field(default=None, alias="timeTravelAt")


class TransformConfig(GloveboxModel):
    engine: Literal["dbt", "dbt-fusion", "sqlmesh", "sql", "custom"] = "dbt"
    executable: str | None = None
    static_analysis: Literal["baseline", "strict", "off"] | None = Field(
        default=None, alias="staticAnalysis"
    )
    defer_state_snapshot_id: str | None = Field(default=None, alias="deferStateSnapshotId")
    gateway: str | None = None
    baseline_environment: str = Field(default="prod", alias="baselineEnvironment")
    include_unmodified: bool = Field(default=False, alias="includeUnmodified")
    project_dir: str = Field(default="/workspace", alias="projectDir")
    state_snapshot_id: str | None = Field(default=None, alias="stateSnapshotId")
    defer: bool = True
    favor_state: bool = Field(default=True, alias="favorState")
    selection: str = "state:modified+"
    exclude_tags: list[str] = Field(default_factory=list, alias="excludeTags")
    keep_modified_excluded_tags: bool = Field(default=True, alias="keepModifiedExcludedTags")
    requires_full_triggers: list[
        Literal[
            "removed_models",
            "removed_macros",
            "changed_external_sources",
            "package_lock_drift",
            "vars_drift",
            "dbt_version_drift",
            "missing_baseline_coverage",
        ]
    ] = Field(
        default_factory=lambda: [
            "removed_models",
            "removed_macros",
            "changed_external_sources",
            "package_lock_drift",
            "vars_drift",
            "dbt_version_drift",
            "missing_baseline_coverage",
        ],
        alias="requiresFullTriggers",
    )

    @field_validator("executable")
    @classmethod
    def safe_executable_basename(cls, value: str | None) -> str | None:
        if value is not None and (
            value in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9._-]+", value)
        ):
            raise ValueError("executable must be a safe basename")
        return value


class LockCheckConfig(GloveboxModel):
    enabled: bool = False
    mode: Literal["strict", "warn"] = "strict"
    base_ref: str = Field(default="main", alias="baseRef")
    files: list[str] = Field(
        default_factory=lambda: ["poetry.lock", "uv.lock", "package-lock.yml"]
    )


class SessionsConfig(GloveboxModel):
    mode: Literal["single", "chain"] = "single"
    parent_change_patch: str | None = Field(default=None, alias="parentChangePatch")
    handoff_path: str = Field(default="/artifacts/handoff.md", alias="handoffPath")
    emit_change_patch: bool = Field(default=True, alias="emitChangePatch")
    change_patch_path: str = Field(default="/artifacts/change.patch", alias="changePatchPath")
    emit_sandbox_check: bool = Field(default=True, alias="emitSandboxCheck")
    sandbox_check_path: str = Field(
        default="/artifacts/sandbox-check.json", alias="sandboxCheckPath"
    )
    max_chain_depth: int = Field(default=10, ge=1, alias="maxChainDepth")
    protected_paths: list[str] = Field(default_factory=list, alias="protectedPaths")
    allow_protected_paths: list[str] = Field(
        default_factory=list, alias="allowProtectedPaths"
    )


class NamespacePolicyConfig(GloveboxModel):
    external_table: bool = Field(default=False, alias="externalTable")
    block_ad_hoc_queries: bool = Field(default=False, alias="blockAdHocQueries")
    required_predicates: list[str] = Field(default_factory=list, alias="requiredPredicates")
    redirect_ddl_namespace: str | None = Field(default=None, alias="redirectDdlNamespace")


class SeverityPolicyConfig(GloveboxModel):
    fail_on_warn: bool = Field(default=False, alias="failOnWarn")


class TripwireConfig(GloveboxModel):
    enabled: bool = True
    honeytokens: list[str] = Field(default_factory=list)
    forbidden_patterns: list[str] = Field(default_factory=list, alias="forbiddenPatterns")
    abort_on_trigger: bool = Field(default=True, alias="abortOnTrigger")
    teardown_on_trigger: bool = Field(default=True, alias="teardownOnTrigger")

    @model_validator(mode="after")
    def validate_rules(self) -> TripwireConfig:
        if any(not token for token in self.honeytokens):
            raise ValueError("honeytokens must be non-empty strings")
        for pattern in self.forbidden_patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid forbiddenPatterns regex: {pattern!r}") from exc
        return self


class ToolPolicy(GloveboxModel):
    mode: Literal["governed-tools-only", "bounded-sql", "unrestricted-dev"] = "governed-tools-only"
    allow_raw_sql: bool = Field(default=False, alias="allowRawSql")
    allow_live_upstream_apis: bool = Field(default=False, alias="allowLiveUpstreamApis")
    harness_owned_actions: list[HarnessOwnedAction] = Field(
        default_factory=list, alias="harnessOwnedActions"
    )
    allowed_agent_tools: list[AgentToolName] = Field(
        default_factory=list, alias="allowedAgentTools"
    )
    max_preview_rows: int = Field(default=50, ge=1, alias="maxPreviewRows")
    untrusted_boundary: bool = Field(default=True, alias="untrustedBoundary")
    spill_max_bytes: int = Field(default=32768, ge=1024, alias="spillMaxBytes")
    spill_dir: str = Field(default="/artifacts/spill", alias="spillDir")
    fail_loop_threshold: int = Field(default=3, ge=2, alias="failLoopThreshold")
    anti_poll_threshold: int = Field(default=5, ge=2, alias="antiPollThreshold")
    require_receipts_for_completion: bool = Field(
        default=True, alias="requireReceiptsForCompletion"
    )
    receipts_dir: str = Field(default="/artifacts/receipts", alias="receiptsDir")
    audit_log_path: str = Field(default="/artifacts/tool-audit.jsonl", alias="auditLogPath")
    tripwires: TripwireConfig | None = None

    @model_validator(mode="after")
    def governed_mode_forbids_raw_sql(self) -> ToolPolicy:
        if self.mode == "governed-tools-only" and self.allow_raw_sql:
            raise ValueError("allowRawSql must be false when mode is governed-tools-only")
        return self


class OrphanSweepPolicy(GloveboxModel):
    enabled: bool = True
    namespace_prefix: str | None = Field(default=None, alias="namespacePrefix")
    max_age_minutes: int = Field(default=180, ge=1, alias="maxAgeMinutes")


class Limits(GloveboxModel):
    memory_mb: int | None = Field(default=None, ge=64, alias="memoryMb")
    threads: int | None = Field(default=None, ge=1)
    timeout_seconds: int | None = Field(default=None, ge=1, alias="timeoutSeconds")
    max_bytes_billed: int | None = Field(default=None, ge=1, alias="maxBytesBilled")
    max_total_bytes_billed: int | None = Field(default=None, ge=1, alias="maxTotalBytesBilled")
    max_queries: int | None = Field(default=None, ge=1, alias="maxQueries")


class SpcsConfig(GloveboxModel):
    """Snowpark Container Services deployment settings."""

    topology: Literal["single-service", "two-service"] = "two-service"
    execution_mode: Literal["job-service", "long-running"] = Field(
        default="job-service", alias="executionMode"
    )
    compute_pool: str = Field(default="GLOVEBOX_POOL", alias="computePool")
    image_repository: str | None = Field(default=None, alias="imageRepository")
    warehouse: str | None = None
    fixtures_stage: str = Field(default="@GLOVEBOX_FIXTURES", alias="fixturesStage")
    artifacts_stage: str = Field(default="@GLOVEBOX_ARTIFACTS", alias="artifactsStage")
    workspace_stage: str = Field(default="@GLOVEBOX_WORKSPACES", alias="workspaceStage")
    service_role: str = Field(default="GLOVEBOX_SERVICE_ROLE", alias="serviceRole")
    sandbox_role: str = Field(default="GLOVEBOX_SANDBOX_ROLE", alias="sandboxRole")
    external_access_integrations: list[str] = Field(
        default_factory=list, alias="externalAccessIntegrations"
    )
    use_cortex_inference: bool = Field(default=True, alias="useCortexInference")


class ProfileConfig(GloveboxModel):
    engine: Literal[
        "duckdb", "postgres", "bigquery", "snowflake", "databricks", "iceberg", "custom"
    ]
    mode: Literal["hermetic", "clone", "hybrid"]
    dialect_shim: str | None = Field(default=None, alias="dialectShim")
    target_namespace: str | None = Field(default=None, alias="targetNamespace")
    namespace_suffixes: list[str] = Field(default_factory=list, alias="namespaceSuffixes")
    read_only_namespaces: list[str] = Field(default_factory=list, alias="readOnlyNamespaces")
    namespace_policies: dict[str, NamespacePolicyConfig] = Field(
        default_factory=dict, alias="namespacePolicies"
    )
    ttl_minutes: int | None = Field(default=None, ge=1, alias="ttlMinutes")
    retain_hours: int | None = Field(default=None, ge=1, alias="retainHours")
    time_travel_at: datetime | None = Field(default=None, alias="timeTravelAt")
    orphan_sweep: OrphanSweepPolicy | None = Field(default=None, alias="orphanSweep")
    network: Literal["none", "proxy-only", "allowlist"] = "none"
    allowlist: list[str] = Field(default_factory=list)
    auth: Literal["none", "host-broker", "proxy-injected", "spcs-oauth"] = "none"
    spcs: SpcsConfig | None = None
    limits: Limits | None = None
    engine_options: dict[str, Any] = Field(default_factory=dict, alias="engineOptions")

    @model_validator(mode="after")
    def spcs_requires_snowflake_and_network_boundary(self) -> Profile:
        if self.spcs is not None and self.engine != "snowflake":
            raise ValueError("spcs configuration is only valid for snowflake profiles")
        if self.auth == "spcs-oauth" and self.engine != "snowflake":
            raise ValueError("spcs-oauth auth is only valid for snowflake profiles")
        if (
            self.spcs is not None
            and self.spcs.external_access_integrations
            and self.network == "none"
        ):
            raise ValueError(
                "externalAccessIntegrations requires network: allowlist or proxy-only, not none"
            )
        return self


Profile = ProfileConfig


class VerifyGate(GloveboxModel):
    name: str | None = None
    type: Literal[
        "sqlfluff",
        "dbt-test",
        "dbt-dry-run",
        "sqlmesh-plan",
        "sqlmesh-test",
        "sqlmesh-audit",
        "pytest",
        "idempotency",
        "data-diff",
        "prod-diff",
        "schema-contract",
        "cost-gate",
        "lock-check",
        "command",
    ]
    command: str | None = None
    against: str | None = None
    selector: str | None = None
    vars: dict[str, Any] = Field(default_factory=dict)
    exclude: list[str] = Field(default_factory=list)
    severity_policy: SeverityPolicyConfig | None = Field(default=None, alias="severityPolicy")
    fail_on_schema_break: bool | None = Field(default=None, alias="failOnSchemaBreak")
    max_bytes_delta_pct: float | None = Field(default=None, ge=0, alias="maxBytesDeltaPct")
    config: dict[str, Any] = Field(default_factory=dict)


VerificationGate = VerifyGate


class GloveboxManifest(GloveboxModel):
    spec_version: Literal["v1alpha1"] = Field(alias="specVersion")
    name: str = Field(pattern=NAME_PATTERN)
    description: str | None = None
    extends: list[str] = Field(default_factory=list)
    runtime: RuntimeConfig | None = None
    time: TimeConfig | None = None
    data: DataConfig | None = None
    shims: ShimsConfig | None = None
    upstream_snapshots: list[UpstreamSnapshot] = Field(
        default_factory=list, alias="upstreamSnapshots"
    )
    tool_policy: ToolPolicy | None = Field(default=None, alias="toolPolicy")
    agents: AgentsConfig | None = None
    pin: PinConfig | None = None
    transform: TransformConfig | None = None
    lock_check: LockCheckConfig | None = Field(default=None, alias="lockCheck")
    sessions: SessionsConfig | None = None
    default_profile: str | None = Field(default=None, alias="defaultProfile")
    profiles: dict[str, ProfileConfig] = Field(min_length=1)
    verify: list[VerifyGate] = Field(default_factory=list)

    @model_validator(mode="after")
    def agents_do_not_escalate_privilege(self) -> GloveboxManifest:
        if self.agents is None:
            return self

        allowed_policy_tools = set(self.effective_tool_policy.allowed_agent_tools)

        def check_allowed(owner: str, tools: list[AgentToolName]) -> None:
            if allowed_policy_tools:
                outside = sorted(set(tools) - allowed_policy_tools)
                if outside:
                    raise ValueError(
                        f"agents.{owner}.allowedTools contains tools outside "
                        f"toolPolicy.allowedAgentTools: {', '.join(outside)}"
                    )

        director = self.agents.director
        if director is not None:
            check_allowed("director", director.allowed_tools)

        mutating_tools = {"run_transform", "checkpoint_save", "checkpoint_restore"}
        for name, worker in self.agents.workers.items():
            check_allowed(f"workers.{name}", worker.allowed_tools)
            if "write" in worker.operations:
                continue
            if worker.writable_paths:
                raise ValueError(f"agents.workers.{name} is read-only but declares writablePaths")
            mutating = sorted(set(worker.allowed_tools) & mutating_tools)
            if mutating:
                raise ValueError(
                    f"agents.workers.{name} is read-only but declares mutating tools: "
                    + ", ".join(mutating)
                )
        return self

    @property
    def effective_tool_policy(self) -> ToolPolicy:
        return self.tool_policy or ToolPolicy()


def _deep_merge(base: Any, overlay: Any) -> Any:
    """Merge mappings recursively; every other overlay value, including lists, replaces."""
    if isinstance(base, dict) and isinstance(overlay, dict):
        merged = deepcopy(base)
        for key, value in overlay.items():
            merged[key] = _deep_merge(merged[key], value) if key in merged else deepcopy(value)
        return merged
    return deepcopy(overlay)


def _resolve_extend_path(value: str, parent: Path) -> Path:
    parsed = urlparse(value)
    if parsed.scheme and parsed.scheme != "file":
        raise ValueError(f"Only local file extends are supported, got: {value}")
    raw = Path(unquote(parsed.path) if parsed.scheme == "file" else value).expanduser()
    return raw if raw.is_absolute() else parent / raw


def _read_yaml_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Manifest not found: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Manifest must be a YAML mapping: {path}")
    return data


def _load_resolved_dict(path: Path, stack: tuple[Path, ...] = ()) -> dict[str, Any]:
    resolved = path.expanduser().resolve()
    if resolved in stack:
        chain = " -> ".join(str(item) for item in (*stack, resolved))
        raise ValueError(f"Circular extends chain detected: {chain}")

    raw = _read_yaml_object(resolved)
    merged: dict[str, Any] = {}
    for item in raw.get("extends", []):
        if not isinstance(item, str):
            raise ValueError(f"extends entries must be strings in {resolved}")
        base_path = _resolve_extend_path(item, resolved.parent)
        merged = _deep_merge(merged, _load_resolved_dict(base_path, (*stack, resolved)))

    overlay = {key: value for key, value in raw.items() if key != "extends"}
    return _deep_merge(merged, overlay)


def _schema_path() -> Path:
    packaged = files("glovebox").joinpath("glovebox.schema.json")
    if packaged.is_file():
        return Path(str(packaged))
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "spec" / "glovebox.schema.json"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "glovebox.schema.json is not packaged and no repository spec copy was found"
    )


def _schema() -> dict[str, Any]:
    import json

    return json.loads(_schema_path().read_text(encoding="utf-8"))


def _error_path(error: Any) -> str:
    path = "$"
    for part in error.absolute_path:
        path += f"[{part}]" if isinstance(part, int) else f".{part}"
    if error.validator == "additionalProperties" and isinstance(error.instance, dict):
        allowed = set(error.schema.get("properties", {}))
        extras = sorted(set(error.instance) - allowed)
        if extras:
            path += f".{extras[0]}"
    return path


def validate_manifest_dict(data: dict[str, Any]) -> list[str]:
    """Return JSON Schema validation errors as stable, user-readable messages."""
    validator = Draft202012Validator(_schema())
    errors = sorted(validator.iter_errors(data), key=lambda error: list(error.absolute_path))
    return [f"{_error_path(error)}: {error.message}" for error in errors]


def load_manifest(path: str | Path) -> GloveboxManifest:
    """Load a manifest, resolve local extends left-to-right, then validate it."""
    resolved_data = _load_resolved_dict(Path(path))
    errors = validate_manifest_dict(resolved_data)
    if errors:
        raise ValueError("Invalid Glovebox manifest:\n" + "\n".join(errors))
    try:
        return GloveboxManifest.model_validate(resolved_data)
    except ValidationError as exc:
        raise ValueError(f"Invalid Glovebox manifest:\n{exc}") from exc
