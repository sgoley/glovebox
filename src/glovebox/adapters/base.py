"""Shared guardrails for credential-free cloud carve-out adapters."""

from __future__ import annotations

import re
from abc import abstractmethod
from typing import Any, NoReturn, Self

import sqlglot
from sqlglot import exp

from glovebox.adapters.sql import validate_readonly_sql
from glovebox.manifest import Profile
from glovebox.protocols.engine import CheckpointRef, EngineAdapter, EngineState

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_NAMESPACE = re.compile(r"[A-Za-z0-9_.-]+")
_NAMESPACE_SUFFIX = re.compile(r"^_[a-zA-Z0-9_]{1,40}$")
_TEMPLATE_TOKEN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\{([A-Za-z_][A-Za-z0-9_]*)\}")
_UNRESOLVED_TEMPLATE = re.compile(r"(?:\$\{[^}]+\}|\{[a-zA-Z_][a-zA-Z0-9_]*\})")
_TEMPLATE_VARS = {"RUN_ID", "TICKET_ID", "PR_NUMBER", "GIT_SHA8"}


class AdapterNotBoundError(NotImplementedError):
    """Raised when live cloud execution is attempted without a host-side executor."""


def resolve_namespace_family(base_namespace: str, suffixes: list[str] | None) -> list[str]:
    """Resolve a base namespace plus ordered suffixes into a deduplicated family."""
    if not base_namespace or not _NAMESPACE.fullmatch(base_namespace):
        raise ValueError(f"Invalid base cloud namespace: {base_namespace!r}")
    names = []
    seen = set()
    for suffix in suffixes or [""]:
        if suffix != "" and not _NAMESPACE_SUFFIX.fullmatch(suffix):
            raise ValueError(f"Invalid namespace suffix: {suffix!r}")
        name = f"{base_namespace}{suffix}"
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _table_namespace_candidates(table: exp.Table) -> list[str]:
    catalog = table.catalog
    db = table.db
    candidates = []
    if catalog and db:
        candidates.extend((f"{catalog}.{db}", db, catalog))
    elif db:
        candidates.append(db)
    elif catalog:
        candidates.append(catalog)
    return list(dict.fromkeys(candidate for candidate in candidates if candidate))


def _where_contains_token(where_sql: str, token: str) -> bool:
    pattern = rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])"
    return re.search(pattern, where_sql, flags=re.IGNORECASE) is not None


def check_namespace_policy(
    sql: str,
    namespace_policies: dict[str, Any] | None,
    *,
    operation: str = "ad_hoc_query",
) -> None:
    """Enforce external-table namespace policy guardrails for ad-hoc SQL."""
    if not namespace_policies or operation != "ad_hoc_query":
        return
    try:
        statements = sqlglot.parse(sql)
    except sqlglot.errors.ParseError as exc:
        raise ValueError(f"Invalid SQL: {exc}") from exc

    referenced: list[str] = []
    where_parts: list[str] = []
    for statement in statements:
        if statement is None:
            continue
        cte_names = {cte.alias_or_name for cte in statement.find_all(exp.CTE)}
        for table in statement.find_all(exp.Table):
            if table.name in cte_names and not table.db and not table.catalog:
                continue
            referenced.extend(_table_namespace_candidates(table))
        where_parts.extend(where.sql() for where in statement.find_all(exp.Where))

    referenced = list(dict.fromkeys(referenced))
    where_sql = " ".join(where_parts)
    for namespace in referenced:
        policy = namespace_policies.get(namespace)
        if hasattr(policy, "model_dump"):
            policy = policy.model_dump(by_alias=True)
        if not isinstance(policy, dict):
            continue
        blocked = policy.get("blockAdHocQueries", policy.get("block_ad_hoc_queries", False))
        if not blocked:
            continue
        required = policy.get("requiredPredicates", policy.get("required_predicates", []))
        if not required:
            raise PermissionError(f"ad-hoc query against namespace {namespace!r} is blocked")
        missing = [
            str(token)
            for token in required
            if not _where_contains_token(where_sql, str(token))
        ]
        if missing:
            raise PermissionError(
                f"ad-hoc query against namespace {namespace!r} requires predicates: "
                + ", ".join(missing)
            )


class CloudCarveOutAdapter(EngineAdapter):
    """Dry-run cloud carve-out adapter with shared validation and unbound live methods."""

    engine_name = "cloud"
    default_orphan_prefix = "_sandbox_"

    def __init__(
        self,
        profile: Profile,
        *,
        run_id: str | None = None,
        template_vars: dict[str, Any] | None = None,
    ) -> None:
        self.profile = profile
        self.run_id = run_id or "dry_run"
        merged_template_vars = dict(self._configured_template_vars())
        if template_vars:
            merged_template_vars.update(template_vars)
        self.target_namespace = self._resolve_target_namespace(
            profile.target_namespace, self.run_id, template_vars=merged_template_vars
        )
        self._validate_profile()

    @classmethod
    def from_profile(
        cls,
        profile: Profile,
        *,
        run_id: str | None = None,
        template_vars: dict[str, Any] | None = None,
    ) -> Self:
        return cls(profile, run_id=run_id, template_vars=template_vars)

    @property
    def engine_options(self) -> dict[str, Any]:
        return self.profile.engine_options

    @property
    def orphan_prefix(self) -> str:
        sweep = self.profile.orphan_sweep
        if sweep and sweep.namespace_prefix:
            return sweep.namespace_prefix
        return self.default_orphan_prefix

    @property
    def namespace_suffixes(self) -> list[str] | None:
        value = self._profile_option(
            "namespace_suffixes", "namespaceSuffixes", "namespace_suffixes"
        )
        return list(value) if isinstance(value, list) else value

    @property
    def namespace_family(self) -> list[str]:
        return resolve_namespace_family(self.target_namespace, self.namespace_suffixes)

    @property
    def namespace_policies(self) -> dict[str, Any] | None:
        value = self._profile_option(
            "namespace_policies", "namespacePolicies", "namespace_policies"
        )
        return value if isinstance(value, dict) else None

    @property
    def retain_hours(self) -> int | None:
        value = self._profile_option("retain_hours", "retainHours", "retain_hours")
        return int(value) if value is not None else None

    @property
    def time_travel_at(self) -> str | None:
        value = self._profile_option("time_travel_at", "timeTravelAt", "time_travel_at")
        if value is None:
            return None
        if hasattr(value, "isoformat"):
            return str(value.isoformat())
        return str(value)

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
        check_namespace_policy(sql, self.namespace_policies)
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
                "namespaceFamily": list(self.namespace_family),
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
    def _resolve_target_namespace(
        template: str | None,
        run_id: str,
        *,
        template_vars: dict[str, Any] | None = None,
    ) -> str:
        if template is None or not template.strip():
            raise ValueError("cloud carve-out profiles require targetNamespace")
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"Invalid run identifier for cloud namespace resolution: {run_id!r}")

        values: dict[str, str] = {"RUN_ID": run_id}
        for key, value in (template_vars or {}).items():
            canonical = str(key).upper()
            if canonical in _TEMPLATE_VARS and value is not None:
                values[canonical] = str(value)

        def replace(match: re.Match[str]) -> str:
            key = match.group(1) or match.group(2)
            canonical = key.upper()
            if canonical not in _TEMPLATE_VARS:
                raise ValueError(f"Unknown targetNamespace template placeholder: {key!r}")
            value = values.get(canonical)
            if value is None:
                raise ValueError(
                    f"targetNamespace template placeholder {key!r} has no supplied value"
                )
            if not _RUN_ID.fullmatch(value):
                raise ValueError(
                    f"Unsafe targetNamespace template value for {canonical}: {value!r}"
                )
            return value

        resolved = _TEMPLATE_TOKEN.sub(replace, template.strip())
        if _UNRESOLVED_TEMPLATE.search(resolved):
            raise ValueError(f"targetNamespace contains an unresolved template: {template!r}")
        if not _NAMESPACE.fullmatch(resolved):
            raise ValueError(f"Invalid resolved cloud target namespace: {resolved!r}")
        return resolved

    def _configured_template_vars(self) -> dict[str, Any]:
        configured = self.profile.engine_options.get(
            "templateVars"
        ) or self.profile.engine_options.get("template_variables")
        return dict(configured) if isinstance(configured, dict) else {}

    def _profile_option(self, attribute: str, *option_names: str) -> Any:
        value = getattr(self.profile, attribute, None)
        if value not in (None, [], {}):
            return value
        for name in option_names:
            if name in self.engine_options:
                return self.engine_options[name]
        return value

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
            "inside the Glovebox container. Use plan_provision(), plan_teardown(), and "
            "plan_orphan_sweep() for deterministic dry-run output."
        )
