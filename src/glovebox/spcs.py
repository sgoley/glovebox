"""Declarative Snowpark Container Services spec and DDL renderer."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import yaml

from glovebox.manifest import GloveboxManifest, Profile, SpcsConfig

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_.$-]*$")
_IMAGE_REPOSITORY_SEGMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


@dataclass(frozen=True)
class SpcsRenderBundle:
    """Rendered SPCS container specs and accompanying Snowflake DDL."""

    topology: str
    specs: dict[str, str]
    deploy_sql: str


def _sql_identifier(value: str) -> str:
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"unsafe Snowflake identifier: {value!r}")
    return value


def _stage_name(stage: str) -> str:
    return _sql_identifier(stage.removeprefix("@"))


def _stage_ref(stage: str) -> str:
    return "@" + _stage_name(stage)


def _image_repository_parts(repository: str) -> list[str]:
    value = repository.strip()
    if not value:
        raise ValueError("imageRepository must not be empty")
    if value.startswith("/"):
        parts = value[1:].split("/")
        if len(parts) != 3:
            raise ValueError("imageRepository path form must be /DB/SCHEMA/REPO")
    else:
        parts = value.split(".")
        if not 1 <= len(parts) <= 3:
            raise ValueError(
                "imageRepository dot form must be REPO, SCHEMA.REPO, or DB.SCHEMA.REPO"
            )
    for part in parts:
        if not _IMAGE_REPOSITORY_SEGMENT.fullmatch(part):
            raise ValueError(f"unsafe Snowflake image repository segment: {part!r}")
    return parts


def _image_repository_sql(repository: str) -> str:
    return ".".join(_image_repository_parts(repository))


def _image_repository_path(repository: str) -> str:
    return "/" + "/".join(part.lower() for part in _image_repository_parts(repository))


def _image_ref(spcs: SpcsConfig, image_ref: str | None) -> str:
    if image_ref:
        return image_ref
    repository = spcs.image_repository or "GLOVEBOX_IMAGE_REPOSITORY"
    return f"{_image_repository_path(repository)}/glovebox-harness:latest"


def _resources(profile: Profile) -> dict[str, dict[str, str]]:
    limits = profile.limits
    memory = f"{limits.memory_mb}Mi" if limits and limits.memory_mb else "512Mi"
    cpu = str(limits.threads) if limits and limits.threads else "1"
    return {"requests": {"memory": memory, "cpu": cpu}, "limits": {"memory": memory, "cpu": cpu}}


def _env(manifest: GloveboxManifest, profile: Profile) -> dict[str, str]:
    env = {
        "GLOVEBOX_SELFTEST": "1",
        "GLOVEBOX_REQUIRE_RO_FIXTURES": "1",
        "GLOVEBOX_TIMEZONE": manifest.time.timezone if manifest.time else "UTC",
    }
    if manifest.time and manifest.time.as_of:
        env["GLOVEBOX_AS_OF"] = manifest.time.as_of.isoformat()
    if profile.limits and profile.limits.timeout_seconds:
        env["GLOVEBOX_TIMEOUT_SECONDS"] = str(profile.limits.timeout_seconds)
    return env


def _volumes(spcs: SpcsConfig, *, include_workspace: bool = True) -> list[dict[str, Any]]:
    volumes = [
        {"name": "fixtures", "source": _stage_ref(spcs.fixtures_stage)},
        {"name": "state", "source": "memory", "size": "1Gi"},
        {"name": "artifacts", "source": _stage_ref(spcs.artifacts_stage)},
    ]
    if include_workspace:
        volumes.insert(0, {"name": "workspace", "source": _stage_ref(spcs.workspace_stage)})
    return volumes


def _volume_mounts(*, include_workspace: bool = True) -> list[dict[str, Any]]:
    mounts = []
    if include_workspace:
        mounts.append({"name": "workspace", "mountPath": "/workspace"})
    mounts.extend(
        [
            {"name": "fixtures", "mountPath": "/fixtures", "readOnly": True},
            {"name": "state", "mountPath": "/state"},
            {"name": "artifacts", "mountPath": "/artifacts"},
        ]
    )
    return mounts


def _container(
    name: str,
    image: str,
    manifest: GloveboxManifest,
    profile: Profile,
    env: dict[str, str] | None = None,
    *,
    include_workspace: bool = True,
) -> dict[str, Any]:
    merged_env = _env(manifest, profile)
    if env:
        merged_env.update(env)
    return {
        "name": name,
        "image": image,
        "env": merged_env,
        "resources": _resources(profile),
        "volumeMounts": _volume_mounts(include_workspace=include_workspace),
    }


def _service_spec(
    name: str,
    image: str,
    manifest: GloveboxManifest,
    profile: Profile,
    spcs: SpcsConfig,
    *,
    env: dict[str, str] | None = None,
    endpoints: list[dict[str, Any]] | None = None,
    include_workspace: bool = True,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "spec": {
            "containers": [
                _container(
                    name,
                    image,
                    manifest,
                    profile,
                    env,
                    include_workspace=include_workspace,
                )
            ],
            "volumes": _volumes(spcs, include_workspace=include_workspace),
        }
    }
    if endpoints:
        spec["spec"]["endpoints"] = endpoints
    return spec


def _dump_spec(spec: dict[str, Any]) -> str:
    return yaml.safe_dump(spec, sort_keys=False)


def _service_names(profile_name: str) -> tuple[str, str, str]:
    base = re.sub(r"[^A-Za-z0-9_]", "_", profile_name).upper() or "PROFILE"
    return (
        f"GLOVEBOX_{base}",
        f"GLOVEBOX_{base}_HARNESS",
        f"GLOVEBOX_{base}_SANDBOX",
    )


def _ownership_block(name: str, role: str, body: str) -> str:
    return f"-- {name} is owned by {role}; apply this statement while using {role}.\n{body}"


def _service_ddl(
    spcs: SpcsConfig,
    service_name: str,
    spec_yaml: str,
    *,
    role: str,
    execute_as_job: bool,
) -> str:
    pool = _sql_identifier(spcs.compute_pool)
    service = _sql_identifier(service_name)
    eai = ""
    if spcs.external_access_integrations:
        integrations = ", ".join(
            _sql_identifier(item) for item in spcs.external_access_integrations
        )
        eai = f"\n  EXTERNAL_ACCESS_INTEGRATIONS = ({integrations})"
    specification = "$$\n" + spec_yaml.rstrip() + "\n$$"
    if execute_as_job:
        body = (
            f"EXECUTE JOB SERVICE\n"
            f"  IN COMPUTE POOL {pool}\n"
            f"  NAME = {service}\n"
            f"  FROM SPECIFICATION\n{specification}{eai};"
        )
    else:
        body = (
            f"CREATE SERVICE IF NOT EXISTS {service}\n"
            f"  IN COMPUTE POOL {pool}\n"
            f"  FROM SPECIFICATION\n{specification}{eai}\n"
            f"  MIN_INSTANCES = 1\n"
            f"  MAX_INSTANCES = 1;"
        )
    return _ownership_block(service, role, body)


def _deploy_sql(
    manifest: GloveboxManifest,
    profile_name: str,
    profile: Profile,
    spcs: SpcsConfig,
    specs: dict[str, str],
) -> str:
    service_name, harness_name, sandbox_name = _service_names(profile_name)
    repository = _image_repository_sql(spcs.image_repository or "GLOVEBOX_IMAGE_REPOSITORY")
    compute_pool = _sql_identifier(spcs.compute_pool)
    stages = [spcs.fixtures_stage, spcs.artifacts_stage, spcs.workspace_stage]
    service_role = _sql_identifier(spcs.service_role)
    sandbox_role = _sql_identifier(spcs.sandbox_role)
    warehouse = _sql_identifier(spcs.warehouse or "GLOVEBOX_WH")
    read_only = profile.read_only_namespaces
    sweep = profile.orphan_sweep
    sweep_prefix = (
        sweep.namespace_prefix if sweep and sweep.namespace_prefix else "CLONE_SANDBOX_"
    )
    sweep_age = sweep.max_age_minutes if sweep else 180

    lines = [
        "-- Glovebox Snowpark Container Services deployment.",
        "-- Rendered declaratively; review least-privilege grants before applying.",
        f"-- Zero-egress posture: useCortexInference={str(spcs.use_cortex_inference).lower()}",
        f"-- externalAccessIntegrations={len(spcs.external_access_integrations)} configured",
        f"-- topology={spcs.topology} executionMode={spcs.execution_mode}",
        "",
        f"CREATE IMAGE REPOSITORY IF NOT EXISTS {repository};",
    ]
    for stage in stages:
        lines.append(
            f"CREATE STAGE IF NOT EXISTS {_stage_name(stage)} "
            "ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE');"
        )
    lines.extend(
        [
            f"CREATE COMPUTE POOL IF NOT EXISTS {compute_pool}",
            "  MIN_NODES = 0",
            "  MAX_NODES = 1",
            "  INSTANCE_FAMILY = CPU_X64_XS;",
            "",
            f"CREATE ROLE IF NOT EXISTS {service_role};",
            f"CREATE ROLE IF NOT EXISTS {sandbox_role};",
            f"GRANT CREATE DATABASE ON ACCOUNT TO ROLE {service_role};",
            f"GRANT USAGE ON COMPUTE POOL {compute_pool} TO ROLE {service_role};",
            f"GRANT READ ON IMAGE REPOSITORY {repository} TO ROLE {service_role};",
        ]
    )
    for stage in stages:
        lines.append(f"GRANT READ ON STAGE {_stage_name(stage)} TO ROLE {service_role};")
    lines.append(f"GRANT USAGE ON WAREHOUSE {warehouse} TO ROLE {service_role};")
    if spcs.topology == "two-service":
        lines.extend(
            [
                f"GRANT USAGE ON COMPUTE POOL {compute_pool} TO ROLE {sandbox_role};",
                f"GRANT READ ON STAGE {_stage_name(spcs.fixtures_stage)} TO ROLE {sandbox_role};",
                "-- No warehouse grants are made to "
                f"{sandbox_role}; warehouse authority stays with {service_role}.",
            ]
        )
    if read_only:
        for namespace in read_only:
            database = _sql_identifier(namespace.split(".")[0])
            lines.extend(
                [
                    f"GRANT USAGE ON DATABASE {database} TO ROLE {service_role};",
                    f"GRANT USAGE ON ALL SCHEMAS IN DATABASE {database} TO ROLE {service_role};",
                    f"GRANT SELECT ON ALL TABLES IN DATABASE {database} TO ROLE {service_role};",
                ]
            )
    else:
        lines.append("-- readOnlyNamespaces: none configured; no upstream data grants rendered.")

    lines.append("")
    execute_as_job = spcs.execution_mode == "job-service"
    if spcs.topology == "single-service":
        lines.append(
            _service_ddl(
                spcs,
                service_name,
                specs["service_spec.yaml"],
                role=service_role,
                execute_as_job=execute_as_job,
            )
        )
    else:
        lines.append(
            _service_ddl(
                spcs,
                harness_name,
                specs["harness_spec.yaml"],
                role=service_role,
                execute_as_job=execute_as_job,
            )
        )
        lines.append("")
        lines.append(
            _service_ddl(
                spcs,
                sandbox_name,
                specs["sandbox_spec.yaml"],
                role=sandbox_role,
                execute_as_job=execute_as_job,
            )
        )

    if sweep is None or sweep.enabled:
        lines.extend(
            [
                "",
                "-- Hourly orphan sweep drops expired carve-out databases in the managed prefix.",
                "CREATE TASK IF NOT EXISTS GLOVEBOX_"
                f"{re.sub(r'[^A-Za-z0-9_]', '_', profile_name).upper()}_ORPHAN_SWEEP",
                f"  WAREHOUSE = {warehouse}",
                "  SCHEDULE = '60 MINUTE'",
                "AS",
                "  DECLARE",
                "    orphan RECORD;",
                "  BEGIN",
                f"    FOR orphan IN (SHOW DATABASES LIKE '{sweep_prefix}%') DO",
                "      IF (orphan.\"created_on\" < DATEADD('minute', "
                f"-{sweep_age}, CURRENT_TIMESTAMP())) THEN",
                "        EXECUTE IMMEDIATE 'DROP DATABASE IF EXISTS ' || orphan.\"name\";",
                "      END IF;",
                "    END FOR;",
                "  END;",
            ]
        )
    return "\n".join(lines) + "\n"


def render_spcs_bundle(
    manifest: GloveboxManifest, profile_name: str, image_ref: str | None = None
) -> SpcsRenderBundle:
    """Render SPCS service specs and idempotent Snowflake DDL for a Snowflake profile."""
    try:
        profile = manifest.profiles[profile_name]
    except KeyError as exc:
        raise ValueError(f"Profile not found: {profile_name}") from exc
    if profile.engine != "snowflake":
        raise ValueError(f"SPCS rendering requires a snowflake profile, got {profile.engine!r}")
    spcs = profile.spcs or SpcsConfig()
    image = _image_ref(spcs, image_ref)

    if spcs.topology == "single-service":
        spec = _service_spec("glovebox", image, manifest, profile, spcs)
        specs = {"service_spec.yaml": _dump_spec(spec)}
    else:
        harness = _service_spec(
            "harness",
            image,
            manifest,
            profile,
            spcs,
            endpoints=[{"name": "governed-tools", "port": 8080, "public": False}],
        )
        sandbox = _service_spec(
            "sandbox",
            image,
            manifest,
            profile,
            spcs,
            env={"GLOVEBOX_HARNESS_URL": "http://glovebox-harness:8080"},
            include_workspace=True,
        )
        specs = {
            "harness_spec.yaml": _dump_spec(harness),
            "sandbox_spec.yaml": _dump_spec(sandbox),
        }
    return SpcsRenderBundle(
        topology=spcs.topology,
        specs=specs,
        deploy_sql=_deploy_sql(manifest, profile_name, profile, spcs, specs),
    )
