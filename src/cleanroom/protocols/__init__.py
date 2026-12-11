"""Abstract contracts for the eight Clean Room layers."""

from cleanroom.protocols.clock import ClockController
from cleanroom.protocols.engine import CheckpointRef, EngineAdapter, EngineState
from cleanroom.protocols.guardrail import CostGuard, PolicyEnforcer, QueryAuditEvent, SecretBroker
from cleanroom.protocols.orchestration import (
    AgentOrchestrator,
    DelegationRequest,
    DelegationResult,
    RolePromptResolver,
)
from cleanroom.protocols.seeder import DataSeeder, PiiTransform, Sanitizer, SeedReport
from cleanroom.protocols.shim import HttpReplayShim, OrchestratorShim, StorageShim
from cleanroom.protocols.snapshot import SnapshotArtifact, UpstreamSnapshotCollector
from cleanroom.protocols.tooling import (
    GovernedTool,
    ToolInvocation,
    ToolPolicyViolationError,
    ToolRegistry,
    ToolResult,
)
from cleanroom.protocols.verifier import VerificationResult, VerificationStatus, Verifier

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
