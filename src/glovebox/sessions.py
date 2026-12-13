"""Sequential session chains and structured acceptance artifacts."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from glovebox.bridge import BridgeAirlockVerdict, verify_patch_scope
from glovebox.manifest import SessionsConfig


@dataclass
class SessionHandoff:
    goal: str
    progress: list[str] = field(default_factory=list)
    open_issues: list[str] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)
    parent_patch_ref: str | None = None
    receipt_ids: list[str] = field(default_factory=list)
    session_id: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


@dataclass
class SandboxCheckResult:
    code_diff_stats: dict[str, Any] = field(default_factory=dict)
    patch_sha256: str = ""
    data_diff_results: dict[str, Any] = field(default_factory=dict)
    verification_gate_results: dict[str, Any] = field(default_factory=dict)
    receipt_ids: list[str] = field(default_factory=list)
    passed: bool = True
    summary: str = ""
    changed_paths: list[str] = field(default_factory=list)


class SessionChainManager:
    """Create and apply the artifacts that connect sequential work sessions."""

    def __init__(self, repo_dir: Path, artifacts_dir: Path, config: SessionsConfig):
        self.repo_dir = Path(repo_dir).resolve()
        self.artifacts_dir = Path(artifacts_dir).resolve()
        self.config = config
        self.last_patch_sha256: str | None = None

    @property
    def patch_sha256(self) -> str | None:
        """SHA-256 of the most recently emitted patch."""
        return self.last_patch_sha256

    def _configured_path(self, configured: str, fallback_name: str) -> Path:
        path = Path(configured)
        if path.is_absolute():
            parts = path.parts
            if len(parts) >= 3 and parts[1] == "artifacts":
                return self.artifacts_dir.joinpath(*parts[2:])
            return path
        if configured:
            return self.artifacts_dir / path
        return self.artifacts_dir / fallback_name

    def _git(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", *args],
            cwd=self.repo_dir,
            capture_output=True,
            check=False,
        )

    def check_patch_scope(
        self,
        patch_path: Path | None = None,
        *,
        writable_paths: Sequence[str] | None = None,
        protected_paths: Sequence[str] | None = None,
        allow_protected_paths: Sequence[str] | None = None,
        use_default_protected: bool = True,
    ) -> BridgeAirlockVerdict:
        """Check a patch against protected and writable path scopes."""
        patch = (
            Path(patch_path)
            if patch_path is not None
            else self._configured_path(self.config.change_patch_path, "change.patch")
        )
        if not patch.is_absolute() and (self.repo_dir / patch).exists():
            patch = self.repo_dir / patch
        return verify_patch_scope(
            patch,
            writable_paths=writable_paths,
            protected_paths=protected_paths,
            allow_protected_paths=allow_protected_paths,
            use_default_protected=use_default_protected,
        )

    def apply_parent_patch(
        self,
        patch_path: Path,
        *,
        enforce_airlock: bool = False,
        writable_paths: Sequence[str] | None = None,
        protected_paths: Sequence[str] | None = None,
        allow_protected_paths: Sequence[str] | None = None,
    ) -> None:
        """Apply the prior session's patch after checking it applies cleanly."""
        patch = Path(patch_path)
        if not patch.is_absolute() and (self.repo_dir / patch).exists():
            patch = self.repo_dir / patch
        patch = patch.resolve()
        if not patch.is_file():
            raise FileNotFoundError(f"Parent change patch not found: {patch}")
        if enforce_airlock:
            verdict = verify_patch_scope(
                patch,
                writable_paths=writable_paths,
                protected_paths=protected_paths,
                allow_protected_paths=allow_protected_paths,
            )
            if not verdict.passed:
                raise PermissionError("; ".join(verdict.errors) or "Patch failed airlock check")
        check = self._git("apply", "--check", str(patch))
        if check.returncode:
            message = check.stderr.decode(errors="replace").strip()
            raise RuntimeError(f"Parent change patch does not apply cleanly: {message}")
        applied = self._git("apply", str(patch))
        if applied.returncode:
            message = applied.stderr.decode(errors="replace").strip()
            raise RuntimeError(f"Could not apply parent change patch: {message}")

    def emit_change_patch(self, base_ref: str = "HEAD", out_path: Path | None = None) -> Path:
        """Write a stable binary-capable diff against ``base_ref`` and record its digest."""
        result = self._git(
            "diff",
            "--binary",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            base_ref,
            "--",
        )
        if result.returncode:
            message = result.stderr.decode(errors="replace").strip()
            raise RuntimeError(f"Could not create change patch from {base_ref!r}: {message}")
        destination = (
            Path(out_path)
            if out_path is not None
            else self._configured_path(self.config.change_patch_path, "change.patch")
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(result.stdout)
        self.last_patch_sha256 = hashlib.sha256(result.stdout).hexdigest()
        return destination

    def write_handoff(self, handoff: SessionHandoff, out_path: Path | None = None) -> Path:
        destination = (
            Path(out_path)
            if out_path is not None
            else self._configured_path(self.config.handoff_path, "handoff.md")
        )
        destination.parent.mkdir(parents=True, exist_ok=True)

        def markdown_list(items: list[str]) -> str:
            return "\n".join(f"- {item}" for item in items) if items else "- None"

        text = "\n".join(
            [
                "# Session handoff",
                "",
                f"- Session: {handoff.session_id or 'unspecified'}",
                f"- Created: {handoff.created_at}",
                f"- Parent patch: {handoff.parent_patch_ref or 'none'}",
                "",
                "## Goal",
                "",
                handoff.goal,
                "",
                "## Progress",
                "",
                markdown_list(handoff.progress),
                "",
                "## Open issues",
                "",
                markdown_list(handoff.open_issues),
                "",
                "## Next steps",
                "",
                markdown_list(handoff.next_steps),
                "",
                "## Receipt IDs",
                "",
                markdown_list(handoff.receipt_ids),
                "",
            ]
        )
        destination.write_text(text, encoding="utf-8")
        return destination

    def write_sandbox_check(
        self, result: SandboxCheckResult, out_path: Path | None = None
    ) -> Path:
        destination = (
            Path(out_path)
            if out_path is not None
            else self._configured_path(self.config.sandbox_check_path, "sandbox-check.json")
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(result)
        if not payload["patch_sha256"] and self.last_patch_sha256:
            payload["patch_sha256"] = self.last_patch_sha256
        destination.write_text(json.dumps(payload, sort_keys=True, indent=2), encoding="utf-8")
        return destination
