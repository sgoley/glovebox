"""Deterministic PII-safe fixture seeder writing immutable Parquet snapshots."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import re
import secrets
import tempfile
import uuid
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from glovebox.collectors import build_snapshot_attestation, write_snapshot_attestation
from glovebox.manifest import UpstreamSnapshot
from glovebox.protocols.engine import EngineAdapter
from glovebox.protocols.seeder import DataSeeder, PiiTransform, Sanitizer, SeedReport
from glovebox.protocols.snapshot import SnapshotArtifact

_VALID_TABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_VALID_FAKE_KINDS = frozenset({"email", "phone", "name", "ssn", "text", "uuid"})
_FIRST_NAMES = (
    "Ada",
    "Alan",
    "Grace",
    "Lin",
    "Maya",
    "Noah",
    "Sam",
    "Zoe",
    "Clara",
    "David",
    "Elena",
    "Felix",
    "Hana",
    "Ivan",
    "Jules",
    "Kira",
)
_LAST_NAMES = (
    "Lovelace",
    "Turing",
    "Hopper",
    "Noether",
    "Euler",
    "Gauss",
    "Curie",
    "Darwin",
    "Babbage",
    "Ramanujan",
    "Meitner",
    "Franklin",
    "Shannon",
    "Backus",
    "Dijkstra",
    "Knuth",
)


@dataclass(frozen=True)
class PiiColumnRule:
    """Declarative column-level PII transformation rule."""

    table: str
    column: str
    transform: PiiTransform
    params: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.transform, PiiTransform):
            object.__setattr__(self, "transform", PiiTransform(self.transform))


@dataclass(frozen=True)
class ForeignKeyRelation:
    """Directed foreign-key relationship from child table to parent table."""

    child_table: str
    child_column: str
    parent_table: str
    parent_column: str


class DeterministicSanitizer(Sanitizer):
    """HMAC-SHA256-backed deterministic PII sanitizer preserving join keys."""

    def __init__(self, salt: str | None = None, *, salt_env: str | None = None) -> None:
        if salt is not None:
            if not salt:
                raise ValueError("salt must not be empty")
            self._salt = salt
        elif salt_env and os.environ.get(salt_env):
            self._salt = os.environ[salt_env]
        else:
            # Per-run ephemeral cryptographic salt when no explicit salt is configured.
            self._salt = secrets.token_hex(32)

    def _hmac_bytes(self, purpose: str, domain: str, value: Any) -> bytes:
        message = f"{purpose}:{domain}\x00{value}".encode()
        return hmac.new(self._salt.encode(), message, hashlib.sha256).digest()

    def transform(
        self,
        value: Any,
        action: PiiTransform | str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Transform one value according to a declarative PII rule."""
        resolved_action = action if isinstance(action, PiiTransform) else PiiTransform(action)
        opts = params or {}

        if value is None:
            return None

        if resolved_action == PiiTransform.PASS:
            return value

        if resolved_action == PiiTransform.REDACT:
            return opts.get("replacement", "[REDACTED]")

        if resolved_action == PiiTransform.DROP:
            return None

        domain = str(opts.get("domain", ""))

        if resolved_action == PiiTransform.SALTED_HASH:
            length = int(opts.get("length", 16))
            if length < 1 or length > 64:
                raise ValueError("SALTED_HASH length must be between 1 and 64")
            digest = self._hmac_bytes("hash", domain, value)
            return digest.hex()[:length]

        if resolved_action == PiiTransform.FORMAT_PRESERVING_FAKE:
            kind = str(opts.get("kind", "text")).lower()
            if kind not in _VALID_FAKE_KINDS:
                raise ValueError(
                    f"Unsupported fake kind {kind!r}; expected one of {sorted(_VALID_FAKE_KINDS)}"
                )
            digest = self._hmac_bytes(f"fake:{kind}", domain, value)
            hex_digest = digest.hex()
            if kind == "email":
                return f"user_{hex_digest[:12]}@example.test"
            if kind == "phone":
                exchange = int.from_bytes(digest[:2], "big") % 100
                line = int.from_bytes(digest[2:4], "big") % 10000
                return f"555-01{exchange:02d}-{line:04d}"
            if kind == "name":
                first = _FIRST_NAMES[digest[0] % len(_FIRST_NAMES)]
                last = _LAST_NAMES[digest[1] % len(_LAST_NAMES)]
                return f"{first} {last}"
            if kind == "ssn":
                group = (int.from_bytes(digest[:2], "big") % 90) + 10
                serial = int.from_bytes(digest[2:4], "big") % 10000
                return f"000-{group:02d}-{serial:04d}"
            if kind == "uuid":
                return str(uuid.UUID(bytes=digest[:16], version=4))
            return f"synth_{hex_digest[:12]}"

        if resolved_action == PiiTransform.DATE_SHIFT:
            max_days = abs(int(opts.get("max_days", 30)))
            if max_days == 0:
                shift_days = 0
            else:
                entity_key = opts.get("entity_key")
                seed_material = entity_key if entity_key is not None else value
                digest = self._hmac_bytes("date_shift", domain, seed_material)
                span = (2 * max_days) + 1
                shift_days = (int.from_bytes(digest[:8], "big") % span) - max_days
            return _shift_temporal(value, shift_days)

        raise ValueError(f"Unsupported PII transform: {resolved_action!r}")


def _shift_temporal(value: Any, shift_days: int) -> Any:
    delta = timedelta(days=shift_days)
    if isinstance(value, datetime):
        return value + delta
    if isinstance(value, date):
        return value + delta
    if isinstance(value, str):
        text = value.strip()
        if "T" in text or " " in text or ":" in text:
            had_z = text.endswith("Z")
            normalized = f"{text[:-1]}+00:00" if had_z else text
            parsed_dt = datetime.fromisoformat(normalized)
            shifted_dt = parsed_dt + delta
            result = shifted_dt.isoformat()
            if had_z and result.endswith("+00:00"):
                return f"{result[:-6]}Z"
            return result
        parsed_date = date.fromisoformat(text)
        return (parsed_date + delta).isoformat()
    raise TypeError(f"DATE_SHIFT does not support value of type {type(value).__name__}")


def _quote_identifier(name: str) -> str:
    if not _VALID_TABLE_NAME.fullmatch(name):
        raise ValueError(f"Unsafe SQL identifier: {name!r}")
    return ".".join(f'"{part}"' for part in name.split("."))


def _quote_column(name: str) -> str:
    if '"' in name or "\x00" in name or not name:
        raise ValueError(f"Unsafe SQL column name: {name!r}")
    return f'"{name}"'


def _topological_table_order(
    tables: Sequence[str], foreign_keys: Sequence[ForeignKeyRelation]
) -> list[str]:
    ordered = list(dict.fromkeys(tables))
    table_set = set(ordered)
    index_map = {name: idx for idx, name in enumerate(ordered)}
    indegree: dict[str, int] = {name: 0 for name in ordered}
    children: dict[str, list[str]] = {name: [] for name in ordered}

    seen_edges: set[tuple[str, str]] = set()
    for fk in foreign_keys:
        if (
            fk.parent_table in table_set
            and fk.child_table in table_set
            and fk.parent_table != fk.child_table
        ):
            edge = (fk.parent_table, fk.child_table)
            if edge not in seen_edges:
                seen_edges.add(edge)
                children[fk.parent_table].append(fk.child_table)
                indegree[fk.child_table] += 1

    ready = deque(
        sorted((name for name, deg in indegree.items() if deg == 0), key=index_map.__getitem__)
    )
    result: list[str] = []
    while ready:
        current = ready.popleft()
        result.append(current)
        newly_ready: list[str] = []
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                newly_ready.append(child)
        for item in sorted(newly_ready, key=index_map.__getitem__):
            ready.append(item)

    if len(result) != len(ordered):
        raise ValueError("Cyclic foreign key dependencies detected among tables")
    return result


def _infer_duckdb_type(values: Sequence[Any], fallback: str = "VARCHAR") -> str:
    non_null = [value for value in values if value is not None]
    if not non_null:
        return fallback
    types = set()
    for item in non_null:
        if isinstance(item, bool):
            types.add("BOOLEAN")
        elif isinstance(item, int):
            types.add("BIGINT")
        elif isinstance(item, float):
            types.add("DOUBLE")
        elif isinstance(item, datetime):
            types.add("TIMESTAMPTZ" if item.tzinfo is not None else "TIMESTAMP")
        elif isinstance(item, date):
            types.add("DATE")
        elif isinstance(item, (bytes, bytearray, memoryview)):
            types.add("BLOB")
        elif isinstance(item, str):
            types.add("VARCHAR")
        else:
            types.add("VARCHAR")
    if len(types) == 1:
        return next(iter(types))
    if types == {"BIGINT", "DOUBLE"}:
        return "DOUBLE"
    if types == {"TIMESTAMP", "TIMESTAMPTZ"}:
        return "TIMESTAMPTZ"
    return "VARCHAR"


def _coerce_for_duckdb(value: Any, duckdb_type: str) -> Any:
    if value is None:
        return None
    if duckdb_type == "VARCHAR" and not isinstance(value, str):
        return str(value)
    if duckdb_type == "BLOB" and isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    return value


def _write_parquet_readonly(
    target_path: Path,
    columns: list[str],
    column_types: dict[str, str],
    rows: list[dict[str, Any]],
) -> tuple[Path, str, int]:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        dir=target_path.parent, prefix=f".{target_path.name}.", suffix=".parquet.tmp"
    )
    os.close(fd)
    # Remove empty placeholder so DuckDB COPY TO can create a fresh parquet file.
    with contextlib.suppress(FileNotFoundError):
        os.unlink(temp_name)

    conn = duckdb.connect(":memory:")
    try:
        col_defs = ", ".join(
            f"{_quote_column(col)} {column_types.get(col, 'VARCHAR')}" for col in columns
        )
        conn.execute(f"CREATE TABLE _fixture_out ({col_defs})")
        if rows:
            placeholders = ", ".join("?" for _ in columns)
            col_list = ", ".join(_quote_column(col) for col in columns)
            insert_sql = f"INSERT INTO _fixture_out ({col_list}) VALUES ({placeholders})"
            tuples = [
                tuple(
                    _coerce_for_duckdb(row.get(col), column_types.get(col, "VARCHAR"))
                    for col in columns
                )
                for row in rows
            ]
            conn.executemany(insert_sql, tuples)
        escaped_tmp = temp_name.replace("'", "''")
        conn.execute(f"COPY _fixture_out TO '{escaped_tmp}' (FORMAT PARQUET)")
    finally:
        conn.close()

    try:
        payload = Path(temp_name).read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        os.chmod(temp_name, 0o444)
        os.replace(temp_name, target_path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp_name)
        raise

    return target_path, digest, len(payload)


class FixtureSeeder(DataSeeder):
    """Materialize deterministic, PII-safe, read-only Parquet fixture snapshots."""

    def __init__(
        self,
        *,
        output_dir: Path | str,
        tables: Sequence[str],
        source_duckdb: Path | str | None = None,
        source_dir: Path | str | None = None,
        table_fetcher: Callable[[str, int | None], list[dict[str, Any]]] | None = None,
        pii_rules: Sequence[PiiColumnRule] = (),
        foreign_keys: Sequence[ForeignKeyRelation] = (),
        sample_rows: int | None = 1000,
        sanitizer: DeterministicSanitizer | None = None,
        emit_attestation: bool = True,
        max_staleness_seconds: int | None = None,
        snapshot_id: str = "seeded-fixtures",
        source_name: str = "custom",
    ) -> None:
        sources_provided = sum(
            source is not None for source in (source_duckdb, source_dir, table_fetcher)
        )
        if sources_provided != 1:
            raise ValueError(
                "FixtureSeeder requires exactly one of source_duckdb, source_dir, or table_fetcher"
            )
        if sample_rows is not None and sample_rows < 0:
            raise ValueError("sample_rows must be non-negative")
        if not tables:
            raise ValueError("FixtureSeeder requires at least one table")
        for table in tables:
            _quote_identifier(table)

        self.source_duckdb = Path(source_duckdb) if source_duckdb is not None else None
        self.source_dir = Path(source_dir) if source_dir is not None else None
        self.table_fetcher = table_fetcher
        self.output_dir = Path(output_dir)
        self.tables = list(dict.fromkeys(tables))
        self.pii_rules = list(pii_rules)
        self.foreign_keys = list(foreign_keys)
        self.sample_rows = sample_rows
        self.sanitizer = sanitizer or DeterministicSanitizer()
        self.emit_attestation = emit_attestation
        self.max_staleness_seconds = max_staleness_seconds
        self.snapshot_id = snapshot_id
        self.source_name = source_name

    def _rules_for_table(self, table: str) -> dict[str, PiiColumnRule]:
        return {rule.column: rule for rule in self.pii_rules if rule.table == table}

    def _read_table(
        self,
        table: str,
        *,
        limit: int | None,
    ) -> tuple[list[dict[str, Any]], list[str], dict[str, str]]:
        if self.table_fetcher is not None:
            rows = [dict(row) for row in self.table_fetcher(table, limit)]
            if limit is not None:
                rows = rows[:limit]
            columns: list[str] = []
            seen: set[str] = set()
            for row in rows:
                for key in row:
                    if key not in seen:
                        seen.add(key)
                        columns.append(key)
            col_types = {
                col: _infer_duckdb_type([row.get(col) for row in rows]) for col in columns
            }
            return rows, columns, col_types

        if self.source_duckdb is not None:
            if not self.source_duckdb.is_file():
                raise FileNotFoundError(f"Source DuckDB database not found: {self.source_duckdb}")
            conn = duckdb.connect(str(self.source_duckdb), read_only=True)
            try:
                quoted = _quote_identifier(table)
                describe = conn.execute(f"DESCRIBE {quoted}").fetchall()
                columns = [str(row[0]) for row in describe]
                col_types = {str(row[0]): str(row[1]) for row in describe}
                sql = f"SELECT * FROM {quoted}"
                if limit is not None:
                    sql += f" LIMIT {int(limit)}"
                cursor = conn.execute(sql)
                raw_rows = cursor.fetchall()
                rows = [dict(zip(columns, r, strict=True)) for r in raw_rows]
                return rows, columns, col_types
            finally:
                conn.close()

        assert self.source_dir is not None
        parquet_path = self.source_dir / f"{table}.parquet"
        csv_path = self.source_dir / f"{table}.csv"
        if parquet_path.is_file():
            escaped = str(parquet_path).replace("'", "''")
            relation_sql = f"read_parquet('{escaped}')"
        elif csv_path.is_file():
            escaped = str(csv_path).replace("'", "''")
            relation_sql = f"read_csv_auto('{escaped}')"
        else:
            raise FileNotFoundError(
                f"No {table}.parquet or {table}.csv found in {self.source_dir}"
            )

        conn = duckdb.connect(":memory:")
        try:
            describe = conn.execute(f"DESCRIBE SELECT * FROM {relation_sql}").fetchall()
            columns = [str(row[0]) for row in describe]
            col_types = {str(row[0]): str(row[1]) for row in describe}
            sql = f"SELECT * FROM {relation_sql}"
            if limit is not None:
                sql += f" LIMIT {int(limit)}"
            raw_rows = conn.execute(sql).fetchall()
            rows = [dict(zip(columns, r, strict=True)) for r in raw_rows]
            return rows, columns, col_types
        finally:
            conn.close()

    def seed_to_directory(self) -> SeedReport:
        """Sample, filter FKs, sanitize PII, and write read-only Parquet files."""
        ordered_tables = _topological_table_order(self.tables, self.foreign_keys)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Tracks original (pre-sanitization) key values present in each sampled parent table.
        parent_key_sets: dict[tuple[str, str], set[Any]] = {}
        table_files: dict[str, str] = {}
        table_row_counts: dict[str, int] = {}
        sanitized_fields: list[str] = []
        dropped_columns: list[str] = []
        artifacts: list[SnapshotArtifact] = []
        total_rows = 0
        now = datetime.now(UTC)

        for table in ordered_tables:
            active_fks = [
                fk
                for fk in self.foreign_keys
                if fk.child_table == table
                and (fk.parent_table, fk.parent_column) in parent_key_sets
            ]
            # When parent FK filtering is needed for DuckDB/file sources, fetch full rows first
            # so sample_rows applies after filtering to valid parent keys.
            fetch_limit = None if (active_fks and self.table_fetcher is None) else self.sample_rows
            rows, columns, source_col_types = self._read_table(table, limit=fetch_limit)

            if active_fks:
                filtered: list[dict[str, Any]] = []
                for row in rows:
                    matches_all = True
                    for fk in active_fks:
                        val = row.get(fk.child_column)
                        allowed_keys = parent_key_sets[(fk.parent_table, fk.parent_column)]
                        if val is not None and val not in allowed_keys:
                            matches_all = False
                            break
                    if matches_all:
                        filtered.append(row)
                rows = filtered
                if self.sample_rows is not None:
                    rows = rows[: self.sample_rows]

            # Record surviving original parent keys referenced by downstream child tables.
            for fk in self.foreign_keys:
                if fk.parent_table == table:
                    parent_key_sets[(table, fk.parent_column)] = {
                        row.get(fk.parent_column)
                        for row in rows
                        if row.get(fk.parent_column) is not None
                    }

            rules = self._rules_for_table(table)
            kept_columns: list[str] = []
            for col in columns:
                rule = rules.get(col)
                if rule is not None and rule.transform == PiiTransform.DROP:
                    dropped_columns.append(f"{table}.{col}")
                    sanitized_fields.append(f"{table}.{col}")
                    continue
                kept_columns.append(col)
                if rule is not None and rule.transform != PiiTransform.PASS:
                    sanitized_fields.append(f"{table}.{col}")

            sanitized_rows: list[dict[str, Any]] = []
            for row in rows:
                out_row: dict[str, Any] = {}
                for col in kept_columns:
                    val = row.get(col)
                    rule = rules.get(col)
                    if rule is not None:
                        val = self.sanitizer.transform(val, rule.transform, rule.params)
                    out_row[col] = val
                sanitized_rows.append(out_row)

            out_col_types: dict[str, str] = {}
            for col in kept_columns:
                rule = rules.get(col)
                if rule is not None and rule.transform in {
                    PiiTransform.REDACT,
                    PiiTransform.SALTED_HASH,
                    PiiTransform.FORMAT_PRESERVING_FAKE,
                }:
                    out_col_types[col] = "VARCHAR"
                elif sanitized_rows:
                    out_col_types[col] = _infer_duckdb_type(
                        [row.get(col) for row in sanitized_rows],
                        fallback=source_col_types.get(col, "VARCHAR"),
                    )
                else:
                    out_col_types[col] = source_col_types.get(col, "VARCHAR")

            if not kept_columns:
                # DuckDB cannot create a 0-column table; preserve empty marker if all dropped.
                kept_columns = ["_empty"]
                out_col_types["_empty"] = "BOOLEAN"

            target_path = self.output_dir / f"{table}.parquet"
            written_path, sha256_hex, size_bytes = _write_parquet_readonly(
                target_path, kept_columns, out_col_types, sanitized_rows
            )
            table_files[table] = str(written_path)
            table_row_counts[table] = len(sanitized_rows)
            total_rows += len(sanitized_rows)
            artifacts.append(
                SnapshotArtifact(
                    snapshot_id=self.snapshot_id,
                    source=self.source_name,
                    path=written_path,
                    collected_at=now,
                    metadata={"sha256": sha256_hex, "size_bytes": size_bytes},
                )
            )

        attestation_path: Path | None = None
        attestation_payload: dict[str, Any] | None = None
        if self.emit_attestation:
            snapshot = UpstreamSnapshot(
                id=self.snapshot_id,
                source=self.source_name,  # type: ignore[arg-type]
                mount_path=str(self.output_dir),
                max_staleness_seconds=self.max_staleness_seconds,
            )
            attestation_payload = build_snapshot_attestation(
                snapshot,
                artifacts,
                collected_at=now,
                max_staleness_seconds=self.max_staleness_seconds,
            )
            attestation_path = write_snapshot_attestation(self.output_dir, attestation_payload)

        details: dict[str, Any] = {
            "output_dir": str(self.output_dir),
            "files": table_files,
            "table_row_counts": table_row_counts,
            "dropped_columns": dropped_columns,
            "attestation_path": str(attestation_path) if attestation_path else None,
            "attestation": attestation_payload,
        }
        return SeedReport(
            strategy="deterministic_pii_parquet",
            tables=ordered_tables,
            rows_loaded=total_rows,
            sanitized_fields=sanitized_fields,
            immutable_snapshot=True,
            details=details,
        )

    def seed(self, engine: EngineAdapter | None = None) -> SeedReport:
        """Materialize sanitized fixture data before user or agent code runs."""
        report = self.seed_to_directory()
        if engine is not None:
            details = dict(report.details)
            details["engine_status"] = engine.status().engine
            return SeedReport(
                strategy=report.strategy,
                tables=report.tables,
                rows_loaded=report.rows_loaded,
                sanitized_fields=report.sanitized_fields,
                immutable_snapshot=report.immutable_snapshot,
                details=details,
            )
        return report


__all__ = [
    "DeterministicSanitizer",
    "FixtureSeeder",
    "ForeignKeyRelation",
    "PiiColumnRule",
]
