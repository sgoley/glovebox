from __future__ import annotations

import json
import re
import stat
import subprocess
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from glovebox.adapters.duckdb import DuckDBEngineAdapter
from glovebox.audit_chain import append_chained_audit_entry, read_audit_chain_head
from glovebox.broker import HostBroker
from glovebox.collectors import (
    build_snapshot_attestation,
    verify_snapshot_attestation,
)
from glovebox.drivers import (
    DEFAULT_GEMINI_BASE_URL,
    DEFAULT_LITELLM_BASE_URL,
    DEFAULT_OPENAI_BASE_URL,
    GeminiDriver,
    OpenAICompatibleDriver,
    resolve_agent_driver,
)
from glovebox.inspector import (
    InspectionReport,
    format_inspection_report,
    inspect_audit_log,
    inspect_bundle,
)
from glovebox.manifest import GloveboxManifest, UpstreamSnapshot
from glovebox.protocols.seeder import PiiTransform
from glovebox.protocols.snapshot import SnapshotArtifact
from glovebox.receipts import (
    ChangeBundle,
    ExecutionReceipt,
    collect_runtime_attestation,
    sign_bundle,
)
from glovebox.runtime_loop import (
    AgentLoopRunner,
    AgentTurnAction,
    AgentTurnContext,
    ClaudeAgentSDKDriver,
    HostSubprocessDriver,
)
from glovebox.seeder import (
    DeterministicSanitizer,
    FixtureSeeder,
    ForeignKeyRelation,
    PiiColumnRule,
)

# ---------------------------------------------------------------------------
# Seeder & Sanitizer tests
# ---------------------------------------------------------------------------


def test_deterministic_sanitizer_all_transforms_and_none_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sanitizer = DeterministicSanitizer(salt="unit-test-salt")

    # None is handled safely across every transform.
    for action in PiiTransform:
        assert sanitizer.transform(None, action, {"kind": "email"}) is None

    assert sanitizer.transform("keep-me", PiiTransform.PASS, {}) == "keep-me"
    assert sanitizer.transform("secret", PiiTransform.REDACT, {}) == "[REDACTED]"
    assert sanitizer.transform("secret", PiiTransform.REDACT, {"replacement": "***"}) == "***"
    assert sanitizer.transform("drop-me", PiiTransform.DROP, {}) is None

    # Salted hash: deterministic and domain-scoped.
    h1 = sanitizer.transform("user-42", PiiTransform.SALTED_HASH, {"length": 12, "domain": "users"})
    h2 = sanitizer.transform("user-42", PiiTransform.SALTED_HASH, {"length": 12, "domain": "users"})
    h3 = sanitizer.transform(
        "user-42", PiiTransform.SALTED_HASH, {"length": 12, "domain": "orders"}
    )
    assert h1 == h2
    assert h1 != h3
    assert len(h1) == 12
    assert re.fullmatch(r"[0-9a-f]{12}", h1)

    # Format-preserving fakes.
    email = sanitizer.transform(
        "alice@corp.example", PiiTransform.FORMAT_PRESERVING_FAKE, {"kind": "email"}
    )
    assert email == sanitizer.transform(
        "alice@corp.example", PiiTransform.FORMAT_PRESERVING_FAKE, {"kind": "email"}
    )
    assert re.fullmatch(r"user_[0-9a-f]{12}@example\.test", email)

    phone = sanitizer.transform(
        "+1-555-999-0001", PiiTransform.FORMAT_PRESERVING_FAKE, {"kind": "phone"}
    )
    assert re.fullmatch(r"555-01\d{2}-\d{4}", phone)

    name = sanitizer.transform("Alice Smith", PiiTransform.FORMAT_PRESERVING_FAKE, {"kind": "name"})
    assert " " in name and name != "Alice Smith"

    ssn = sanitizer.transform("123-45-6789", PiiTransform.FORMAT_PRESERVING_FAKE, {"kind": "ssn"})
    assert re.fullmatch(r"000-\d{2}-\d{4}", ssn)

    text_val = sanitizer.transform(
        "freeform note", PiiTransform.FORMAT_PRESERVING_FAKE, {"kind": "text"}
    )
    assert text_val.startswith("synth_")

    uid = sanitizer.transform("raw-id", PiiTransform.FORMAT_PRESERVING_FAKE, {"kind": "uuid"})
    assert str(uuid.UUID(uid)) == uid

    with pytest.raises(ValueError, match="Unsupported fake kind"):
        sanitizer.transform("x", PiiTransform.FORMAT_PRESERVING_FAKE, {"kind": "passport"})

    # Date shifting across date, datetime, ISO strings, and entity_key seeding.
    orig_date = date(2026, 5, 10)
    shifted_date = sanitizer.transform(
        orig_date, PiiTransform.DATE_SHIFT, {"max_days": 15, "entity_key": "acct-1"}
    )
    assert isinstance(shifted_date, date) and not isinstance(shifted_date, datetime)
    assert abs((shifted_date - orig_date).days) <= 15

    orig_dt = datetime(2026, 5, 10, 14, 30, tzinfo=UTC)
    shifted_dt = sanitizer.transform(
        orig_dt, PiiTransform.DATE_SHIFT, {"max_days": 15, "entity_key": "acct-1"}
    )
    assert isinstance(shifted_dt, datetime)
    assert (shifted_dt.date() - orig_dt.date()).days == (shifted_date - orig_date).days

    iso_date = sanitizer.transform("2026-05-10", PiiTransform.DATE_SHIFT, {"max_days": 15})
    assert abs((date.fromisoformat(iso_date) - orig_date).days) <= 15

    iso_dt = sanitizer.transform(
        "2026-05-10T14:30:00Z", PiiTransform.DATE_SHIFT, {"max_days": 15, "entity_key": "acct-1"}
    )
    assert iso_dt.endswith("Z")
    assert datetime.fromisoformat(iso_dt.replace("Z", "+00:00")) == shifted_dt

    # salt_env and random ephemeral salt fallback.
    monkeypatch.setenv("GLOVEBOX_TEST_SALT", "env-salt-value")
    env_sanitizer = DeterministicSanitizer(salt_env="GLOVEBOX_TEST_SALT")
    assert env_sanitizer.transform("k", PiiTransform.SALTED_HASH, {}) == DeterministicSanitizer(
        salt="env-salt-value"
    ).transform("k", PiiTransform.SALTED_HASH, {})

    monkeypatch.delenv("GLOVEBOX_TEST_SALT")
    ephemeral_a = DeterministicSanitizer()
    ephemeral_b = DeterministicSanitizer()
    assert ephemeral_a.transform("k", PiiTransform.SALTED_HASH, {}) != ephemeral_b.transform(
        "k", PiiTransform.SALTED_HASH, {}
    )


def test_fixture_seeder_preserves_fk_integrity_and_writes_readonly_parquet(
    tmp_path: Path,
) -> None:
    source_db = tmp_path / "source.duckdb"
    conn = duckdb.connect(str(source_db))
    conn.execute(
        """
        CREATE TABLE users (
            user_id INTEGER,
            email VARCHAR,
            secret_note VARCHAR,
            signup_date DATE
        );
        INSERT INTO users VALUES
            (1, 'alice@example.org', 'vip-1', DATE '2026-01-10'),
            (2, 'bob@example.org', 'vip-2', DATE '2026-01-12'),
            (3, 'carol@example.org', 'vip-3', DATE '2026-01-15');

        CREATE TABLE orders (
            order_id INTEGER,
            user_id INTEGER,
            amount DOUBLE
        );
        INSERT INTO orders VALUES
            (100, 1, 25.0),
            (101, 2, 40.0),
            (102, 3, 99.0),
            (103, 1, 12.5);
        """
    )
    conn.close()

    output_dir = tmp_path / "fixtures"
    sanitizer = DeterministicSanitizer(salt="fixture-salt")
    # Pass child table BEFORE parent table to verify topological ordering.
    seeder = FixtureSeeder(
        source_duckdb=source_db,
        output_dir=output_dir,
        tables=["orders", "users"],
        pii_rules=[
            PiiColumnRule("users", "user_id", PiiTransform.SALTED_HASH, {"domain": "uid"}),
            PiiColumnRule(
                "users", "email", PiiTransform.FORMAT_PRESERVING_FAKE, {"kind": "email"}
            ),
            PiiColumnRule("users", "secret_note", PiiTransform.DROP),
            PiiColumnRule("users", "signup_date", PiiTransform.DATE_SHIFT, {"max_days": 7}),
            PiiColumnRule("orders", "user_id", PiiTransform.SALTED_HASH, {"domain": "uid"}),
        ],
        foreign_keys=[
            ForeignKeyRelation(
                child_table="orders",
                child_column="user_id",
                parent_table="users",
                parent_column="user_id",
            )
        ],
        sample_rows=2,
        sanitizer=sanitizer,
        emit_attestation=True,
        max_staleness_seconds=3600,
    )
    engine = DuckDBEngineAdapter(tmp_path / "state")
    report = seeder.seed(engine)

    assert report.strategy == "deterministic_pii_parquet"
    assert report.tables == ["users", "orders"]
    assert report.immutable_snapshot is True
    assert report.rows_loaded == 4  # 2 users + 2 matching orders (order 102 for user 3 dropped)
    assert "users.secret_note" in report.sanitized_fields
    assert report.details["dropped_columns"] == ["users.secret_note"]
    assert report.details["engine_status"] == "duckdb"

    users_pq = Path(report.details["files"]["users"])
    orders_pq = Path(report.details["files"]["orders"])
    att_path = Path(report.details["attestation_path"])
    for path in (users_pq, orders_pq, att_path):
        assert path.is_file()
        assert stat.S_IMODE(path.stat().st_mode) == 0o444

    # Verify via DuckDB: secret_note dropped, PII masked, and FK join matches!
    verify_conn = duckdb.connect(":memory:")
    user_cols = [
        row[0]
        for row in verify_conn.execute(
            f"DESCRIBE SELECT * FROM read_parquet('{users_pq}')"
        ).fetchall()
    ]
    assert "secret_note" not in user_cols
    joined = verify_conn.execute(
        f"""
        SELECT o.order_id, u.email, o.user_id
        FROM read_parquet('{orders_pq}') o
        JOIN read_parquet('{users_pq}') u
          ON o.user_id = u.user_id
        ORDER BY o.order_id
        """
    ).fetchall()
    verify_conn.close()
    assert len(joined) == 2
    assert all(row[1].endswith("@example.test") for row in joined)
    assert {row[0] for row in joined} == {100, 101}

    # Verify attestation sidecar against on-disk Parquet artifacts.
    attestation = json.loads(att_path.read_text(encoding="utf-8"))
    assert verify_snapshot_attestation(attestation, base_dir=output_dir) == []


def test_fixture_seeder_source_dir_and_table_fetcher_and_cycle_detection(tmp_path: Path) -> None:
    csv_dir = tmp_path / "csv_src"
    csv_dir.mkdir()
    (csv_dir / "customers.csv").write_text(
        "id,phone\n1,555-111-2222\n2,555-333-4444\n",
        encoding="utf-8",
    )

    out_csv = tmp_path / "out_csv"
    report = FixtureSeeder(
        source_dir=csv_dir,
        output_dir=out_csv,
        tables=["customers"],
        pii_rules=[
            PiiColumnRule(
                "customers", "phone", PiiTransform.FORMAT_PRESERVING_FAKE, {"kind": "phone"}
            )
        ],
        sanitizer=DeterministicSanitizer(salt="csv-salt"),
        emit_attestation=False,
    ).seed_to_directory()
    assert report.rows_loaded == 2
    assert report.details["attestation_path"] is None

    # table_fetcher source.
    def fetcher(table: str, limit: int | None) -> list[dict[str, Any]]:
        rows = [{"k": "a", "secret": "raw"}, {"k": "b", "secret": "raw2"}]
        return rows[:limit] if limit is not None else rows

    out_fetch = tmp_path / "out_fetch"
    fetch_report = FixtureSeeder(
        table_fetcher=fetcher,
        output_dir=out_fetch,
        tables=["items"],
        pii_rules=[PiiColumnRule("items", "secret", PiiTransform.REDACT)],
        sample_rows=1,
    ).seed_to_directory()
    assert fetch_report.rows_loaded == 1
    conn = duckdb.connect(":memory:")
    fetched_rows = conn.execute(
        f"SELECT k, secret FROM read_parquet('{fetch_report.details['files']['items']}')"
    ).fetchall()
    conn.close()
    assert fetched_rows == [("a", "[REDACTED]")]

    # Cyclic foreign keys fail closed.
    cyclic = FixtureSeeder(
        table_fetcher=fetcher,
        output_dir=tmp_path / "cycle",
        tables=["a", "b"],
        foreign_keys=[
            ForeignKeyRelation("a", "id", "b", "id"),
            ForeignKeyRelation("b", "id", "a", "id"),
        ],
    )
    with pytest.raises(ValueError, match="Cyclic"):
        cyclic.seed_to_directory()


# ---------------------------------------------------------------------------
# Multi-provider driver tests
# ---------------------------------------------------------------------------


def _sample_context(role: str = "director") -> AgentTurnContext:
    return AgentTurnContext(
        role=role,
        system_prompt="You are a careful data engineering agent.",
        projection=None,
        available_tools=[
            {
                "name": "run_tests",
                "description": "Run verification tests.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            }
        ],
        budget_snapshot={"task_tokens_used": 0, "task_max_tokens": 10000},
        handoff_markdown="# Handoff\nInitial step.",
    )


def test_openai_compatible_driver_json_and_tool_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, str], dict[str, Any], float]] = []

    def fake_post(
        url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        calls.append((url, headers, payload, timeout))
        if len(calls) == 1:
            return {
                "usage": {"total_tokens": 120},
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "kind": "delegate_worker",
                                    "worker_name": "writer",
                                    "worker_goal": "Fix staging SQL",
                                    "target_assets": ["stg_orders"],
                                    "summary": "Delegating SQL fix",
                                }
                            ),
                        }
                    }
                ],
            }
        return {
            "usage": {"prompt_tokens": 30, "completion_tokens": 15},
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "run_tests",
                                    "arguments": '{"selector":"stg_orders"}',
                                },
                            }
                        ],
                    }
                }
            ],
        }

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-12345")
    driver = OpenAICompatibleDriver(model="gpt-4o", http_client=fake_post)
    ctx = _sample_context()

    action1 = driver.next_action(ctx, [{"role": "user", "content": "Fix failing test"}])
    assert action1.kind == "delegate_worker"
    assert action1.worker_name == "writer"
    assert action1.target_assets == ["stg_orders"]
    assert action1.tokens_used == 120
    assert calls[0][0] == f"{DEFAULT_OPENAI_BASE_URL}/chat/completions"
    assert calls[0][1]["Authorization"] == "Bearer sk-test-12345"
    assert calls[0][2]["response_format"] == {"type": "json_object"}
    assert calls[0][2]["tools"][0]["function"]["name"] == "run_tests"

    action2 = driver.next_action(ctx, [{"role": "tool", "name": "x", "result": {"ok": True}}])
    assert action2.kind == "tool_call"
    assert action2.tool_name == "run_tests"
    assert action2.arguments == {"selector": "stg_orders"}
    assert action2.tokens_used == 45

    # Missing API key fails without leaking env values.
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        driver.next_action(ctx, [])

    # Local proxy with allow_empty_key=True works without Authorization header.
    local_driver = OpenAICompatibleDriver(
        base_url="http://localhost:11434/v1",
        allow_empty_key=True,
        http_client=fake_post,
    )
    action3 = local_driver.next_action(ctx, [])
    assert action3.kind == "tool_call"
    assert "Authorization" not in calls[-1][1]

    # Malformed response raises ValueError.
    bad_driver = OpenAICompatibleDriver(
        allow_empty_key=True,
        http_client=lambda *_args: {"choices": [{"message": {}}]},
    )
    with pytest.raises(ValueError, match="neither tool_calls nor content"):
        bad_driver.next_action(ctx, [])


def test_gemini_driver_generation_config_and_fallback_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[str, dict[str, str], dict[str, Any], float]] = []

    def fake_gemini_post(
        url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        captured.append((url, headers, payload, timeout))
        return {
            "usageMetadata": {"totalTokenCount": 88},
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "internal reasoning"},
                            {
                                "text": json.dumps(
                                    {
                                        "kind": "complete",
                                        "summary": "All gates passed.",
                                    }
                                )
                            },
                        ]
                    }
                }
            ],
        }

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "goog-fallback-key")
    driver = GeminiDriver(
        model="gemini-2.5-pro",
        thinking_budget=1024,
        temperature=0.2,
        http_client=fake_gemini_post,
    )
    action = driver.next_action(
        _sample_context(),
        [{"role": "user", "content": "Verify pipeline"}],
    )
    assert isinstance(action, AgentTurnAction)
    assert action.kind == "complete"
    assert action.summary == "All gates passed."
    assert action.tokens_used == 88

    url, headers, payload, _ = captured[0]
    assert url == f"{DEFAULT_GEMINI_BASE_URL}/models/gemini-2.5-pro:generateContent"
    assert headers == {"x-goog-api-key": "goog-fallback-key"}
    assert payload["generationConfig"]["responseMimeType"] == "application/json"
    assert payload["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 1024}
    assert payload["generationConfig"]["temperature"] == 0.2
    assert "systemInstruction" in payload

    # Native functionCall part support.
    fn_driver = GeminiDriver(
        api_key="explicit-key",
        http_client=lambda *_args: {
            "candidates": [
                {"content": {"parts": [{"functionCall": {"name": "run_tests", "args": {"a": 1}}}]}}
            ]
        },
    )
    fn_action = fn_driver.next_action(_sample_context(), [])
    assert fn_action.kind == "tool_call"
    assert fn_action.tool_name == "run_tests"
    assert fn_action.arguments == {"a": 1}


def test_resolve_agent_driver_all_providers() -> None:
    manifest = GloveboxManifest.model_validate(
        {
            "specVersion": "v1alpha1",
            "name": "driver-test",
            "defaultProfile": "local",
            "profiles": {"local": {"engine": "duckdb", "mode": "hermetic", "auth": "none"}},
        }
    )

    d_openai = resolve_agent_driver("openai", model="gpt-4o-mini")
    assert isinstance(d_openai, OpenAICompatibleDriver)
    assert d_openai.base_url == DEFAULT_OPENAI_BASE_URL

    d_litellm = resolve_agent_driver("litellm", model="claude-sonnet")
    assert isinstance(d_litellm, OpenAICompatibleDriver)
    assert d_litellm.base_url == DEFAULT_LITELLM_BASE_URL
    assert d_litellm.allow_empty_key is True

    d_compat = resolve_agent_driver("openai-compatible", base_url="http://localhost:9000/v1")
    assert isinstance(d_compat, OpenAICompatibleDriver)
    assert d_compat.base_url == "http://localhost:9000/v1"

    d_gemini = resolve_agent_driver("gemini")
    assert isinstance(d_gemini, GeminiDriver)

    d_claude = resolve_agent_driver("claude", manifest=manifest)
    assert isinstance(d_claude, ClaudeAgentSDKDriver)

    d_sub = resolve_agent_driver("subprocess", command=["python3", "-m", "dummy"])
    assert isinstance(d_sub, HostSubprocessDriver)

    with pytest.raises(ValueError, match="Unknown agent driver provider"):
        resolve_agent_driver("unknown-provider")


def test_driver_integrates_with_agent_loop_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.test"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    (tmp_path / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    class DummyAdapter:
        def run_tests(self, **_kwargs: Any) -> dict[str, Any]:
            return {"success": True, "output": "ok"}

    manifest = GloveboxManifest.model_validate(
        {
            "specVersion": "v1alpha1",
            "name": "loop-driver-test",
            "defaultProfile": "local",
            "toolPolicy": {
                "mode": "governed-tools-only",
                "allowRawSql": False,
                "allowedAgentTools": ["run_tests"],
                "requireReceiptsForCompletion": True,
            },
            "agents": {
                "topology": "single-agent",
                "runtime": {"adapter": "generic-mcp", "host": "local", "maxSteps": 4},
                "director": {"model": "gpt-4o-mini", "allowedTools": ["run_tests"]},
            },
            "sessions": {"mode": "single", "emitChangePatch": False, "emitSandboxCheck": False},
            "verify": [{"type": "pytest"}],
            "profiles": {"local": {"engine": "duckdb", "mode": "hermetic", "auth": "none"}},
        }
    )
    responses = iter(
        [
            {
                "usage": {"total_tokens": 25},
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {"function": {"name": "run_tests", "arguments": "{}"}}
                            ]
                        }
                    }
                ],
            },
            {
                "usage": {"total_tokens": 15},
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"kind": "complete", "summary": "Verified via OpenAI driver"}
                            )
                        }
                    }
                ],
            },
        ]
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-loop-test")
    driver = OpenAICompatibleDriver(http_client=lambda *_args: next(responses))
    broker = HostBroker(
        manifest,
        workspace_dir=tmp_path,
        artifacts_dir=tmp_path / "artifacts",
        fixtures_dir=tmp_path / "fixtures",
        run_id="loop-driver",
        signing_key="loop-key",
        engine_adapter=DummyAdapter(),
    )
    runner = AgentLoopRunner(
        manifest,
        broker,
        driver,
        workspace_dir=tmp_path,
        artifacts_dir=tmp_path / "artifacts",
        fixtures_dir=tmp_path / "fixtures",
        run_id="loop-driver",
    )
    result = runner.run("Run tests and complete")
    assert result["status"] == "completed"
    assert result["summary"] == "Verified via OpenAI driver"
    assert result["gate"]["passed"] is True


# ---------------------------------------------------------------------------
# Inspector tests
# ---------------------------------------------------------------------------


def _build_signed_bundle_and_audit(tmp_path: Path, signing_key: str) -> tuple[Path, Path]:
    audit_path = tmp_path / "tool-audit.jsonl"
    append_chained_audit_entry(
        audit_path,
        {
            "run_id": "run-42",
            "actor": "director",
            "tool": "delegate_worker",
            "arguments": {"worker_name": "writer", "worker_goal": "Patch SQL model"},
            "success": True,
            "error": None,
        },
    )
    append_chained_audit_entry(
        audit_path,
        {
            "run_id": "run-42",
            "actor": "worker:writer",
            "tool": "run_tests",
            "arguments": {"selector": "fct_orders"},
            "success": True,
            "error": None,
        },
    )
    append_chained_audit_entry(
        audit_path,
        {
            "run_id": "run-42",
            "actor": "worker:writer",
            "tool": "bounded_readonly_query",
            "arguments": {"sql": "SELECT * FROM prod.secret"},
            "success": False,
            "error": "Tool 'bounded_readonly_query' is not allowed for role worker:writer",
        },
    )
    root, count = read_audit_chain_head(audit_path)

    snap_file = tmp_path / "snap.json"
    snap_file.write_text('{"ok": true}', encoding="utf-8")
    snap = UpstreamSnapshot(
        id="airflow-prod", source="airflow-runs", mount_path=str(tmp_path)
    )
    att = build_snapshot_attestation(
        snap,
        [SnapshotArtifact("airflow-prod", "airflow-runs", snap_file, datetime.now(UTC))],
    )

    receipt = ExecutionReceipt(
        receipt_id="run-42-r1",
        invocation_id="inv-1",
        tool_name="diff_data",
        gate_type="prod-diff",
        status="passed",
        target_assets=["fct_orders"],
        summary="tables match",
        metrics={
            "schema_matches": True,
            "row_count_matches": True,
            "content_matches": True,
            "differences": [],
            "prod": {"table": "prod.fct_orders"},
            "sandbox": {"table": "sandbox.fct_orders"},
        },
        cost_summary={"bytes_billed": 2048, "query_count": 2},
    )
    bundle = ChangeBundle(
        target_assets=["fct_orders"],
        receipts=[receipt],
        cost_summary={"bytes_billed": 2048, "query_count": 2},
        runtime_attestation=collect_runtime_attestation(outer_sandbox="docker"),
        audit_chain_root=root,
        audit_entry_count=count,
        snapshot_attestations=[att],
        changed_paths=["models/fct_orders.sql"],
    )
    sign_bundle(bundle, signing_key)
    bundle_path = tmp_path / "change-bundle.json"
    bundle.write(bundle_path)
    return bundle_path, audit_path


def test_inspect_bundle_and_formats(tmp_path: Path) -> None:
    bundle_path, audit_path = _build_signed_bundle_and_audit(tmp_path, "bundle-secret-key")
    report = inspect_bundle(
        bundle_path, audit_log_path=audit_path, signing_key="bundle-secret-key"
    )

    assert isinstance(report, InspectionReport)
    assert report.verdict_ok is True
    assert report.signature_verified is True
    assert report.run_id == "run-42"
    assert report.audit_chain["valid"] is True
    assert report.audit_chain["entry_count"] == 3
    assert report.tool_summary["total_calls"] == 3
    assert report.tool_summary["allowed"] == 2
    assert report.tool_summary["denied"] == 1
    assert report.tool_summary["error_count"] == 1
    assert report.tool_summary["per_actor"] == {"director": 1, "worker:writer": 2}
    assert len(report.delegations) == 1
    assert report.delegations[0]["worker"] == "writer"
    assert report.cost_summary == {"bytes_billed": 2048, "query_count": 2}
    assert report.prod_diff_summary["checked"] is True
    assert report.prod_diff_summary["passed"] is True
    assert report.prod_diff_summary["comparisons"][0]["prod_table"] == "prod.fct_orders"
    assert report.changed_paths == ["models/fct_orders.sql"]
    assert len(report.snapshot_attestations) == 1

    # Formatting checks.
    text_out = format_inspection_report(report, fmt="text")
    assert "Glovebox Inspection: PASS" in text_out
    assert "worker:writer=2" in text_out

    md_out = format_inspection_report(report, fmt="markdown")
    assert "## Glovebox Inspection: PASS" in md_out
    assert "| `writer` |" in md_out

    json_out = format_inspection_report(report, fmt="json")
    assert json.loads(json_out) == report.to_dict()

    with pytest.raises(ValueError, match="Unsupported report format"):
        format_inspection_report(report, fmt="xml")  # type: ignore[arg-type]


def test_inspector_detects_tampered_audit_chain_and_bad_signature(tmp_path: Path) -> None:
    bundle_path, audit_path = _build_signed_bundle_and_audit(tmp_path, "bundle-secret-key")

    # Wrong signing key fails signature check and verdict.
    bad_sig_report = inspect_bundle(
        bundle_path, audit_log_path=audit_path, signing_key="wrong-key"
    )
    assert bad_sig_report.verdict_ok is False
    assert bad_sig_report.signature_verified is False

    # Inspecting without signing_key reports signature_verified=False and a warning.
    nokey_report = inspect_bundle(bundle_path, audit_log_path=audit_path)
    assert nokey_report.signature_verified is False
    assert any("signing_key" in w for w in nokey_report.warnings)

    # Tamper with an audit log entry.
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    tampered_entry = json.loads(lines[1])
    tampered_entry["tool"] = "tampered_tool"
    lines[1] = json.dumps(tampered_entry)
    audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    tampered_audit_report = inspect_audit_log(audit_path)
    assert tampered_audit_report.verdict_ok is False
    assert tampered_audit_report.signature_verified is None
    assert tampered_audit_report.audit_chain["valid"] is False
    assert tampered_audit_report.audit_chain["errors"]

    tampered_bundle_report = inspect_bundle(
        bundle_path, audit_log_path=audit_path, signing_key="bundle-secret-key"
    )
    assert tampered_bundle_report.verdict_ok is False
    assert tampered_bundle_report.audit_chain["valid"] is False
