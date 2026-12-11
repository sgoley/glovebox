"""Clean Room manifest parsing, validation, and sandbox adapter contracts."""

from cleanroom.adapters import (
    PRIMARY_ENGINE_ADAPTERS,
    AdapterNotBoundError,
    BigQueryEngineAdapter,
    DatabricksEngineAdapter,
    DuckDBEngineAdapter,
    SnowflakeEngineAdapter,
    get_engine_adapter,
)
from cleanroom.manifest import (
    AgentsConfig,
    CleanRoomManifest,
    DirectorAgentConfig,
    OrphanSweepPolicy,
    PromptConfig,
    ToolPolicy,
    UpstreamSnapshot,
    WorkerAgentConfig,
    load_manifest,
    validate_manifest_dict,
)
from cleanroom.prompts import BUILTIN_PROMPTS, resolve_role_prompt
from cleanroom.protocols import (
    AgentOrchestrator,
    DelegationRequest,
    DelegationResult,
    GovernedTool,
    RolePromptResolver,
    SnapshotArtifact,
    ToolInvocation,
    ToolPolicyViolationError,
    ToolRegistry,
    ToolResult,
    UpstreamSnapshotCollector,
)

__version__ = "0.1.0a1"

__all__ = [
    "AgentOrchestrator",
    "AgentsConfig",
    "BUILTIN_PROMPTS",
    "CleanRoomManifest",
    "DelegationRequest",
    "DelegationResult",
    "DirectorAgentConfig",
    "PRIMARY_ENGINE_ADAPTERS",
    "AdapterNotBoundError",
    "BigQueryEngineAdapter",
    "DatabricksEngineAdapter",
    "DuckDBEngineAdapter",
    "GovernedTool",
    "OrphanSweepPolicy",
    "PromptConfig",
    "RolePromptResolver",
    "SnowflakeEngineAdapter",
    "SnapshotArtifact",
    "ToolInvocation",
    "ToolPolicy",
    "ToolPolicyViolationError",
    "ToolRegistry",
    "ToolResult",
    "UpstreamSnapshot",
    "UpstreamSnapshotCollector",
    "WorkerAgentConfig",
    "__version__",
    "load_manifest",
    "get_engine_adapter",
    "resolve_role_prompt",
    "validate_manifest_dict",
]
