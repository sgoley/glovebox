"""Minimal Dagster orchestrator shim skeleton."""

from pathlib import Path

from cleanroom.protocols.shim import OrchestratorShim


class DagsterShim(OrchestratorShim):
    kind = "dagster"

    def __init__(self, config: dict | None = None) -> None:
        self.config = config or {}
        self.home: Path | None = None

    def prepare(self, state_dir: Path) -> None:
        self.home = state_dir / "dagster"
        self.home.mkdir(parents=True, exist_ok=True)

    def env_vars(self) -> dict[str, str]:
        return {"DAGSTER_HOME": str(self.home) if self.home else ""}

    def run_job(self, *_args: object, **_kwargs: object) -> None:
        raise NotImplementedError("Dagster job execution is an adapter extension point")

    def teardown(self) -> None:
        self.home = None
