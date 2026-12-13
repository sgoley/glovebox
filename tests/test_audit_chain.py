import json
from pathlib import Path

from glovebox.audit_chain import (
    GENESIS_HASH,
    append_chained_audit_entry,
    compute_entry_hash,
    read_audit_chain_head,
    verify_audit_chain,
)


def append_entries(path: Path, count: int = 3) -> list[dict]:
    entries = []
    for index in range(count):
        entries.append(
            append_chained_audit_entry(path, {"at": f"t{index}", "tool": "preview_sample"})
        )
    return entries


def rewrite_lines(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_multi_entry_chain_verifies_and_links(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    entries = append_entries(path, 3)

    assert [entry["seq"] for entry in entries] == [1, 2, 3]
    assert entries[0]["prev_hash"] == GENESIS_HASH
    assert entries[1]["prev_hash"] == entries[0]["entry_hash"]
    assert entries[2]["prev_hash"] == entries[1]["entry_hash"]
    assert entries[0]["entry_hash"] == compute_entry_hash(entries[0])

    verdict = verify_audit_chain(path)
    assert verdict.passed is True
    assert verdict.entry_count == 3
    assert verdict.chain_root == entries[-1]["entry_hash"]
    assert verdict.errors == []

    head, count = read_audit_chain_head(path)
    assert head == entries[-1]["entry_hash"]
    assert count == 3


def test_verify_passes_with_matching_expected_root_and_count(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    entries = append_entries(path, 2)

    verdict = verify_audit_chain(
        path, expected_root=entries[-1]["entry_hash"], expected_count=2
    )
    assert verdict.passed is True


def test_tampered_field_in_second_line_fails_verification(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    append_entries(path, 3)
    lines = path.read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[1])
    entry["tool"] = "run_transform"
    lines[1] = json.dumps(entry, sort_keys=True)
    rewrite_lines(path, lines)

    verdict = verify_audit_chain(path)
    assert verdict.passed is False
    assert any("entry_hash mismatch" in error for error in verdict.errors)


def test_deleted_middle_line_fails_verification(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    append_entries(path, 3)
    lines = path.read_text(encoding="utf-8").splitlines()
    del lines[1]
    rewrite_lines(path, lines)

    verdict = verify_audit_chain(path)
    assert verdict.passed is False
    assert any(
        "sequence mismatch" in error or "prev_hash mismatch" in error for error in verdict.errors
    )


def test_reordered_lines_fail_verification(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    append_entries(path, 3)
    lines = path.read_text(encoding="utf-8").splitlines()
    lines[1], lines[2] = lines[2], lines[1]
    rewrite_lines(path, lines)

    verdict = verify_audit_chain(path)
    assert verdict.passed is False


def test_mismatched_expected_root_fails(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    append_entries(path, 2)

    verdict = verify_audit_chain(path, expected_root="f" * 64)
    assert verdict.passed is False
    assert any("Chain root mismatch" in error for error in verdict.errors)


def test_mismatched_expected_count_fails(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    append_entries(path, 2)

    verdict = verify_audit_chain(path, expected_count=5)
    assert verdict.passed is False
    assert any("Entry count mismatch" in error for error in verdict.errors)


def test_missing_file_fails_closed(tmp_path: Path) -> None:
    verdict = verify_audit_chain(tmp_path / "nope.jsonl")
    assert verdict.passed is False
    assert any("not found" in error for error in verdict.errors)


def test_corrupted_json_line_fails_verification(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    append_entries(path, 2)
    lines = path.read_text(encoding="utf-8").splitlines()
    lines[0] = "{not json"
    rewrite_lines(path, lines)

    verdict = verify_audit_chain(path)
    assert verdict.passed is False
    assert any("corrupted JSON" in error for error in verdict.errors)


def test_read_head_empty_or_missing(tmp_path: Path) -> None:
    assert read_audit_chain_head(tmp_path / "missing.jsonl") == (None, 0)
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert read_audit_chain_head(empty) == (None, 0)
