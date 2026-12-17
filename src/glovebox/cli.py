"""Slim command line interface for Glovebox manifests."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shlex
import socket
import sys
import tempfile
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml

from glovebox.adapters import (
    PRIMARY_ENGINE_ADAPTERS,
    AdapterNotBoundError,
    get_engine_adapter,
    is_sandbox_container,
)
from glovebox.bridge import extract_patch_paths
from glovebox.broker import HostBroker
from glovebox.drivers import resolve_agent_driver
from glovebox.inspector import (
    InspectionReport,
    format_inspection_report,
    inspect_audit_log,
    inspect_bundle,
)
from glovebox.launcher import DEFAULT_SANDBOX_IMAGE, LaunchConfig, SandboxLauncher
from glovebox.manifest import GloveboxManifest, Profile, load_manifest
from glovebox.mcp_server import GloveboxMcpServer
from glovebox.prompts import resolve_role_prompt
from glovebox.protocols.engine import EngineAdapter
from glovebox.receipts import ChangeBundle, collect_runtime_attestation, verify_bundle
from glovebox.runtime_loop import AgentLoopRunner, ClaudeAgentSDKDriver, HostSubprocessDriver
from glovebox.seeder import (
    DeterministicSanitizer,
    FixtureSeeder,
    ForeignKeyRelation,
    PiiColumnRule,
)
from glovebox.sessions import SandboxCheckResult, SessionChainManager, SessionHandoff
from glovebox.spcs import render_spcs_bundle
from glovebox.verifiers import format_verify_markdown, run_verification_suite

FORBIDDEN_CREDENTIAL_ENV_VARS = (
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "SNOWFLAKE_PRIVATE_KEY",
    "SNOWFLAKE_PASSWORD",
    "DATABRICKS_TOKEN",
    "AIRFLOW_API_TOKEN",
    "DBT_CLOUD_API_TOKEN",
    "GLOVEBOX_SIGNING_KEY",
)

FORBIDDEN_SANDBOX_ENV_VARS = ("SSH_AUTH_SOCK", "GITHUB_TOKEN", "GH_TOKEN")

FORBIDDEN_CREDENTIAL_FILES = (
    ".aws/credentials",
    ".config/gcloud/application_default_credentials.json",
    ".snowflake/connections.toml",
    ".databrickscfg",
    ".kube/config",
    ".pi/agent/auth.json",
    ".netrc",
    ".ssh/id_rsa",
    ".ssh/id_ed25519",
    ".ssh/id_ecdsa",
    ".ssh/id_dsa",
)


def _check_no_network_egress() -> bool:
    try:
        socket.getaddrinfo("example.com", 443)
    except OSError:
        pass
    else:
        return False

    try:
        connection = socket.create_connection(("1.1.1.1", 443), timeout=0.5)
    except OSError:
        pass
    else:
        connection.close()
        return False

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.settimeout(0.5)
            udp.connect(("1.1.1.1", 53))
            udp.send(b"\x00")
    except OSError:
        return True
    return False


def _check_hardened_proc(status_path: Path = Path("/proc/self/status")) -> bool:
    try:
        lines = status_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    values = {}
    for line in lines:
        if line.startswith(("NoNewPrivs:", "CapEff:")):
            key, value = line.split(":", 1)
            values[key] = value.strip()
    try:
        return values.get("NoNewPrivs") == "1" and int(values.get("CapEff", ""), 16) == 0
    except ValueError:
        return False


def _manifest_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "manifest", nargs="?", default="glovebox.yaml", help="Path to glovebox.yaml"
    )


def _load(path: str) -> GloveboxManifest:
    return load_manifest(Path(path))


def _select_profile(manifest: GloveboxManifest, name: str | None) -> tuple[str, Profile]:
    selected = name or manifest.default_profile or next(iter(manifest.profiles))
    try:
        return selected, manifest.profiles[selected]
    except KeyError as exc:
        raise ValueError(f"Profile not found: {selected}") from exc


def _print_agents(manifest: GloveboxManifest) -> None:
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


def _artifact_dir(args: argparse.Namespace) -> Path:
    return Path(getattr(args, "artifacts", ".glovebox/artifacts")).expanduser().resolve()


def _resolve_host_executor(args: argparse.Namespace) -> bool:
    """Resolve explicit CLI opt-in or its environment equivalent."""
    return bool(getattr(args, "host_executor", False)) or os.environ.get(
        "GLOVEBOX_HOST_EXECUTOR", ""
    ).strip().lower() in {"1", "true", "yes"}


def _session_manager(
    manifest: GloveboxManifest, workspace: Path, artifacts: Path
) -> SessionChainManager:
    from glovebox.manifest import SessionsConfig

    return SessionChainManager(workspace, artifacts, manifest.sessions or SessionsConfig())


def _discover_snapshot_attestations(fixtures_dir: Path | None) -> list[dict[str, object]]:
    if fixtures_dir is None or not fixtures_dir.is_dir():
        return []
    found: list[dict[str, object]] = []
    for path in sorted(fixtures_dir.rglob("snapshot-attestation.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            found.append(payload)
    return found


def _cmd_verify(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        _name, profile = _select_profile(manifest, args.profile)
        workspace = Path(args.workspace or ".").expanduser().resolve()
        artifacts = _artifact_dir(args)
        signing_key = None
        if args.sign_key_env:
            signing_key = os.environ.get(args.sign_key_env)
            if signing_key is None:
                raise ValueError(
                    f"Signing key environment variable is not set: {args.sign_key_env}"
                )

        manager = (
            _session_manager(manifest, workspace, artifacts)
            if (args.emit_patch or args.emit_check)
            else None
        )
        patch_path: Path | None = None
        changed_paths: list[str] | None = None
        if args.emit_patch and manager is not None:
            patch_path = manager.emit_change_patch()
            changed_paths = extract_patch_paths(patch_path.read_text(encoding="utf-8"))
            print(f"change patch: {patch_path}", file=sys.stderr)

        audit_log_path: Path | None = None
        if getattr(args, "audit_log", None):
            audit_log_path = Path(args.audit_log).expanduser().resolve()
        else:
            default_audit = artifacts / "tool-audit.jsonl"
            if default_audit.is_file():
                audit_log_path = default_audit

        fixtures_dir = (
            Path(args.fixtures).expanduser().resolve()
            if getattr(args, "fixtures", None)
            else None
        )
        snapshot_attestations = _discover_snapshot_attestations(fixtures_dir)

        runtime_attestation: dict[str, object] | None = None
        outer_sandbox = getattr(args, "outer_sandbox", None)
        outer_sandbox_version = getattr(args, "outer_sandbox_version", None)
        image_digest = getattr(args, "image_digest", None)
        if (
            getattr(args, "attest_runtime", False)
            or outer_sandbox
            or outer_sandbox_version
            or image_digest
        ):
            runtime_attestation = collect_runtime_attestation(
                outer_sandbox=outer_sandbox,
                outer_sandbox_version=outer_sandbox_version,
                image_digest=image_digest,
            )

        bundle, results = run_verification_suite(
            manifest,
            profile=profile,
            workspace_dir=workspace,
            signing_key=signing_key,
            runtime_attestation=runtime_attestation,
            audit_log_path=audit_log_path,
            snapshot_attestations=snapshot_attestations or None,
            changed_paths=changed_paths,
        )
        receipts_dir = artifacts / "receipts"
        for receipt in bundle.receipts:
            receipt.write(receipts_dir)
        bundle.write(receipts_dir / "bundle.json")
        if args.emit_check and manager is not None:
            check = SandboxCheckResult(
                patch_sha256=manager.patch_sha256 or "",
                verification_gate_results={
                    result.gate: {
                        "status": result.status.value,
                        "message": result.message,
                    }
                    for result in results
                },
                receipt_ids=[receipt.receipt_id for receipt in bundle.receipts],
                passed=all(result.status.value == "passed" for result in results),
                summary="verification passed"
                if all(result.status.value == "passed" for result in results)
                else "verification failed",
            )
            check_path = manager.write_sandbox_check(check)
            print(f"sandbox check: {check_path}", file=sys.stderr)
        if args.format == "markdown":
            print(format_verify_markdown(bundle, results), end="")
        elif args.format == "json":
            print(
                json.dumps(
                    {
                        "bundle": asdict(bundle),
                        "results": [
                            {
                                "gate": result.gate,
                                "status": result.status.value,
                                "message": result.message,
                                "details": result.details,
                            }
                            for result in results
                        ],
                    },
                    sort_keys=True,
                    default=str,
                )
            )
        else:
            for result in results:
                print(
                    f"{'PASS' if result.status.value == 'passed' else 'FAIL'} "
                    f"{result.gate}: {result.message}"
                )
            print(f"receipts: {receipts_dir}")
        return 0 if all(result.status.value == "passed" for result in results) else 1
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_lock_check(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        lock = manifest.lock_check
        repo_dir = Path(args.repo_dir or ".").expanduser().resolve()
        files = lock.files if lock else ["poetry.lock", "uv.lock", "package-lock.yml"]
        base_ref = args.base_ref or (lock.base_ref if lock else "main")
        mode = args.mode or (lock.mode if lock else "strict")
        from glovebox.lockcheck import run_lock_check

        report = run_lock_check(repo_dir, files, base_ref=base_ref, mode=mode)
        print(report.summary)
        if report.mode == "warn" and any(
            item.status != "unchanged" for item in report.checked_files
        ):
            print("warning: lockfile drift is allowed in warn mode")
        return 0 if report.passed else 1
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_sweep(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        _name, profile = _select_profile(manifest, args.profile)
        policy = profile.orphan_sweep
        prefix = args.prefix or (policy.namespace_prefix if policy else None)
        max_age = (
            args.max_age_minutes
            if args.max_age_minutes is not None
            else policy.max_age_minutes
            if policy
            else 180
        )
        if max_age < 1:
            raise ValueError("max-age-minutes must be at least 1")
        adapter = get_engine_adapter(
            profile,
            Path(".glovebox/state"),
            run_id="sweep",
            bind_host_executor=_resolve_host_executor(args),
        )
        if not prefix:
            try:
                prefix = str(adapter.orphan_prefix)
            except AttributeError:
                prefix = "_sandbox_"
        if not args.execute:
            if callable(getattr(adapter, "plan_orphan_sweep", None)):
                for step in adapter.plan_orphan_sweep(prefix, max_age):
                    print(step)
            else:
                print(f"would sweep namespaces with prefix {prefix} older than {max_age} minutes")
            print("dry-run only; pass --execute to delete candidates")
            return 0
        removed = adapter.sweep_orphans(prefix, max_age)
        print(f"deleted {len(removed)} orphan(s): " + (", ".join(removed) if removed else "none"))
        return 0
    except (AdapterNotBoundError, KeyError, OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_hold(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        _name, profile = _select_profile(manifest, args.profile)
        if args.retain_hours < 1:
            raise ValueError("retain-hours must be at least 1")
        adapter = get_engine_adapter(
            profile,
            Path(".glovebox/state"),
            run_id=args.run_id,
            bind_host_executor=_resolve_host_executor(args),
        )
        family = getattr(
            adapter, "namespace_family", [getattr(adapter, "target_namespace", "local")]
        )
        print(
            f"retention hold: run={args.run_id} retainHours={args.retain_hours} "
            f"namespaceFamily={','.join(map(str, family))}"
        )
        hold = getattr(adapter, "hold", None)
        if not callable(hold):
            print("this engine adapter does not support retention holds; plan only")
            return 0
        try:
            records = hold(args.retain_hours)
        except AdapterNotBoundError as exc:
            print(f"dry-run only; no hold applied: {exc}")
            return 0
        print(json.dumps(records, sort_keys=True, default=str))
        return 0
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_session(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        workspace = Path(args.workspace or ".").expanduser().resolve()
        artifacts = Path(args.artifacts or ".glovebox/artifacts").expanduser().resolve()
        manager = _session_manager(manifest, workspace, artifacts)
        if args.session_command == "init":
            parent = args.parent_patch or (
                manifest.sessions.parent_change_patch if manifest.sessions else None
            )
            if parent:
                manager.apply_parent_patch(Path(parent).expanduser())
                print(f"applied parent patch: {parent}")
            handoff = SessionHandoff(
                goal=args.goal or "Continue the current workspace task.",
                parent_patch_ref=str(parent) if parent else None,
                session_id=args.session_id,
            )
            path = manager.write_handoff(handoff)
            print(f"session initialized: {path}")
            return 0
        if args.session_command == "handoff":
            patch = manager.emit_change_patch(args.base_ref)
            manager.write_handoff(
                SessionHandoff(
                    goal=args.goal,
                    progress=args.progress,
                    open_issues=args.open_issue,
                    next_steps=args.next_step,
                    parent_patch_ref=args.parent_patch,
                    receipt_ids=args.receipt_id,
                    session_id=args.session_id,
                )
            )
            handoff_path = manager._configured_path(
                manifest.sessions.handoff_path if manifest.sessions else "/artifacts/handoff.md",
                "handoff.md",
            )
            print(f"change patch: {patch}")
            print(f"handoff: {handoff_path}")
            return 0
        if args.session_command == "check":
            configured = (
                manifest.sessions.sandbox_check_path
                if manifest.sessions
                else "/artifacts/sandbox-check.json"
            )
            path = (
                Path(args.check_file).expanduser()
                if args.check_file
                else manager._configured_path(configured, "sandbox-check.json")
            )
            payload = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(payload, dict)
                or "passed" not in payload
                or not isinstance(payload["passed"], bool)
            ):
                raise ValueError(
                    "sandbox-check.json must be an object with a boolean 'passed' field"
                )
            print(
                f"{'PASS' if payload['passed'] else 'FAIL'} sandbox check: "
                f"{payload.get('summary', path)}"
            )
            return 0 if payload["passed"] else 1
        raise ValueError(f"unknown session command: {args.session_command}")
    except (OSError, json.JSONDecodeError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_snapshot_pull(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        module = importlib.import_module("glovebox.collectors")
        output = Path(args.out_dir or ".glovebox/snapshots").expanduser().resolve()
        pull = next(
            (
                getattr(module, name, None)
                for name in ("pull_snapshots", "collect_snapshots", "pull")
                if callable(getattr(module, name, None))
            ),
            None,
        )
        if pull is not None:
            result = pull(manifest, snapshot_id=args.id, out_dir=output)
            print(json.dumps(result, sort_keys=True, default=str))
            return 0

        factory = getattr(module, "get_snapshot_collector", None)
        if not callable(factory):
            print(
                "No snapshot pull runner is available; configure a collector endpoint "
                "and credentials.",
                file=sys.stderr,
            )
            return 1
        snapshots = [
            snapshot
            for snapshot in manifest.upstream_snapshots
            if args.id is None or snapshot.id == args.id
        ]
        if not snapshots:
            raise ValueError("No configured upstream snapshot matches the requested id")
        collected = []
        for snapshot in snapshots:
            configured = snapshot.model_copy(update={"mount_path": str(output / snapshot.id)})
            collector = factory(configured)
            artifacts = collector.collect(configured)
            collected.extend(str(artifact.path) for artifact in artifacts)
        print(json.dumps({"collected": collected}, sort_keys=True))
        return 0
    except ModuleNotFoundError:
        print(
            "No live snapshot collector is configured. Add a collector endpoint and "
            "credentials, then retry.",
            file=sys.stderr,
        )
        return 1
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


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


def _host_broker(
    manifest: GloveboxManifest,
    profile_name: str | None,
    workspace: Path,
    fixtures: Path,
    artifacts: Path,
    run_id: str,
    *,
    bind_host_executor: bool = False,
) -> HostBroker:
    selected_name, profile = _select_profile(manifest, profile_name)
    adapter = get_engine_adapter(
        profile,
        workspace / ".glovebox" / "state",
        run_id=run_id,
        bind_host_executor=bind_host_executor,
    )
    return HostBroker(
        manifest,
        profile_name=selected_name,
        workspace_dir=workspace,
        fixtures_dir=fixtures,
        artifacts_dir=artifacts,
        run_id=run_id,
        signing_key=os.environ.get("GLOVEBOX_SIGNING_KEY"),
        engine_adapter=adapter,
    )


def _cmd_mcp(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        selected_name, _profile = _select_profile(manifest, args.profile)
        workspace = Path(args.workspace or ".").expanduser().resolve()
        fixtures = Path(args.fixtures or ".glovebox/fixtures").expanduser().resolve()
        artifacts = Path(args.artifacts or ".glovebox/artifacts").expanduser().resolve()
        broker = _host_broker(
            manifest,
            selected_name,
            workspace,
            fixtures,
            artifacts,
            run_id="mcp-" + uuid.uuid4().hex[:12],
            bind_host_executor=_resolve_host_executor(args),
        )
        server = GloveboxMcpServer(broker, role=args.role)
        if args.transport == "stdio":
            server.serve_stdio()
        else:
            socket_path = Path(args.socket or artifacts / "glovebox-mcp.sock")
            server.serve_uds(socket_path)
        return 0
    except (AdapterNotBoundError, KeyError, OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        profile_name, _profile = _select_profile(manifest, args.profile)
        workspace = Path(args.workspace or ".").expanduser().resolve()
        fixtures = Path(args.fixtures or ".glovebox/fixtures").expanduser().resolve()
        artifacts = Path(args.artifacts or ".glovebox/artifacts").expanduser().resolve()
        run_id = "run-" + uuid.uuid4().hex[:12]
        host_executor = _resolve_host_executor(args)
        broker = _host_broker(
            manifest,
            profile_name,
            workspace,
            fixtures,
            artifacts,
            run_id,
            bind_host_executor=host_executor,
        )
        runtime = manifest.agents.runtime if manifest.agents else None
        adapter_name = runtime.adapter if runtime else "generic-mcp"
        host_name = runtime.host if runtime else "local"
        if args.dry_run:
            prompt = resolve_role_prompt(
                manifest,
                "director",
                manifest_dir=Path(args.manifest).expanduser().resolve().parent,
                profile_name=profile_name,
                extra_vars={"goal": args.goal},
            )
            workers = manifest.agents.workers if manifest.agents else {}
            limits = broker.profile.limits
            budgets = manifest.agents.budgets if manifest.agents else None
            sessions = manifest.sessions
            print("Director prompt:")
            print(prompt)
            print("\nWorker roster:")
            if workers:
                for name, worker in workers.items():
                    operation_text = ",".join(worker.operations)
                    tool_text = ",".join(worker.allowed_tools)
                    print(f"  - {name}: operations={operation_text} tools={tool_text}")
            else:
                print("  none")
            print("\nRuntime binding:")
            print(f"  adapter: {adapter_name}")
            if getattr(args, "driver", None):
                print(f"  driver: {args.driver}")
            if getattr(args, "driver_model", None):
                print(f"  driverModel: {args.driver_model}")
            if getattr(args, "driver_base_url", None):
                print(f"  driverBaseUrl: {args.driver_base_url}")
            print(f"  host: {host_name}")
            print(f"  workspace: {workspace}")
            print("\nMCP tool surface (director):")
            print(json.dumps(broker.list_tools(role="director"), indent=2, sort_keys=True))
            print("\nBudget limits:")
            print(
                json.dumps(
                    {
                        "profile": limits.model_dump(by_alias=True) if limits else {},
                        "agent": budgets.model_dump(by_alias=True) if budgets else {},
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            print("\nSession chain:")
            print(
                json.dumps(
                    sessions.model_dump(by_alias=True) if sessions else {"mode": "single"},
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0

        runtime_config = runtime.config if runtime else {}
        manifest_dir = Path(args.manifest).expanduser().resolve().parent
        mcp_command = [
            "glovebox",
            "mcp",
            str(Path(args.manifest).expanduser().resolve()),
            "--profile",
            profile_name,
            "--workspace",
            str(workspace),
            "--fixtures",
            str(fixtures),
            "--artifacts",
            str(artifacts),
        ]
        if host_executor:
            mcp_command.append("--host-executor")

        driver_choice = getattr(args, "driver", None)
        if driver_choice is not None:
            director = manifest.agents.director if manifest.agents else None
            driver_model = args.driver_model or (director.model if director else None)
            if driver_choice == "claude":
                driver = resolve_agent_driver(
                    "claude",
                    manifest=manifest,
                    command=mcp_command,
                    profile_name=profile_name,
                    manifest_dir=manifest_dir,
                )
            elif driver_choice == "subprocess":
                command = runtime_config.get("command")
                if not command:
                    raise ValueError(
                        "agents.runtime.config.command is required for subprocess adapter"
                    )
                driver = resolve_agent_driver("subprocess", command=command)
            else:
                driver_kwargs: dict[str, Any] = {}
                if driver_model:
                    driver_kwargs["model"] = driver_model
                if args.driver_base_url:
                    driver_kwargs["base_url"] = args.driver_base_url
                if args.driver_api_key_env:
                    driver_kwargs["api_key_env"] = args.driver_api_key_env
                driver = resolve_agent_driver(driver_choice, **driver_kwargs)
        elif adapter_name == "claude-agent-sdk":
            driver = ClaudeAgentSDKDriver(
                manifest,
                mcp_command=mcp_command,
                profile_name=profile_name,
                manifest_dir=manifest_dir,
            )
        elif adapter_name == "subprocess":
            command = runtime_config.get("command")
            if not command:
                raise ValueError("agents.runtime.config.command is required for subprocess adapter")
            driver = HostSubprocessDriver(command)
        else:
            raise ValueError(
                f"Runtime adapter {adapter_name!r} needs a host integration; "
                "use --dry-run to inspect its binding"
            )
        runner = AgentLoopRunner(
            manifest,
            broker,
            driver,
            profile_name=profile_name,
            workspace_dir=workspace,
            fixtures_dir=fixtures,
            artifacts_dir=artifacts,
            run_id=run_id,
            manifest_dir=manifest_dir,
        )
        result = runner.run(args.goal)
        print(json.dumps(result, sort_keys=True, indent=2, default=str))
        return 0 if result.get("status") == "completed" else 1
    except (AdapterNotBoundError, KeyError, OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path("glovebox.yaml")
    if target.exists():
        print("glovebox.yaml already exists", file=sys.stderr)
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
    checks["credential_environment"] = not any(
        key in os.environ for key in FORBIDDEN_CREDENTIAL_ENV_VARS
    )
    clean_home_required = (
        args.require_clean_home
        or os.environ.get("GLOVEBOX_SELFTEST_CLEAN_HOME") == "1"
        or is_sandbox_container()
    )
    if clean_home_required:
        checks["credential_environment"] = checks["credential_environment"] and not any(
            key in os.environ for key in FORBIDDEN_SANDBOX_ENV_VARS
        )
        home = Path(os.environ["HOME"]) if "HOME" in os.environ else Path.home()
        checks["credential_files"] = not any(
            (home / relative_path).exists() for relative_path in FORBIDDEN_CREDENTIAL_FILES
        )
    if args.require_non_root or os.getenv("GLOVEBOX_SELFTEST_NON_ROOT") == "1":
        checks["non_root"] = hasattr(os, "geteuid") and os.geteuid() != 0
    if args.require_ro_fixtures or os.getenv("GLOVEBOX_REQUIRE_RO_FIXTURES") == "1":
        fixtures = Path(os.getenv("GLOVEBOX_FIXTURES", "/fixtures"))
        ro = fixtures.is_dir()
        if ro:
            try:
                with tempfile.NamedTemporaryFile(dir=fixtures, prefix=".glovebox-selftest-"):
                    ro = False
            except OSError:
                ro = True
        checks["readonly_fixtures"] = ro
    if args.require_no_network or os.getenv("GLOVEBOX_REQUIRE_NO_NETWORK") == "1":
        checks["no_network_egress"] = _check_no_network_egress()
    if args.require_hardened_proc or os.getenv("GLOVEBOX_REQUIRE_HARDENED_PROC") == "1":
        checks["hardened_proc"] = _check_hardened_proc()
    if args.json:
        print(json.dumps({"passed": all(checks.values()), "checks": checks}, sort_keys=True))
    else:
        for name, passed in checks.items():
            print(f"{'PASS' if passed else 'FAIL'} {name}")
        print("selftest passed" if all(checks.values()) else "selftest failed")
    return 0 if all(checks.values()) else 1


def _adapter_or_message(
    profile: Profile, state_dir: str, *, bind_host_executor: bool = False
) -> EngineAdapter | None:
    try:
        return get_engine_adapter(profile, Path(state_dir), bind_host_executor=bind_host_executor)
    except (KeyError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return None


def _lifecycle(args: argparse.Namespace) -> int:
    try:
        manifest = _load(args.manifest)
        _name, profile = _select_profile(manifest, args.profile)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    adapter = _adapter_or_message(
        profile, args.state_dir, bind_host_executor=_resolve_host_executor(args)
    )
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
        elif args.command == "verify":
            print("verification execution is not yet implemented")
    except AdapterNotBoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _manifest_airlock_options(
    manifest: GloveboxManifest,
) -> tuple[list[str] | None, list[str] | None, list[str] | None]:
    protected_paths = (
        list(manifest.sessions.protected_paths)
        if manifest.sessions and manifest.sessions.protected_paths
        else None
    )
    allow_protected_paths = (
        list(manifest.sessions.allow_protected_paths)
        if manifest.sessions and manifest.sessions.allow_protected_paths
        else None
    )
    collected_writable: list[str] = []
    if manifest.runtime and manifest.runtime.agent_slot:
        collected_writable.extend(manifest.runtime.agent_slot.writable_paths)
    if manifest.agents:
        if manifest.agents.director:
            collected_writable.extend(manifest.agents.director.writable_paths)
        for worker in manifest.agents.workers.values():
            collected_writable.extend(worker.writable_paths)
    writable_paths = list(dict.fromkeys(collected_writable)) if collected_writable else None
    return writable_paths, protected_paths, allow_protected_paths


def _load_json_list_arg(raw: str | None, label: str) -> list[dict[str, Any]]:
    if raw is None or not str(raw).strip():
        return []
    text = str(raw).strip()
    if text.startswith("["):
        parsed = json.loads(text)
    else:
        path = Path(text).expanduser()
        if path.is_file():
            parsed = json.loads(path.read_text(encoding="utf-8"))
        elif path.exists():
            raise ValueError(f"{label} path is not a file: {path}")
        else:
            raise FileNotFoundError(f"{label} file not found: {path}")
    if not isinstance(parsed, list) or not all(isinstance(item, dict) for item in parsed):
        raise ValueError(f"{label} must be a JSON list of objects")
    return parsed


def _write_markdown_report(path_str: str, report: InspectionReport) -> None:
    md_path = Path(path_str).expanduser()
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(format_inspection_report(report, fmt="markdown"), encoding="utf-8")


def _cmd_launch(args: argparse.Namespace) -> int:
    try:
        pos_manifest = getattr(args, "manifest", None)
        opt_manifest = getattr(args, "manifest_file", None)
        if pos_manifest and opt_manifest and pos_manifest != opt_manifest:
            raise ValueError(
                "Specify manifest either positionally or via -f/--manifest, not both"
            )
        explicit_manifest = opt_manifest or pos_manifest
        workspace = Path(args.workspace or ".").expanduser().resolve()

        manifest: GloveboxManifest | None = None
        if explicit_manifest is not None:
            manifest = _load(explicit_manifest)
        else:
            for candidate in (Path("glovebox.yaml"), workspace / "glovebox.yaml"):
                if candidate.is_file():
                    manifest = load_manifest(candidate)
                    break

        host_executor = _resolve_host_executor(args)
        selected_profile_name: str | None = args.profile
        selected_profile: Profile | None = None
        if manifest is not None:
            selected_profile_name, selected_profile = _select_profile(manifest, args.profile)
        elif args.provision or host_executor:
            raise ValueError(
                "glovebox launch requires a manifest when --provision or --host-executor is set"
            )

        run_id = f"run-{uuid.uuid4().hex[:12]}"
        fixtures_dir = Path(args.fixtures).expanduser().resolve() if args.fixtures else None
        state_dir = Path(args.state_dir).expanduser().resolve() if args.state_dir else None
        broker_socket = (
            Path(args.broker_socket).expanduser().resolve() if args.broker_socket else None
        )

        extra_env: dict[str, str] = {}
        for entry in getattr(args, "env", None) or []:
            if "=" not in entry:
                raise ValueError(f"Invalid --env entry (expected KEY=VALUE): {entry!r}")
            key, val = entry.split("=", 1)
            extra_env[key] = val

        dash_cmd = list(getattr(args, "launch_command", None) or [])
        cmd_str = getattr(args, "command_str", None)
        if dash_cmd and cmd_str:
            raise ValueError(
                "Specify container command either with --command or after '--', not both"
            )
        command: tuple[str, ...] = (
            tuple(dash_cmd)
            if dash_cmd
            else tuple(shlex.split(cmd_str))
            if cmd_str
            else ()
        )

        image = args.image
        if not image:
            if manifest is not None and manifest.runtime and manifest.runtime.base:
                image = manifest.runtime.base
            else:
                image = DEFAULT_SANDBOX_IMAGE

        adapter = None
        if selected_profile is not None and (args.provision or host_executor):
            adapter = get_engine_adapter(
                selected_profile,
                state_dir or (workspace / ".glovebox" / "state"),
                run_id=run_id,
                bind_host_executor=host_executor,
            )

        broker = None
        if manifest is not None and not args.dry_run:
            broker = _host_broker(
                manifest,
                selected_profile_name,
                workspace,
                fixtures_dir or (workspace / ".glovebox" / "fixtures"),
                workspace / ".glovebox" / "artifacts",
                run_id,
                bind_host_executor=host_executor,
            )

        config = LaunchConfig(
            image=image,
            workspace_dir=workspace,
            fixtures_dir=fixtures_dir,
            state_dir=state_dir,
            broker_socket_path=broker_socket,
            command=command,
            runtime=args.runtime,
            readonly_workspace=bool(args.readonly_workspace),
            allow_network=bool(args.allow_network),
            extra_env=extra_env,
            run_selftest=not bool(args.no_selftest),
            profile_name=selected_profile_name,
            run_id=run_id,
        )
        launcher = SandboxLauncher(manifest, broker=broker, adapter=adapter)
        result = launcher.launch(
            config,
            dry_run=bool(args.dry_run),
            provision_adapter=bool(args.provision),
            teardown_adapter=not bool(args.no_teardown),
        )
        if args.json:
            print(json.dumps(asdict(result), sort_keys=True, default=str))
        else:
            print(f"run_id: {result.run_id}")
            print(f"runtime: {result.runtime}")
            print(f"dry_run: {str(result.dry_run).lower()}")
            print(f"exit_code: {result.exit_code}")
            print("command: " + " ".join(shlex.quote(part) for part in result.command))
            if result.stdout:
                print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
            if result.stderr:
                print(
                    result.stderr,
                    file=sys.stderr,
                    end="" if result.stderr.endswith("\n") else "\n",
                )
        return int(result.exit_code)
    except (
        AdapterNotBoundError,
        FileExistsError,
        KeyError,
        OSError,
        PermissionError,
        RuntimeError,
        ValueError,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_verify_bundle(args: argparse.Namespace) -> int:
    bundle_path = Path(args.bundle).expanduser().resolve()
    audit_log_path = Path(args.audit_log).expanduser().resolve() if args.audit_log else None
    secret_key = os.environ.get(args.signing_key_env) or None
    try:
        writable_paths: list[str] | None = None
        protected_paths: list[str] | None = None
        allow_protected_paths: list[str] | None = None
        if args.manifest:
            manifest = _load(args.manifest)
            writable_paths, protected_paths, allow_protected_paths = _manifest_airlock_options(
                manifest
            )

        bundle = ChangeBundle.load(bundle_path)
        verdict = verify_bundle(
            bundle,
            secret_key=secret_key,
            expected_commit_sha=args.expected_git_sha,
            required_image_digest=args.required_image_digest,
            allow_unsigned=False,
            writable_paths=writable_paths,
            protected_paths=protected_paths,
            allow_protected_paths=allow_protected_paths,
            enforce_patch_airlock=bool(args.manifest),
            audit_log_path=audit_log_path,
            require_audit_chain=bool(args.require_audit_chain),
            max_snapshot_age_seconds=args.max_snapshot_age,
        )
        errors = list(verdict.errors)
        passed = verdict.passed
        if args.require_runtime_attestation and (
            not isinstance(bundle.runtime_attestation, dict) or not bundle.runtime_attestation
        ):
            errors.append("Change bundle is missing required runtime_attestation")
            passed = False

        if args.markdown_out:
            report = inspect_bundle(
                bundle_path,
                audit_log_path=audit_log_path,
                signing_key=secret_key,
            )
            report.verdict_ok = passed
            for err in errors:
                if err not in report.warnings:
                    report.warnings.append(err)
            _write_markdown_report(args.markdown_out, report)

        if args.json:
            print(
                json.dumps(
                    {
                        "passed": passed,
                        "bundle_path": str(bundle_path),
                        "audit_log_path": str(audit_log_path) if audit_log_path else None,
                        "missing_gates": verdict.missing_gates,
                        "failed_gates": verdict.failed_gates,
                        "tampered_receipts": verdict.tampered_receipts,
                        "errors": errors,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            status_label = "PASS" if passed else "FAIL"
            print(f"Bundle verification: {status_label} ({bundle_path})")
            for err in errors:
                print(f"  - {err}")
        return 0 if passed else 1
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        if args.markdown_out:
            fallback_report = InspectionReport(
                bundle_path=str(bundle_path),
                audit_log_path=str(audit_log_path) if audit_log_path else None,
                verdict_ok=False,
                signature_verified=False,
                warnings=[str(exc)],
            )
            _write_markdown_report(args.markdown_out, fallback_report)
        if args.json:
            print(
                json.dumps(
                    {
                        "passed": False,
                        "bundle_path": str(bundle_path),
                        "audit_log_path": str(audit_log_path) if audit_log_path else None,
                        "missing_gates": [],
                        "failed_gates": [],
                        "tampered_receipts": [],
                        "errors": [str(exc)],
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(str(exc), file=sys.stderr)
        return 1


def _cmd_seed(args: argparse.Namespace) -> int:
    try:
        tables: list[str] = []
        for raw in args.tables or []:
            for part in str(raw).split(","):
                cleaned = part.strip()
                if cleaned:
                    tables.append(cleaned)
        if not tables and args.source_dir:
            src_dir = Path(args.source_dir).expanduser()
            if src_dir.is_dir():
                tables = sorted(
                    {
                        entry.stem
                        for entry in src_dir.iterdir()
                        if entry.is_file() and entry.suffix.lower() in {".parquet", ".csv"}
                    }
                )

        pii_rules = [
            PiiColumnRule(
                table=str(item["table"]),
                column=str(item["column"]),
                transform=item["transform"],
                params=dict(item.get("params") or {}),
            )
            for item in _load_json_list_arg(args.pii_rules, "pii-rules")
        ]
        foreign_keys = [
            ForeignKeyRelation(
                child_table=str(item["child_table"]),
                child_column=str(item["child_column"]),
                parent_table=str(item["parent_table"]),
                parent_column=str(item["parent_column"]),
            )
            for item in _load_json_list_arg(args.foreign_keys, "foreign-keys")
        ]

        sanitizer = DeterministicSanitizer(salt_env=args.salt_env)
        seeder = FixtureSeeder(
            output_dir=Path(args.out_dir).expanduser().resolve(),
            tables=tables,
            source_duckdb=Path(args.source_duckdb).expanduser().resolve()
            if args.source_duckdb
            else None,
            source_dir=Path(args.source_dir).expanduser().resolve()
            if args.source_dir
            else None,
            pii_rules=pii_rules,
            foreign_keys=foreign_keys,
            sample_rows=args.sample_rows,
            sanitizer=sanitizer,
            emit_attestation=not bool(args.no_attestation),
            max_staleness_seconds=args.max_staleness_seconds,
        )
        report = seeder.seed_to_directory()
        if args.json:
            print(json.dumps(asdict(report), indent=2, sort_keys=True, default=str))
        else:
            print(
                f"seeded {len(report.tables)} table(s), {report.rows_loaded} total row(s) "
                f"-> {report.details.get('output_dir', args.out_dir)}"
            )
            counts = report.details.get("table_row_counts", {})
            files = report.details.get("files", {})
            for table in report.tables:
                print(f"  - {table}: {counts.get(table, 0)} row(s) ({files.get(table, '')})")
            if report.sanitized_fields:
                print("sanitized fields: " + ", ".join(report.sanitized_fields))
            if report.details.get("attestation_path"):
                print(f"attestation: {report.details['attestation_path']}")
        return 0
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_inspect(args: argparse.Namespace) -> int:
    try:
        if not args.bundle and not args.audit_log:
            raise ValueError("glovebox inspect requires at least one of --bundle or --audit-log")
        signing_key = os.environ.get(args.signing_key_env) or None
        if args.bundle:
            report = inspect_bundle(
                Path(args.bundle).expanduser().resolve(),
                audit_log_path=Path(args.audit_log).expanduser().resolve()
                if args.audit_log
                else None,
                signing_key=signing_key,
            )
        else:
            report = inspect_audit_log(Path(args.audit_log).expanduser().resolve())
        rendered = format_inspection_report(report, fmt=args.format)
        print(rendered, end="" if rendered.endswith("\n") else "\n")
        return 0
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="glovebox", description="Validate and operate Glovebox manifests."
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    def add_host_executor_option(command_parser: argparse.ArgumentParser) -> None:
        command_parser.add_argument(
            "--host-executor",
            action="store_true",
            help=(
                "Opt in to binding host-side cloud credentials/executors (also via "
                "GLOVEBOX_HOST_EXECUTOR=1); refused inside sandbox containers"
            ),
        )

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

    mcp = subcommands.add_parser("mcp", help="Serve governed host tools over MCP")
    _manifest_arg(mcp)
    mcp.add_argument("--profile", help="Profile to use")
    mcp.add_argument("--role", help="Restrict tools to director or worker:<name>")
    mcp.add_argument("--transport", choices=("stdio", "uds"), default="stdio")
    mcp.add_argument("--socket", help="Unix domain socket path when --transport=uds")
    mcp.add_argument("--workspace", help="Workspace directory")
    mcp.add_argument("--fixtures", help="Read-only fixture directory")
    mcp.add_argument("--artifacts", help="Artifact output directory")
    add_host_executor_option(mcp)
    mcp.set_defaults(handler=_cmd_mcp)

    run = subcommands.add_parser("run", help="Run the configured Director and Worker loop")
    _manifest_arg(run)
    run.add_argument("--goal", required=True, help="Task goal for the Director")
    run.add_argument("--profile", help="Profile to use")
    run.add_argument("--dry-run", action="store_true", help="Print resolved runtime wiring")
    run.add_argument("--workspace", help="Workspace directory")
    run.add_argument("--fixtures", help="Read-only fixture directory")
    run.add_argument("--artifacts", help="Artifact output directory")
    run.add_argument(
        "--driver",
        choices=("subprocess", "claude", "openai", "gemini", "litellm", "openai-compatible"),
        help="Agent turn driver provider",
    )
    run.add_argument("--driver-model", help="Model name override for the selected agent driver")
    run.add_argument("--driver-base-url", help="Base URL override for HTTP-based agent drivers")
    run.add_argument(
        "--driver-api-key-env",
        help="Environment variable name holding the API key for the agent driver",
    )
    add_host_executor_option(run)
    run.set_defaults(handler=_cmd_run)

    launch = subcommands.add_parser("launch", help="Launch an isolated Glovebox sandbox container")
    launch.add_argument(
        "manifest", nargs="?", default=None, help="Path to glovebox.yaml (optional)"
    )
    launch.add_argument(
        "-f", "--manifest", dest="manifest_file", default=None, help="Path to glovebox.yaml"
    )
    launch.add_argument("--profile", help="Profile to use")
    launch.add_argument("--image", help="Container image override")
    launch.add_argument(
        "--runtime",
        choices=("docker", "podman", "apple-container"),
        help="Container runtime CLI",
    )
    launch.add_argument("--workspace", default=".", help="Workspace directory to mount")
    launch.add_argument("--fixtures", help="Read-only fixture directory to mount")
    launch.add_argument("--state-dir", help="Writable state directory to mount")
    launch.add_argument("--broker-socket", help="Host broker Unix domain socket path")
    launch.add_argument(
        "--readonly-workspace", action="store_true", help="Mount workspace read-only"
    )
    launch.add_argument(
        "--allow-network", action="store_true", help="Allow container network egress"
    )
    launch.add_argument(
        "--no-selftest", action="store_true", help="Disable container startup selftest"
    )
    launch.add_argument("--dry-run", action="store_true", help="Plan container launch only")
    launch.add_argument(
        "--provision", action="store_true", help="Provision engine adapter before container launch"
    )
    launch.add_argument(
        "--no-teardown", action="store_true", help="Skip engine adapter teardown after container"
    )
    launch.add_argument(
        "-e",
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Extra environment variable for the container (credential keys are rejected)",
    )
    launch.add_argument("--command", dest="command_str", help="Command string to run in container")
    add_host_executor_option(launch)
    launch.add_argument("--json", action="store_true", help="Output launch result as JSON")
    launch.set_defaults(handler=_cmd_launch)

    spcs = subcommands.add_parser("spcs", help="Snowpark Container Services utilities")
    spcs_commands = spcs.add_subparsers(dest="spcs_command", required=True)
    spcs_render = spcs_commands.add_parser("render", help="Render SPCS specs and Snowflake DDL")
    _manifest_arg(spcs_render)
    spcs_render.add_argument("--profile", required=True, help="Snowflake profile to render")
    spcs_render.add_argument("--image-ref", help="Container image reference override")
    spcs_render.add_argument("--out-dir", help="Directory for rendered specs and deploy.sql")
    spcs_render.set_defaults(handler=_cmd_spcs_render)

    init = subcommands.add_parser("init", help="Write a minimal glovebox.yaml")
    init.add_argument("--name", default="glovebox-sandbox", help="Sandbox definition name")
    init.set_defaults(handler=_cmd_init)

    selftest = subcommands.add_parser("selftest", help="Run runtime security self-checks")
    selftest.add_argument("--require-non-root", action="store_true")
    selftest.add_argument("--require-ro-fixtures", action="store_true")
    selftest.add_argument("--require-clean-home", action="store_true")
    selftest.add_argument("--require-no-network", action="store_true")
    selftest.add_argument("--require-hardened-proc", action="store_true")
    selftest.add_argument("--json", action="store_true")
    selftest.set_defaults(handler=_cmd_selftest)

    verify = subcommands.add_parser("verify", help="Run manifest verification gates")
    _manifest_arg(verify)
    verify.add_argument("--profile", help="Profile to use")
    verify.add_argument("--format", choices=("text", "json", "markdown"), default="text")
    verify.add_argument("--workspace", help="Workspace directory for commands and source files")
    verify.add_argument("--fixtures", help="Read-only fixture directory for snapshot attestations")
    verify.add_argument("--artifacts", help="Artifact output directory")
    verify.add_argument(
        "--audit-log", help="Hash-chained tool-audit.jsonl path to commit into bundle"
    )
    verify.add_argument("--sign-key-env", help="Environment variable containing an HMAC key")
    verify.add_argument("--attest-runtime", action="store_true", help="Attach runtime attestation")
    verify.add_argument("--outer-sandbox", help="Outer sandbox runtime name for attestation")
    verify.add_argument("--outer-sandbox-version", help="Outer sandbox version for attestation")
    verify.add_argument("--image-digest", help="Pinned container image digest for attestation")
    verify.add_argument("--emit-check", action="store_true", help="Write sandbox-check.json")
    verify.add_argument("--emit-patch", action="store_true", help="Write change.patch")
    verify.set_defaults(handler=_cmd_verify)

    sweep = subcommands.add_parser("sweep", help="Plan or execute orphan cleanup")
    _manifest_arg(sweep)
    sweep.add_argument("--profile", required=True, help="Profile to use")
    sweep.add_argument("--prefix", help="Namespace or filesystem prefix")
    sweep.add_argument("--max-age-minutes", type=int, help="Minimum orphan age")
    sweep.add_argument("--execute", action="store_true", help="Delete the planned candidates")
    add_host_executor_option(sweep)
    sweep.set_defaults(handler=_cmd_sweep)

    hold = subcommands.add_parser("hold", help="Apply or display a review retention hold")
    _manifest_arg(hold)
    hold.add_argument("--profile", required=True, help="Profile to use")
    hold.add_argument("--run-id", required=True, help="Run identifier whose namespace to hold")
    hold.add_argument("--retain-hours", required=True, type=int, help="Retention period")
    add_host_executor_option(hold)
    hold.set_defaults(handler=_cmd_hold)

    lock_check = subcommands.add_parser("lock-check", help="Check dependency lockfile drift")
    _manifest_arg(lock_check)
    lock_check.add_argument("--repo-dir", help="Repository root (defaults to current directory)")
    lock_check.add_argument("--base-ref", help="Git base reference")
    lock_check.add_argument("--mode", choices=("strict", "warn"), help="Drift policy")
    lock_check.set_defaults(handler=_cmd_lock_check)

    session = subcommands.add_parser("session", help="Manage sequential workspace sessions")
    session_commands = session.add_subparsers(dest="session_command", required=True)
    session_init = session_commands.add_parser(
        "init", help="Initialize a session and apply a parent patch"
    )
    _manifest_arg(session_init)
    session_init.add_argument("--workspace", help="Repository or workspace directory")
    session_init.add_argument("--artifacts", help="Artifact directory")
    session_init.add_argument("--parent-patch", help="Patch from a preceding session")
    session_init.add_argument("--goal", help="Session goal")
    session_init.add_argument("--session-id", help="Session identifier")
    session_init.set_defaults(handler=_cmd_session)
    session_handoff = session_commands.add_parser(
        "handoff", help="Emit patch and handoff artifacts"
    )
    _manifest_arg(session_handoff)
    session_handoff.add_argument("--workspace", help="Repository or workspace directory")
    session_handoff.add_argument("--artifacts", help="Artifact directory")
    session_handoff.add_argument("--base-ref", default="HEAD", help="Git reference for patch")
    session_handoff.add_argument("--goal", default="Continue the current workspace task.")
    session_handoff.add_argument("--progress", action="append", default=[])
    session_handoff.add_argument("--open-issue", action="append", default=[])
    session_handoff.add_argument("--next-step", action="append", default=[])
    session_handoff.add_argument("--receipt-id", action="append", default=[])
    session_handoff.add_argument("--parent-patch")
    session_handoff.add_argument("--session-id")
    session_handoff.set_defaults(handler=_cmd_session)
    session_check = session_commands.add_parser("check", help="Validate sandbox-check.json")
    _manifest_arg(session_check)
    session_check.add_argument("--workspace", help="Repository or workspace directory")
    session_check.add_argument("--artifacts", help="Artifact directory")
    session_check.add_argument("--check-file", help="Explicit sandbox-check.json path")
    session_check.set_defaults(handler=_cmd_session)

    snapshot = subcommands.add_parser("snapshot", help="Manage upstream snapshots")
    snapshot_commands = snapshot.add_subparsers(dest="snapshot_command", required=True)
    snapshot_pull = snapshot_commands.add_parser("pull", help="Pull configured read-only snapshots")
    _manifest_arg(snapshot_pull)
    snapshot_pull.add_argument("--id", help="Pull one configured snapshot")
    snapshot_pull.add_argument("--out-dir", help="Snapshot output directory")
    snapshot_pull.set_defaults(handler=_cmd_snapshot_pull)

    verify_bundle_cmd = subcommands.add_parser(
        "verify-bundle", help="Verify a signed ChangeBundle fail-closed"
    )
    verify_bundle_cmd.add_argument("--bundle", required=True, help="Path to change-bundle.json")
    verify_bundle_cmd.add_argument("--audit-log", help="Optional path to tool-audit.jsonl")
    verify_bundle_cmd.add_argument(
        "--signing-key-env",
        default="GLOVEBOX_SIGNING_KEY",
        help="Environment variable containing the HMAC signing key",
    )
    verify_bundle_cmd.add_argument(
        "--require-audit-chain",
        action="store_true",
        help="Require a valid audit chain commitment in the bundle",
    )
    verify_bundle_cmd.add_argument(
        "--require-runtime-attestation",
        action="store_true",
        help="Require runtime attestation metadata in the bundle",
    )
    verify_bundle_cmd.add_argument(
        "--required-image-digest", help="Pinned container image digest required in attestation"
    )
    verify_bundle_cmd.add_argument(
        "--max-snapshot-age",
        type=int,
        help="Maximum allowed snapshot attestation age in seconds",
    )
    verify_bundle_cmd.add_argument("--expected-git-sha", help="Expected git commit SHA")
    verify_bundle_cmd.add_argument(
        "--manifest",
        help="Optional glovebox.yaml for Bridge airlock protected/writable path enforcement",
    )
    verify_bundle_cmd.add_argument(
        "--markdown-out", help="Optional path to write a Markdown verification summary"
    )
    verify_bundle_cmd.add_argument("--json", action="store_true", help="Output result as JSON")
    verify_bundle_cmd.set_defaults(handler=_cmd_verify_bundle)

    seed = subcommands.add_parser(
        "seed", help="Materialize deterministic PII-safe read-only Parquet fixtures"
    )
    seed.add_argument("--source-duckdb", help="Path to source DuckDB database")
    seed.add_argument("--source-dir", help="Directory containing source Parquet/CSV files")
    seed.add_argument("--out-dir", required=True, help="Output directory for Parquet fixtures")
    seed.add_argument(
        "--tables",
        action="append",
        default=[],
        help="Comma-separated or repeated table names to seed",
    )
    seed.add_argument(
        "--pii-rules",
        help="JSON file path or inline JSON list of {table, column, transform, params}",
    )
    seed.add_argument(
        "--foreign-keys",
        help=(
            "JSON file path or inline JSON list of "
            "{child_table, child_column, parent_table, parent_column}"
        ),
    )
    seed.add_argument(
        "--sample-rows", type=int, default=1000, help="Maximum sampled rows per table"
    )
    seed.add_argument(
        "--salt-env",
        default="GLOVEBOX_SEED_SALT",
        help="Environment variable containing the HMAC sanitization salt",
    )
    seed.add_argument(
        "--no-attestation",
        action="store_true",
        help="Do not write snapshot-attestation.json",
    )
    seed.add_argument(
        "--max-staleness-seconds",
        type=int,
        help="Optional max staleness seconds recorded in snapshot attestation",
    )
    seed.add_argument("--json", action="store_true", help="Output seed report as JSON")
    seed.set_defaults(handler=_cmd_seed)

    inspect_cmd = subcommands.add_parser(
        "inspect", help="Inspect a ChangeBundle and/or hash-chained audit log"
    )
    inspect_cmd.add_argument("--bundle", help="Path to change-bundle.json")
    inspect_cmd.add_argument("--audit-log", help="Path to tool-audit.jsonl")
    inspect_cmd.add_argument(
        "--signing-key-env",
        default="GLOVEBOX_SIGNING_KEY",
        help="Environment variable containing the HMAC signing key",
    )
    inspect_cmd.add_argument(
        "--format",
        choices=("text", "markdown", "json"),
        default="text",
        help="Output format",
    )
    inspect_cmd.set_defaults(handler=_cmd_inspect)

    for command in ("up", "reset", "down"):
        lifecycle = subcommands.add_parser(command, help=f"{command} sandbox lifecycle")
        _manifest_arg(lifecycle)
        lifecycle.add_argument("--profile", help="Profile to use")
        lifecycle.add_argument(
            "--state-dir", default=".glovebox/state", help="Local state directory"
        )
        add_host_executor_option(lifecycle)
        lifecycle.set_defaults(handler=_lifecycle)

    return parser


def _split_launch_remainder(argv: list[str]) -> tuple[list[str], list[str]]:
    if "--" not in argv:
        return argv, []
    dash_index = argv.index("--")
    before = argv[:dash_index]
    first_positional = next((arg for arg in before if not arg.startswith("-")), None)
    if first_positional != "launch":
        return argv, []
    return before, argv[dash_index + 1 :]


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parse_argv, launch_command = _split_launch_remainder(raw_argv)
    args = build_parser().parse_args(parse_argv)
    if launch_command:
        args.launch_command = launch_command
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
