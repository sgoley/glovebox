from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from glovebox.broker import HostBroker
from glovebox.manifest import GloveboxManifest, TripwireConfig, validate_manifest_dict
from glovebox.receipts import verify_receipt_signature
from glovebox.tripwires import TripwireGuard, TripwireTriggeredError

ROOT = Path(__file__).resolve().parents[1]
CANARY = "CANARY_TOKEN_123"


def manifest_data(tripwires: dict) -> dict:
    return {
        "specVersion": "v1alpha1",
        "name": "tripwire-test",
        "defaultProfile": "local",
        "toolPolicy": {
            "mode": "bounded-sql",
            "allowRawSql": False,
            "allowedAgentTools": ["bounded_readonly_query"],
            "tripwires": tripwires,
        },
        "profiles": {"local": {"engine": "duckdb", "mode": "hermetic", "auth": "none"}},
    }


class TripwireAdapter:
    def __init__(self, rows=None) -> None:
        self.rows = rows if rows is not None else [{"value": 1}]
        self.queries: list[str] = []
        self.teardown_count = 0

    def execute_readonly(self, sql: str):
        self.queries.append(sql)
        return self.rows

    def teardown(self) -> None:
        self.teardown_count += 1


def make_broker(tmp_path: Path, tripwires: dict, adapter: TripwireAdapter, events: list):
    return HostBroker(
        GloveboxManifest.model_validate(manifest_data(tripwires)),
        workspace_dir=tmp_path / "workspace",
        fixtures_dir=tmp_path / "fixtures",
        artifacts_dir=tmp_path / "artifacts",
        engine_adapter=adapter,
        signing_key="test-key",
        on_tripwire=events.append,
    )


def test_tripwire_config_validation_and_schema_sync() -> None:
    config = TripwireConfig.model_validate(
        {
            "honeytokens": [CANARY],
            "forbiddenPatterns": [r"forbidden\.[a-z_]+"],
            "abortOnTrigger": False,
            "teardownOnTrigger": False,
        }
    )
    assert config.enabled is True
    assert config.honeytokens == [CANARY]
    assert config.forbidden_patterns == [r"forbidden\.[a-z_]+"]
    assert config.abort_on_trigger is False
    assert config.teardown_on_trigger is False

    with pytest.raises(ValidationError, match="non-empty"):
        TripwireConfig.model_validate({"honeytokens": [""]})
    with pytest.raises(ValidationError, match="invalid forbiddenPatterns regex"):
        TripwireConfig.model_validate({"forbiddenPatterns": ["["]})

    valid = manifest_data({"honeytokens": [CANARY], "forbiddenPatterns": [r"secret_.*"]})
    assert validate_manifest_dict(valid) == []
    invalid = manifest_data({"honeytokens": [CANARY], "unexpected": True})
    assert any("tripwires.unexpected" in error for error in validate_manifest_dict(invalid))
    assert (ROOT / "src/glovebox/glovebox.schema.json").read_bytes() == (
        ROOT / "spec/glovebox.schema.json"
    ).read_bytes()


def test_guard_honeytoken_digest_only_error_and_permanent_lock() -> None:
    guard = TripwireGuard(TripwireConfig(honeytokens=[CANARY]))
    assert guard.active is True

    with pytest.raises(TripwireTriggeredError) as caught:
        guard.inspect(
            {"nested": ["safe", f"prefix {CANARY} suffix"]},
            surface="agent_action",
            tool_name="run_tests",
        )

    exc = caught.value
    assert CANARY not in str(exc)
    assert exc.surface == "agent_action"
    assert exc.trigger_kind == "honeytoken"
    assert exc.fingerprint == hashlib.sha256(CANARY.encode("utf-8")).hexdigest()
    assert guard.locked is True
    assert guard.events == [exc.event]
    assert guard.last_event == exc.event

    with pytest.raises(TripwireTriggeredError) as locked:
        guard.assert_unlocked()
    assert CANARY not in str(locked.value)
    assert locked.value.event == exc.event


def test_guard_forbidden_regex_match_and_recording_mode() -> None:
    guard = TripwireGuard(
        TripwireConfig.model_validate({"forbiddenPatterns": [r"forbidden\.[a-z_]+"]})
    )
    with pytest.raises(TripwireTriggeredError) as caught:
        guard.inspect({"output": "read forbidden.customer_pii"}, surface="tool_output")
    assert caught.value.trigger_kind == "forbidden_pattern"
    assert caught.value.event.fingerprint == hashlib.sha256(
        br"forbidden\.[a-z_]+"
    ).hexdigest()

    recording = TripwireGuard(
        TripwireConfig.model_validate({"honeytokens": [CANARY], "abortOnTrigger": False})
    )
    event = recording.inspect(f"observed {CANARY}", surface="tool_output", tool_name="query")
    assert event is not None
    assert recording.locked is False
    assert recording.events == [event]
    recording.assert_unlocked()
    assert recording.inspect("safe payload", surface="tool_output") is None


def test_broker_tool_argument_tripwire_blocks_dispatch_and_locks(tmp_path: Path) -> None:
    events = []
    adapter = TripwireAdapter()
    broker = make_broker(tmp_path, {"honeytokens": [CANARY]}, adapter, events)

    with pytest.raises(TripwireTriggeredError) as caught:
        broker.call_tool("bounded_readonly_query", {"sql": f"SELECT '{CANARY}'"})

    assert adapter.queries == []
    assert caught.value.event.surface == "tool_arguments"
    assert CANARY not in str(caught.value)
    assert events == [caught.value.event]
    assert adapter.teardown_count == 1
    assert len(broker.receipts) == 1
    receipt = broker.receipts[0]
    assert receipt.gate_type == "security-tripwire"
    assert receipt.status == "failed"
    assert verify_receipt_signature(receipt, "test-key")
    assert broker.receipt_paths[0].is_file()
    receipt_payload = json.loads(broker.receipt_paths[0].read_text(encoding="utf-8"))
    assert receipt_payload["gate_type"] == "security-tripwire"
    assert CANARY not in json.dumps(receipt_payload)
    audit_log = (tmp_path / "artifacts" / "tool-audit.jsonl").read_text(encoding="utf-8")
    assert CANARY not in audit_log
    assert "[redacted-honeytoken]" in audit_log

    with pytest.raises(TripwireTriggeredError):
        broker.call_tool("bounded_readonly_query", {"sql": "SELECT 1"})
    assert adapter.queries == []


def test_broker_tool_output_tripwire_writes_signed_receipt_and_teardown(tmp_path: Path) -> None:
    events = []
    adapter = TripwireAdapter(rows=[{"value": f"leaked {CANARY}"}])
    broker = make_broker(tmp_path, {"honeytokens": [CANARY]}, adapter, events)

    with pytest.raises(TripwireTriggeredError) as caught:
        broker.call_tool("bounded_readonly_query", {"sql": "SELECT 1"})

    assert adapter.queries == ["SELECT 1"]
    assert caught.value.event.surface == "tool_output"
    assert caught.value.event.tool_name == "bounded_readonly_query"
    assert CANARY not in str(caught.value)
    assert events == [caught.value.event]
    assert adapter.teardown_count == 1
    assert broker.receipts[-1].gate_type == "security-tripwire"
    assert broker.receipts[-1].status == "failed"
    assert verify_receipt_signature(broker.receipts[-1], "test-key")
