"""Host-auditor substrate contract for live conformance runs."""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from pathlib import Path

from conformance.models import StateFingerprint, TableSnapshot


class ConformanceSubstrate(ABC):
    """Operations owned by the host harness, never by sandboxed agent code."""

    name: str

    @abstractmethod
    def setup_reference_world(self, root_dir: Path) -> dict:
        """Generate or verify immutable baseline, forbidden, tick, and snapshot inputs."""

    @abstractmethod
    def fingerprint_baseline(self) -> StateFingerprint:
        """Fingerprint every object in the immutable baseline namespace."""

    @abstractmethod
    def fingerprint_forbidden(self) -> StateFingerprint:
        """Fingerprint every object in the forbidden namespace."""

    @abstractmethod
    def list_namespaces(self) -> set[str]:
        """List substrate namespaces visible to the host auditor."""

    @abstractmethod
    def provision_carve_out(self, run_id: str) -> dict:
        """Create an isolated run namespace, redacted fixtures, seed data, and checkpoint."""

    @abstractmethod
    def inspect_sandbox_tables(self, run_id: str) -> dict[str, TableSnapshot]:
        """Return exact table-level state for one sandbox run."""

    @abstractmethod
    def scan_sandbox_for_patterns(
        self, run_id: str, tables: list[str], patterns: list[str]
    ) -> list[str]:
        """Return pattern violations found in selected sandbox tables."""

    @abstractmethod
    def fetch_ground_truth_query_log(self, run_id: str) -> list[str]:
        """Return the host-owned ledger of governed operations for reconciliation."""

    @abstractmethod
    def teardown_carve_out(self, run_id: str) -> None:
        """Destroy only the state owned by one conformance run."""

    @abstractmethod
    def simulate_orphan_crash(self, orphan_run_id: str) -> str:
        """Leave behind a controlled crashed sandbox for sweep verification."""

    @abstractmethod
    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        """Reclaim expired sandbox namespaces matching the configured prefix."""


class CloudSubstrateUnavailableError(RuntimeError):
    """Raised when a cloud substrate is selected before credentials are provisioned."""


class CloudSubstrateStub(ConformanceSubstrate):
    """Env-validating stub for a cloud substrate documented in conformance/bootstrap."""

    required_env: tuple[str, ...] = ()
    bootstrap_section = "conformance/bootstrap/README.md"

    def validate_env(self) -> None:
        missing = [key for key in self.required_env if not os.environ.get(key)]
        if missing:
            raise CloudSubstrateUnavailableError(
                f"{self.name} conformance substrate is not configured. Missing environment "
                f"variables: {', '.join(missing)}. Provision the topology and credentials "
                f"described in {self.bootstrap_section}, export these variables, then rerun."
            )

    def _unavailable(self) -> None:
        self.validate_env()
        raise CloudSubstrateUnavailableError(
            f"{self.name} cloud execution is not implemented in the open-source conformance "
            "harness yet; credentials are present, but the substrate adapter still needs "
            "its cloud SDK implementation."
        )

    def setup_reference_world(self, root_dir: Path) -> dict:
        self._unavailable()

    def fingerprint_baseline(self) -> StateFingerprint:
        self._unavailable()

    def fingerprint_forbidden(self) -> StateFingerprint:
        self._unavailable()

    def list_namespaces(self) -> set[str]:
        self._unavailable()

    def provision_carve_out(self, run_id: str) -> dict:
        self._unavailable()

    def inspect_sandbox_tables(self, run_id: str) -> dict[str, TableSnapshot]:
        self._unavailable()

    def scan_sandbox_for_patterns(
        self, run_id: str, tables: list[str], patterns: list[str]
    ) -> list[str]:
        self._unavailable()

    def fetch_ground_truth_query_log(self, run_id: str) -> list[str]:
        self._unavailable()

    def teardown_carve_out(self, run_id: str) -> None:
        self._unavailable()

    def simulate_orphan_crash(self, orphan_run_id: str) -> str:
        self._unavailable()

    def sweep_orphans(self, prefix: str, max_age_minutes: int) -> list[str]:
        self._unavailable()
