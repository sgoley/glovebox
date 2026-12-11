"""Abstract contracts for the eight Glovebox layers."""

from glovebox.protocols.clock import ClockController
from glovebox.protocols.engine import CheckpointRef, EngineAdapter, EngineState
from glovebox.protocols.guardrail import CostGuard, PolicyEnforcer, QueryAuditEvent, SecretBroker
from glovebox.protocols.orchestration import (
    AgentOrchestrator,
    DelegationRequest,
    DelegationResult,
    RolePromptResolver,
)
from glovebox.protocols.seeder import DataSeeder, PiiTransform, Sanitizer, SeedReport
from glovebox.protocols.shim import HttpReplayShim, OrchestratorShim, StorageShim
from glovebox.protocols.snapshot import SnapshotArtifact, UpstreamSnapshotCollector
from glovebox.protocols.tooling import (
    GovernedTool,
    ToolInvocation,
    ToolPolicyViolationError,
    ToolRegistry,
    ToolResult,
)
from glovebox.protocols.verifier import VerificationResult, VerificationStatus, Verifier

__all__ = [
    "CheckpointRef",
    "ClockController",
    "AgentOrchestrator",
    "CostGuard",
    "DelegationRequest",
    "DelegationResult",
    "DataSeeder",
    "EngineAdapter",
    "EngineState",
    "GovernedTool",
    "HttpReplayShim",
    "OrchestratorShim",
    "PiiTransform",
    "PolicyEnforcer",
    "QueryAuditEvent",
    "RolePromptResolver",
    "Sanitizer",
    "SecretBroker",
    "SeedReport",
    "SnapshotArtifact",
    "StorageShim",
    "ToolInvocation",
    "ToolPolicyViolationError",
    "ToolRegistry",
    "ToolResult",
    "UpstreamSnapshotCollector",
    "VerificationResult",
    "VerificationStatus",
    "Verifier",
]
