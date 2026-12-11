"""Shared guardrails for credential-free cloud carve-out adapters."""

from __future__ import annotations

import re
from abc import abstractmethod
from typing import Any, NoReturn, Self

from cleanroom.adapters.sql import validate_readonly_sql
from cleanroom.manifest import Profile
from cleanroom.protocols.engine import CheckpointRef, EngineAdapter, EngineState

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_NAMESPACE = re.compile(r"[A-Za-z0-9_.-]+")
_UNRESOLVED_TEMPLATE = re.compile(r"(?:\$\{[^}]+\}|\{[a-zA-Z_][a-zA-Z0-9_]*\})")


class AdapterNotBoundError(NotImplementedError):
    """Raised when live cloud execution is attempted without a host-side executor."""


class CloudCarveOutAdapter(EngineAdapter):
    """Dry-run cloud carve-out adapter with shared validation and unbound live methods."""

    engine_name = "cloud"
    default_orphan_prefix = "_sandbox_"

    def __init__(self, profile: Profile, *, run_id: str | None = None) -> None:
        self.profile = profile
        self.run_id = run_id or "dry_run"
        self.target_namespace = self._resolve_target_namespace(
            profile.target_namespace, self.run_id
        )
        self._validate_profile()

    @classmethod
    def from_profile(cls, profile: Profile, *, run_id: str | None = None) -> Self:
        return cls(profile, run_id=run_id)

    @property
    def engine_options(self) -> dict[str, Any]:
        return self.profile.engine_options

    @property
    def orphan_prefix(self) -> str:
        sweep = self.profile.orphan_sweep
        if sweep and sweep.namespace_prefix:
            return sweep.namespace_prefix
        return self.default_orphan_prefix

    def provision(self) -> EngineState:
        self._raise_unbound("provision the carve-out")

    def checkpoint(self, name: str) -> CheckpointRef:
        self._raise_unbound(f"create checkpoint {name!r}")

    def restore(self, name: str) -> EngineState:
        self._raise_unbound(f"restore checkpoint {name!r}")

    def reset(self) -> EngineState:
        self._raise_unbound("reset the carve-out to its baseline")

    def teardown(self) -> None:
        self._raise_unbound("tear down the carve-out")

    def execute_readonly(self, sql: str) -> list[dict[str, Any]]:
        self.validate_readonly_sql(sql)
        self._raise_unbound("execute read-only SQL")

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        self._validate_sweep_arguments(prefix, max_age_minutes)
        self._raise_unbound("sweep orphaned cloud namespaces")

    def status(self) -> EngineState:
        return EngineState(
            engine=self.engine_name,
            mode=self.profile.mode,
            ready=False,
            location=self.target_namespace,
            metadata={
                "bound": False,
                "runId": self.run_id,
                "ttlMinutes": self.profile.ttl_minutes,
                "orphanPrefix": self.orphan_prefix,
                "readOnlyNamespaces": list(self.profile.read_only_namespaces),
            },
        )

    @abstractmethod
    def plan_provision(self) -> list[str]:
        """Return deterministic host-side steps needed to provision the carve-out."""
        raise NotImplementedError

    @abstractmethod
    def plan_teardown(self) -> list[str]:
        """Return deterministic host-side steps needed to tear down the carve-out."""
        raise NotImplementedError

    @abstractmethod
    def plan_orphan_sweep(self, prefix: str, max_age_minutes: int) -> list[str]:
        """Return deterministic host-side steps needed to reclaim stale namespaces."""
        raise NotImplementedError

    @staticmethod
    def validate_readonly_sql(sql: str) -> None:
        validate_readonly_sql(sql)

    def _validate_profile(self) -> None:
        if self.profile.mode not in ("clone", "hybrid"):
            raise ValueError(
                f"{self.engine_name} profiles must use mode 'clone' or 'hybrid', "
                f"got {self.profile.mode!r}"
            )
        if self.profile.ttl_minutes is None or self.profile.ttl_minutes < 1:
            raise ValueError(f"{self.engine_name} profiles require ttlMinutes of at least 1")

        sweep = self.profile.orphan_sweep
        if sweep and sweep.namespace_prefix is not None and not sweep.namespace_prefix.strip():
            raise ValueError("orphanSweep.namespacePrefix must not be empty")
        if sweep and sweep.namespace_prefix and not _NAMESPACE.fullmatch(sweep.namespace_prefix):
            raise ValueError(f"Invalid orphan sweep namespace prefix: {sweep.namespace_prefix!r}")

        limits = self.profile.limits
        if (
            limits
            and limits.max_bytes_billed is not None
            and limits.max_total_bytes_billed is not None
            and limits.max_bytes_billed > limits.max_total_bytes_billed
        ):
            raise ValueError("limits.maxBytesBilled must not exceed limits.maxTotalBytesBilled")

    @staticmethod
    def _resolve_target_namespace(template: str | None, run_id: str) -> str:
        if template is None or not template.strip():
            raise ValueError("cloud carve-out profiles require targetNamespace")
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"Invalid run identifier for cloud namespace resolution: {run_id!r}")
        resolved = (
            template.strip()
            .replace("${RUN_ID}", run_id)
            .replace("${run_id}", run_id)
            .replace("{run_id}", run_id)
        )
        if _UNRESOLVED_TEMPLATE.search(resolved):
            raise ValueError(f"targetNamespace contains an unresolved template: {template!r}")
        if not _NAMESPACE.fullmatch(resolved):
            raise ValueError(f"Invalid resolved cloud target namespace: {resolved!r}")
        return resolved

    @staticmethod
    def _validate_sweep_arguments(prefix: str, max_age_minutes: int) -> None:
        if not prefix or not prefix.strip():
            raise ValueError("orphan sweep prefix must not be empty")
        if max_age_minutes < 1:
            raise ValueError("orphan sweep max_age_minutes must be at least 1")

    def _read_only_namespaces_text(self) -> str:
        return ", ".join(self.profile.read_only_namespaces) or "none configured"

    def _source_namespaces(self, *option_names: str) -> list[str]:
        for name in option_names:
            value = self.engine_options.get(name)
            if isinstance(value, str) and value:
                return [value]
            if isinstance(value, list) and value:
                return [str(item) for item in value]
        return list(self.profile.read_only_namespaces)

    def _limit_parts(self) -> list[str]:
        limits = self.profile.limits
        if limits is None:
            return []
        parts = []
        if limits.timeout_seconds is not None:
            parts.append(f"timeoutSeconds={limits.timeout_seconds}")
        if limits.max_bytes_billed is not None:
            parts.append(f"maxBytesBilled={limits.max_bytes_billed}")
        if limits.max_total_bytes_billed is not None:
            parts.append(f"maxTotalBytesBilled={limits.max_total_bytes_billed}")
        if limits.max_queries is not None:
            parts.append(f"maxQueries={limits.max_queries}")
        return parts

    def _raise_unbound(self, action: str) -> NoReturn:
        raise AdapterNotBoundError(
            f"{self.__class__.__name__} cannot {action} inside the sandbox. "
            "Bind a cloud client or host-broker executor on the trusted host to perform "
            f"live {self.engine_name} operations; credentials are intentionally unavailable "
            "inside the Clean Room container. Use plan_provision(), plan_teardown(), and "
            "plan_orphan_sweep() for deterministic dry-run output."
        )
