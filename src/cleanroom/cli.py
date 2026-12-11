"""Slim command line interface for Clean Room manifests."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

import yaml

from cleanroom.adapters import (
    PRIMARY_ENGINE_ADAPTERS,
    AdapterNotBoundError,
    get_engine_adapter,
)
from cleanroom.manifest import CleanRoomManifest, Profile, load_manifest
from cleanroom.prompts import resolve_role_prompt
from cleanroom.protocols.engine import EngineAdapter
from cleanroom.spcs import render_spcs_bundle


def _manifest_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "manifest", nargs="?", default="cleanroom.yaml", help="Path to cleanroom.yaml"
    )


def _load(path: str) -> CleanRoomManifest:
    return load_manifest(Path(path))


def _select_profile(manifest: CleanRoomManifest, name: str | None) -> tuple[str, Profile]:
    selected = name or manifest.default_profile or next(iter(manifest.profiles))
    try:
        return selected, manifest.profiles[selected]
    except KeyError as exc:
        raise ValueError(f"Profile not found: {selected}") from exc


def _print_agents(manifest: CleanRoomManifest) -> None:
    agents = manifest.agents
    if agents is None:
        print("agents: none")
        return
    print("agents:")
    print(f"  topology: {agents.topology}")
    if agents.budgets:
        print(f"  budgets: {agents.budgets.model_dump(by_alias=True)}")
    if agents.projection:
        print(f"  projection: {agents.projection.model_dump(by_alias=True)}")
    if agents.director is not None:
        director = agents.director
        operations = ",".join(director.operations) if director.operations else "none"
        writable = ",".join(director.writable_paths) if director.writable_paths else "none"
        tools = ",".join(director.allowed_tools) if director.allowed_tools else "none"
        print(
            f"  director: model={director.model} provider={director.provider} "
            f"operations={operations} writablePaths={writable} allowedTools={tools}"
        )
        print(
            f"    maxConcurrentWorkers={director.max_concurrent_workers} "
            f"maxDelegationDepth={director.max_delegation_depth}"
        )
    else:
        print("  director: none")
    print("  workers:")
    if agents.workers:
        for name, worker in agents.workers.items():
            operations = ",".join(worker.operations)
            writable = ",".join(worker.writable_paths) if worker.writable_paths else "none"
            tools = ",".join(worker.allowed_tools) if worker.allowed_tools else "none"
            print(
                f"    - {name}: model={worker.model} provider={worker.provider} "
                f"operations={operations} writablePaths={writable} allowedTools={tools}"
            )
            if worker.description:
                print(f"      description: {worker.description}")
    else:
        print("    none")


def _cmd_spcs_render(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        name = args.profile or manifest.default_profile or next(iter(manifest.profiles))
        bundle = render_spcs_bundle(manifest, name, image_ref=args.image_ref)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.out_dir:
        out_dir = Path(args.out_dir).expanduser()
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            written = []
            for filename, content in bundle.specs.items():
                path = out_dir / filename
                path.write_text(content, encoding="utf-8")
                written.append(path)
            deploy = out_dir / "deploy.sql"
            deploy.write_text(bundle.deploy_sql, encoding="utf-8")
            written.append(deploy)
        except OSError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        for path in written:
            print(path)
        return 0

    for filename, content in bundle.specs.items():
        print(f"--- {filename} ---")
        print(content, end="")
    print("--- deploy.sql ---")
    print(bundle.deploy_sql, end="")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"manifest valid: {args.manifest} ({manifest.name})")
    return 0


def _cmd_info(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"name: {manifest.name}")
    print(f"specVersion: {manifest.spec_version}")
    print(f"defaultProfile: {manifest.default_profile or '(first profile)'}")
    features = manifest.runtime.features if manifest.runtime else []
    print("features: " + (", ".join(features) if features else "none"))
    if manifest.time:
        as_of = manifest.time.as_of or "unset"
        print(f"logicalClock: asOf={as_of} timezone={manifest.time.timezone}")
        print(f"ticks: {len(manifest.time.ticks)}")
    else:
        print("logicalClock: unset")

    print("upstreamSnapshots:")
    if manifest.upstream_snapshots:
        for snapshot in manifest.upstream_snapshots:
            print(
                f"  - {snapshot.id}: source={snapshot.source} "
                f"mountPath={snapshot.mount_path} readOnly={str(snapshot.read_only).lower()}"
            )
    else:
        print("  none")

    policy = manifest.effective_tool_policy
    print("toolPolicy:")
    print(f"  mode: {policy.mode}")
    print(f"  allowRawSql: {str(policy.allow_raw_sql).lower()}")
    print(f"  allowLiveUpstreamApis: {str(policy.allow_live_upstream_apis).lower()}")
    print(f"  untrustedBoundary: {str(policy.untrusted_boundary).lower()}")
    print(f"  failLoopThreshold: {policy.fail_loop_threshold}")
    print(f"  requireReceiptsForCompletion: {str(policy.require_receipts_for_completion).lower()}")
    tools = ", ".join(policy.allowed_agent_tools) if policy.allowed_agent_tools else "none"
    print(f"  allowedAgentTools: {tools}")

    _print_agents(manifest)

    print("profiles:")
    for name, profile in manifest.profiles.items():
        print(
            f"  - {name}: engine={profile.engine} mode={profile.mode} "
            f"network={profile.network} auth={profile.auth}"
        )
    print("verification gates:")
    if manifest.verify:
        for gate in manifest.verify:
            label = gate.name or gate.type
            print(f"  - {label} ({gate.type})")
    else:
        print("  none")
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        name, profile = _select_profile(manifest, args.profile)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    adapter = None
    if profile.engine in PRIMARY_ENGINE_ADAPTERS:
        try:
            adapter = get_engine_adapter(profile, run_id="dry_run")
        except (KeyError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

    policy = manifest.effective_tool_policy
    print(
        f"guardrails: untrustedBoundary={str(policy.untrusted_boundary).lower()} "
        f"failLoopThreshold={policy.fail_loop_threshold} "
        f"requireReceiptsForCompletion={str(policy.require_receipts_for_completion).lower()}"
    )
    harness_steps = []
    if manifest.upstream_snapshots:
        harness_steps.append(
            f"pull {len(manifest.upstream_snapshots)} read-only upstream snapshots"
        )
    else:
        harness_steps.append("pull upstream snapshots (none configured)")
    harness_steps.extend(
        [
            f"provision {profile.engine} carve-out in {profile.mode} mode",
            "apply security, network, credential, and resource guardrails",
            "seed schema and sanitized data",
            "create immutable baseline checkpoint",
        ]
    )
    sweep = profile.orphan_sweep
    if sweep and sweep.enabled:
        prefix = sweep.namespace_prefix or profile.target_namespace or "(profile namespace)"
        harness_steps.append(
            f"schedule orphan sweep prefix={prefix} maxAgeMinutes={sweep.max_age_minutes}"
        )
    else:
        harness_steps.append("schedule orphan sweep (disabled)")
    harness_steps.append("teardown carve-out and reclaim owned state")

    agent_steps = [
        f"invoke only governed tools allowed by policy mode={policy.mode}",
        "read mounted upstream snapshots instead of live upstream APIs",
    ]
    if manifest.time and manifest.time.ticks:
        agent_steps.append(
            f"replay {len(manifest.time.ticks)} logical clock ticks via governed tools"
        )
    if manifest.verify:
        agent_steps.append(f"evaluate {len(manifest.verify)} verification gates")

    print(f"lifecycle plan for profile '{name}':")
    _print_agents(manifest)
    print("harness-owned pre-launch/teardown steps:")
    for index, step in enumerate(harness_steps, start=1):
        print(f"  {index}. {step}")

    if adapter is not None and all(
        callable(getattr(adapter, method, None))
        for method in ("plan_provision", "plan_teardown", "plan_orphan_sweep")
    ):
        sweep_prefix = (
            sweep.namespace_prefix
            if sweep and sweep.namespace_prefix
            else getattr(adapter, "orphan_prefix", None)
            or profile.target_namespace
            or "(profile namespace)"
        )
        sweep_max_age = sweep.max_age_minutes if sweep else 180
        print("engine adapter dry-run plan:")
        print("  provision:")
        for index, step in enumerate(adapter.plan_provision(), start=1):
            print(f"    {index}. {step}")
        print("  teardown:")
        for index, step in enumerate(adapter.plan_teardown(), start=1):
            print(f"    {index}. {step}")
        print("  orphan sweep:")
        for index, step in enumerate(
            adapter.plan_orphan_sweep(sweep_prefix, sweep_max_age), start=1
        ):
            print(f"    {index}. {step}")

    print("agent governed tool boundary:")
    for index, step in enumerate(agent_steps, start=1):
        print(f"  {index}. {step}")
    return 0


def _cmd_prompt(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        manifest_dir = Path(args.manifest).expanduser().resolve().parent
        print(
            resolve_role_prompt(
                manifest,
                args.role,
                manifest_dir=manifest_dir,
                profile_name=args.profile,
            )
        )
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path("cleanroom.yaml")
    if target.exists():
        print("cleanroom.yaml already exists", file=sys.stderr)
        return 1
    template = {
        "specVersion": "v1alpha1",
        "name": args.name,
        "description": "Isolated data engineering sandbox.",
        "runtime": {"features": []},
        "time": {"timezone": "UTC"},
        "data": {"seeding": {"strategy": "empty", "immutableSnapshot": True}},
        "toolPolicy": {
            "mode": "governed-tools-only",
            "allowRawSql": False,
            "allowLiveUpstreamApis": False,
        },
        "profiles": {
            "local": {
                "engine": "duckdb",
                "mode": "hermetic",
                "network": "none",
                "auth": "none",
                "limits": {"memoryMb": 512, "threads": 1, "timeoutSeconds": 30},
            }
        },
        "verify": [],
    }
    target.write_text(yaml.safe_dump(template, sort_keys=False), encoding="utf-8")
    print(f"created {target}")
    return 0


def _cmd_selftest(args: argparse.Namespace) -> int:
    checks: dict[str, bool] = {}
    try:
        import duckdb

        connection = duckdb.connect(
            ":memory:",
            config={
                "enable_external_access": "false",
                "autoload_known_extensions": "false",
                "autoinstall_known_extensions": "false",
                "lock_configuration": "true",
            },
        )
        expected = {
            "enable_external_access": "false",
            "autoload_known_extensions": "false",
            "autoinstall_known_extensions": "false",
            "lock_configuration": "true",
        }
        actual = {
            row[0]: str(row[1]).lower()
            for row in connection.execute(
                "SELECT name, value FROM duckdb_settings() WHERE name IN "
                "('enable_external_access','autoload_known_extensions','autoinstall_known_extensions','lock_configuration')"
            ).fetchall()
        }
        locked = False
        try:
            connection.execute("SET enable_external_access = true")
        except Exception:
            locked = True
        checks["duckdb_lockdown"] = all(actual.get(k) == v for k, v in expected.items()) and locked
    except Exception:
        checks["duckdb_lockdown"] = False
    forbidden = (
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "SNOWFLAKE_PRIVATE_KEY",
        "SNOWFLAKE_PASSWORD",
        "DATABRICKS_TOKEN",
        "AIRFLOW_API_TOKEN",
        "DBT_CLOUD_API_TOKEN",
    )
    checks["credential_environment"] = not any(key in os.environ for key in forbidden)
    if args.require_non_root or os.getenv("CLEANROOM_SELFTEST_NON_ROOT") == "1":
        checks["non_root"] = hasattr(os, "geteuid") and os.geteuid() != 0
    if args.require_ro_fixtures or os.getenv("CLEANROOM_REQUIRE_RO_FIXTURES") == "1":
        fixtures = Path(os.getenv("CLEANROOM_FIXTURES", "/fixtures"))
        ro = fixtures.is_dir()
        if ro:
            try:
                with tempfile.NamedTemporaryFile(dir=fixtures, prefix=".cleanroom-selftest-"):
                    ro = False
            except OSError:
                ro = True
        checks["readonly_fixtures"] = ro
    if args.json:
        print(json.dumps({"passed": all(checks.values()), "checks": checks}, sort_keys=True))
    else:
        for name, passed in checks.items():
            print(f"{'PASS' if passed else 'FAIL'} {name}")
        print("selftest passed" if all(checks.values()) else "selftest failed")
    return 0 if all(checks.values()) else 1


def _adapter_or_message(profile: Profile, state_dir: str) -> EngineAdapter | None:
    try:
        return get_engine_adapter(profile, Path(state_dir))
    except (KeyError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return None


def _lifecycle(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        _name, profile = _select_profile(manifest, args.profile)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    adapter = _adapter_or_message(profile, args.state_dir)
    if adapter is None:
        return 1
    try:
        if args.command == "up":
            state = adapter.provision()
            print(f"provisioned {state.engine} state at {state.location}")
        elif args.command == "reset":
            adapter.reset()
            print(f"reset {profile.engine} state to immutable baseline")
        elif args.command == "down":
            adapter.teardown()
            print(f"tore down {profile.engine} state")
        elif args.command == "seed":
            print("seed execution is not yet implemented")
        elif args.command == "verify":
            print("verification execution is not yet implemented")
    except AdapterNotBoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cleanroom", description="Validate and operate Clean Room manifests."
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    validate = subcommands.add_parser("validate", help="Validate a manifest")
    _manifest_arg(validate)
    validate.set_defaults(handler=_cmd_validate)

    info = subcommands.add_parser("info", help="Print resolved manifest information")
    _manifest_arg(info)
    info.set_defaults(handler=_cmd_info)

    plan = subcommands.add_parser("plan", help="Print a dry-run lifecycle plan")
    _manifest_arg(plan)
    plan.add_argument("--profile", help="Profile to plan")
    plan.set_defaults(handler=_cmd_plan)

    prompt = subcommands.add_parser("prompt", help="Print a resolved agent system prompt")
    _manifest_arg(prompt)
    prompt.add_argument("--role", required=True, help="Role: director or worker:<name>")
    prompt.add_argument("--profile", help="Profile name exposed to prompt variables")
    prompt.set_defaults(handler=_cmd_prompt)

    spcs = subcommands.add_parser("spcs", help="Snowpark Container Services utilities")
    spcs_commands = spcs.add_subparsers(dest="spcs_command", required=True)
    spcs_render = spcs_commands.add_parser("render", help="Render SPCS specs and Snowflake DDL")
    _manifest_arg(spcs_render)
    spcs_render.add_argument("--profile", required=True, help="Snowflake profile to render")
    spcs_render.add_argument("--image-ref", help="Container image reference override")
    spcs_render.add_argument("--out-dir", help="Directory for rendered specs and deploy.sql")
    spcs_render.set_defaults(handler=_cmd_spcs_render)

    init = subcommands.add_parser("init", help="Write a minimal cleanroom.yaml")
    init.add_argument("--name", default="cleanroom-sandbox", help="Sandbox definition name")
    init.set_defaults(handler=_cmd_init)

    selftest = subcommands.add_parser("selftest", help="Run runtime security self-checks")
    selftest.add_argument("--require-non-root", action="store_true")
    selftest.add_argument("--require-ro-fixtures", action="store_true")
    selftest.add_argument("--json", action="store_true")
    selftest.set_defaults(handler=_cmd_selftest)

    for command in ("up", "seed", "reset", "verify", "down"):
        lifecycle = subcommands.add_parser(command, help=f"{command} sandbox lifecycle")
        _manifest_arg(lifecycle)
        lifecycle.add_argument("--profile", help="Profile to use")
        lifecycle.add_argument(
            "--state-dir", default=".cleanroom/state", help="Local state directory"
        )
        lifecycle.set_defaults(handler=_lifecycle)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
