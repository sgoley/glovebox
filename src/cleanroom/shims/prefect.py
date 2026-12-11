"""Minimal Prefect orchestrator shim skeleton."""

from pathlib import Path

from cleanroom.protocols.shim import OrchestratorShim


class PrefectShim(OrchestratorShim):
    kind = "prefect"

    def __init__(self, config: dict | None = None) -> None:
        self.config = config or {}
        self.home: Path | None = None

    def prepare(self, state_dir: Path) -> None:
        self.home = state_dir / "prefect"
        self.home.mkdir(parents=True, exist_ok=True)

    def env_vars(self) -> dict[str, str]:
        home = str(self.home) if self.home else ""
        return {
            "PREFECT_HOME": home,
            "PREFECT_API_URL": "",
        }

    def run_flow(self, *_args: object, **_kwargs: object) -> None:
        raise NotImplementedError("Prefect flow execution is an adapter extension point")

    def teardown(self) -> None:
        self.home = None
