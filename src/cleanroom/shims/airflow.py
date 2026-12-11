"""Minimal Airflow orchestrator shim skeleton."""

from pathlib import Path

from cleanroom.protocols.shim import OrchestratorShim


class AirflowShim(OrchestratorShim):
    kind = "airflow"

    def __init__(self, config: dict | None = None) -> None:
        self.config = config or {}
        self.home: Path | None = None

    def prepare(self, state_dir: Path) -> None:
        self.home = state_dir / "airflow"
        self.home.mkdir(parents=True, exist_ok=True)

    def env_vars(self) -> dict[str, str]:
        home = str(self.home) if self.home else ""
        return {
            "AIRFLOW_HOME": home,
            "AIRFLOW__CORE__UNIT_TEST_MODE": "True",
            "AIRFLOW__CORE__LOAD_EXAMPLES": "False",
        }

    def run_task(self, *_args: object, **_kwargs: object) -> None:
        raise NotImplementedError("Airflow task execution is an adapter extension point")

    def teardown(self) -> None:
        self.home = None
