"""Hardened local DuckDB reference adapter."""

from __future__ import annotations

import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from cleanroom.adapters.sql import validate_readonly_sql
from cleanroom.manifest import Profile
from cleanroom.protocols.engine import CheckpointRef, EngineAdapter, EngineState

CHECKPOINT_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")


class DuckDBEngineAdapter(EngineAdapter):
    """File-copy checkpointing adapter for hermetic local DuckDB profiles."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        memory_mb: int = 512,
        threads: int = 1,
        hardened: bool = True,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.root = self.state_dir / "duckdb"
        self.db_path = self.root / "main.duckdb"
        self.baseline_path = self.root / "baseline.duckdb"
        self.checkpoints_dir = self.root / "checkpoints"
        self.memory_mb = memory_mb
        self.threads = threads
        self.hardened = hardened

    @classmethod
    def from_profile(cls, profile: Profile, state_dir: str | Path) -> DuckDBEngineAdapter:
        options = profile.engine_options
        limits = profile.limits
        default_memory = limits.memory_mb if limits and limits.memory_mb else 512
        default_threads = limits.threads if limits and limits.threads else 1
        return cls(
            state_dir,
            memory_mb=int(options.get("memoryMb", default_memory)),
            threads=int(options.get("threads", default_threads)),
            hardened=bool(options.get("hardened", True)),
        )

    def provision(self) -> EngineState:
        self.checkpoints_dir.mkdir(parents=True, exist_ok=True)
        if not self.baseline_path.exists():
            connection = self._connect(self.baseline_path)
            connection.close()
            self.baseline_path.chmod(0o444)
        self._copy_database(self.baseline_path, self.db_path)
        return self.status()

    def checkpoint(self, name: str) -> CheckpointRef:
        self._validate_checkpoint_name(name)
        if not self.db_path.exists():
            raise RuntimeError("DuckDB environment is not provisioned")
        target = self.checkpoints_dir / f"{name}.duckdb"
        self._flush()
        self._copy_database(self.db_path, target)
        return CheckpointRef(name=name, path=target, created_at=datetime.now(UTC))

    def restore(self, name: str) -> EngineState:
        self._validate_checkpoint_name(name)
        source = self.checkpoints_dir / f"{name}.duckdb"
        if not source.exists():
            raise FileNotFoundError(f"Checkpoint not found: {name}")
        self._copy_database(source, self.db_path)
        return self.status()

    def reset(self) -> EngineState:
        if not self.baseline_path.exists():
            raise RuntimeError("DuckDB baseline is not provisioned")
        self._copy_database(self.baseline_path, self.db_path)
        return self.status()

    def teardown(self) -> None:
        if self.root.exists():
            shutil.rmtree(self.root)

    def plan_provision(self) -> list[str]:
        return [
            f"create DuckDB state directory {self.root}",
            f"create immutable baseline database at {self.baseline_path}",
            f"copy baseline database to active database at {self.db_path}",
            "apply hardened DuckDB settings "
            f"memoryMb={self.memory_mb} threads={self.threads} hardened={self.hardened}",
        ]

    def plan_teardown(self) -> list[str]:
        return [f"remove DuckDB state directory {self.root}"]

    def plan_orphan_sweep(self, prefix: str, max_age_minutes: int) -> list[str]:
        return [
            f"remove entries under {self.state_dir} matching prefix {prefix} "
            f"older than {max_age_minutes} minutes"
        ]

    def execute_readonly(self, sql: str) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            raise RuntimeError("DuckDB environment is not provisioned")
        validate_readonly_sql(sql)
        connection = self._connect(self.db_path, read_only=True)
        try:
            result = connection.execute(sql)
            columns = [column[0] for column in result.description or []]
            return [dict(zip(columns, row, strict=True)) for row in result.fetchall()]
        finally:
            connection.close()

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        if not prefix or not self.state_dir.exists():
            return []
        cutoff = datetime.now(UTC).timestamp() - max_age_minutes * 60
        removed: list[str] = []
        for path in self.state_dir.iterdir():
            if not path.name.startswith(prefix) or path == self.root:
                continue
            if path.stat().st_mtime > cutoff:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed.append(str(path))
        return removed

    def status(self) -> EngineState:
        return EngineState(
            engine="duckdb",
            mode="hermetic",
            ready=self.db_path.exists(),
            location=str(self.db_path),
            metadata={
                "memoryMb": self.memory_mb,
                "threads": self.threads,
                "hardened": self.hardened,
                "baseline": str(self.baseline_path),
            },
        )

    def _connect(self, path: Path, *, read_only: bool = False) -> duckdb.DuckDBPyConnection:
        connection = duckdb.connect(str(path), read_only=read_only)
        connection.execute(f"SET memory_limit = '{self.memory_mb}MB'")
        connection.execute(f"SET threads = {self.threads}")
        if self.hardened:
            connection.execute("SET enable_external_access = false")
            connection.execute("SET autoload_known_extensions = false")
            connection.execute("SET autoinstall_known_extensions = false")
            connection.execute("SET lock_configuration = true")
        return connection

    def _flush(self) -> None:
        connection = self._connect(self.db_path)
        try:
            connection.execute("CHECKPOINT")
        finally:
            connection.close()

    @staticmethod
    def _copy_database(source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o600)

    @staticmethod
    def _validate_checkpoint_name(name: str) -> None:
        if not CHECKPOINT_NAME.fullmatch(name):
            raise ValueError(f"Invalid checkpoint name: {name!r}")
