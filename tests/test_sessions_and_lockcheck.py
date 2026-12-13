from __future__ import annotations

import json
import subprocess
from pathlib import Path

from glovebox.lockcheck import run_lock_check
from glovebox.manifest import SessionsConfig
from glovebox.sessions import SandboxCheckResult, SessionChainManager, SessionHandoff


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def init_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "tests@example.invalid")
    git(repo, "config", "user.name", "Glovebox Tests")


def test_session_chain_emits_artifacts_and_applies_parent_patch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)
    tracked = repo / "pipeline.sql"
    tracked.write_text("select 1 as value;\n", encoding="utf-8")
    git(repo, "add", "pipeline.sql")
    git(repo, "commit", "-m", "base")
    base_commit = git(repo, "rev-parse", "HEAD")

    artifacts = tmp_path / "artifacts"
    config = SessionsConfig(mode="chain")
    first = SessionChainManager(repo, artifacts, config)
    tracked.write_text("select 2 as value;\n", encoding="utf-8")
    patch = first.emit_change_patch()
    assert patch.name == "change.patch"
    assert first.patch_sha256
    assert "select 2" in patch.read_text(encoding="utf-8")

    handoff = first.write_handoff(
        SessionHandoff(
            goal="Update a model safely",
            progress=["Changed the selected expression"],
            open_issues=["Confirm downstream expectations"],
            next_steps=["Run verification"],
            parent_patch_ref=str(patch),
            receipt_ids=["receipt-1"],
        )
    )
    check = first.write_sandbox_check(
        SandboxCheckResult(
            code_diff_stats={"files_changed": 1, "insertions": 1, "deletions": 1},
            data_diff_results={"rows_changed": 1},
            verification_gate_results={"unit": "passed"},
            receipt_ids=["receipt-1"],
        )
    )
    assert "## Goal" in handoff.read_text(encoding="utf-8")
    check_payload = json.loads(check.read_text(encoding="utf-8"))
    assert check_payload["patch_sha256"] == first.patch_sha256
    assert check_payload["receipt_ids"] == ["receipt-1"]

    # A new session starts on the original clean base, then applies the parent patch.
    git(repo, "reset", "--hard", base_commit)
    second = SessionChainManager(repo, artifacts / "session-2", config)
    second.apply_parent_patch(patch)
    assert "select 2" in tracked.read_text(encoding="utf-8")
    tracked.write_text("select 2 as value\nwhere value > 0;\n", encoding="utf-8")
    combined = second.emit_change_patch()
    contents = combined.read_text(encoding="utf-8")
    assert "select 2" in contents
    assert "where value > 0" in contents
    assert second.patch_sha256


def test_session_chain_rejects_patch_that_does_not_apply(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-m", "base")
    patch = tmp_path / "invalid.patch"
    patch.write_text("not a git patch\n", encoding="utf-8")
    manager = SessionChainManager(repo, tmp_path / "artifacts", SessionsConfig())
    try:
        manager.apply_parent_patch(patch)
    except RuntimeError as exc:
        assert "does not apply cleanly" in str(exc)
    else:
        raise AssertionError("invalid parent patch unexpectedly applied")


def test_lockcheck_detects_modified_and_untracked_lockfiles(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)
    lockfile = repo / "poetry.lock"
    lockfile.write_bytes(b"package-a==1.0\n")
    git(repo, "add", "poetry.lock")
    git(repo, "commit", "-m", "lock baseline")

    clean = run_lock_check(repo, ["poetry.lock"], base_ref="HEAD", mode="strict")
    assert clean.passed
    assert clean.checked_files[0].status == "unchanged"

    lockfile.write_bytes(b"package-a==2.0\n")
    strict = run_lock_check(repo, ["poetry.lock"], base_ref="HEAD", mode="strict")
    assert not strict.passed
    assert strict.checked_files[0].status == "modified"
    assert strict.checked_files[0].base_sha256 != strict.checked_files[0].current_sha256

    warn = run_lock_check(repo, ["poetry.lock"], base_ref="HEAD", mode="warn")
    assert warn.passed
    assert "modified" in warn.summary

    (repo / "new.lock").write_text("new dependency\n", encoding="utf-8")
    untracked = run_lock_check(repo, ["new.lock"], base_ref="HEAD", mode="strict")
    assert not untracked.passed
    assert untracked.checked_files[0].status == "added"


def test_lockcheck_reports_deleted_files_and_absent_files_without_crashing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)
    (repo / "uv.lock").write_text("locked\n", encoding="utf-8")
    git(repo, "add", "uv.lock")
    git(repo, "commit", "-m", "lock baseline")
    (repo / "uv.lock").unlink()

    report = run_lock_check(repo, ["uv.lock", "future.lock"], base_ref="HEAD")
    assert not report.passed
    assert [item.status for item in report.checked_files] == ["deleted", "unchanged"]


def workflow_patch(path: Path) -> Path:
    patch = path / "workflow.patch"
    patch.write_text(
        """diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml
new file mode 100644
index 0000000..1111111
--- /dev/null
+++ b/.github/workflows/ci.yml
@@ -0,0 +1 @@
+name: ci
""",
        encoding="utf-8",
    )
    return patch


def test_check_patch_scope_defaults_to_configured_change_patch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    patch = workflow_patch(artifacts)
    configured = artifacts / "change.patch"
    configured.write_text(patch.read_text(encoding="utf-8"), encoding="utf-8")
    manager = SessionChainManager(repo, artifacts, SessionsConfig())

    verdict = manager.check_patch_scope()
    assert not verdict.passed
    assert verdict.protected_violations == [".github/workflows/ci.yml"]

    explicit = manager.check_patch_scope(patch)
    assert explicit.protected_violations == [".github/workflows/ci.yml"]


def test_apply_parent_patch_airlock_refuses_protected_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-m", "base")
    patch = workflow_patch(tmp_path)
    manager = SessionChainManager(repo, tmp_path / "artifacts", SessionsConfig())

    try:
        manager.apply_parent_patch(patch, enforce_airlock=True)
    except PermissionError as exc:
        assert "protected paths" in str(exc)
        assert ".github/workflows/ci.yml" in str(exc)
    else:
        raise AssertionError("protected parent patch unexpectedly passed the airlock")
    assert not (repo / ".github/workflows/ci.yml").exists()
