"""Orchestrator, storage, and HTTP replay shim contracts."""

from abc import ABC, abstractmethod
from pathlib import Path


class OrchestratorShim(ABC):
    @property
    @abstractmethod
    def kind(self) -> str:
        """Orchestrator implementation name."""

    @abstractmethod
    def prepare(self, state_dir: Path) -> None:
        """Create local metadata state required by the shim."""

    @abstractmethod
    def env_vars(self) -> dict[str, str]:
        """Environment variables injected into workload processes."""

    @abstractmethod
    def teardown(self) -> None:
        """Remove shim-owned runtime state."""


class StorageShim(ABC):
    @abstractmethod
    def prepare(self, state_dir: Path) -> None:
        """Prepare local bucket mappings."""

    @abstractmethod
    def env_vars(self) -> dict[str, str]:
        """Environment variables injected into workload processes."""

    @abstractmethod
    def teardown(self) -> None:
        """Remove storage-shim state."""


class HttpReplayShim(ABC):
    @abstractmethod
    def prepare(self, state_dir: Path) -> None:
        """Prepare cassette playback or recording state."""

    @abstractmethod
    def env_vars(self) -> dict[str, str]:
        """Environment variables injected into workload processes."""

    @abstractmethod
    def teardown(self) -> None:
        """Remove HTTP replay state."""
