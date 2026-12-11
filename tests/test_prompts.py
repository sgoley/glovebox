from pathlib import Path

import pytest

from cleanroom.manifest import CleanRoomManifest
from cleanroom.prompts import BUILTIN_PROMPTS, resolve_role_prompt


def manifest_data() -> dict:
    return {
        "specVersion": "v1alpha1",
        "name": "prompt-test",
        "defaultProfile": "local",
        "time": {"asOf": "2024-01-01T00:00:00Z", "timezone": "UTC"},
        "profiles": {"local": {"engine": "duckdb", "mode": "hermetic"}},
        "agents": {
            "topology": "dual-layer",
            "director": {
                "model": "frontier-director",
                "allowedTools": ["inspect_upstream_snapshot", "run_tests"],
                "writablePaths": [],
                "prompt": {"base": "builtin://director", "mode": "append"},
            },
            "workers": {
                "retriever": {
                    "model": "fast-worker",
                    "operations": ["retrieve", "read"],
                    "allowedTools": ["inspect_upstream_snapshot"],
                    "writablePaths": [],
                    "prompt": {"base": "builtin://worker-retriever"},
                },
                "writer": {
                    "model": "code-worker",
                    "operations": ["read", "write"],
                    "allowedTools": ["run_transform"],
                    "writablePaths": ["/workspace"],
                    "prompt": {"base": "builtin://worker-writer"},
                },
                "verifier": {
                    "model": "fast-worker",
                    "operations": ["read", "verify"],
                    "allowedTools": ["run_tests"],
                    "writablePaths": [],
                    "prompt": {"base": "builtin://worker-verifier"},
                },
            },
        },
    }


def manifest() -> CleanRoomManifest:
    return CleanRoomManifest.model_validate(manifest_data())


def test_builtin_prompt_uris_are_mapped() -> None:
    assert BUILTIN_PROMPTS == {
        "builtin://director": "director.md",
        "builtin://worker": "worker.md",
        "builtin://worker-retriever": "worker_retriever.md",
        "builtin://worker-writer": "worker_writer.md",
        "builtin://worker-verifier": "worker_verifier.md",
    }


def test_director_builtin_prompt_interpolates_runtime_context() -> None:
    prompt = resolve_role_prompt(manifest(), "director", profile_name="local")
    assert prompt.startswith("# Clean Room Director")
    assert "sandbox `prompt-test`" in prompt
    assert "profile `local`" in prompt
    assert "retriever: retrieve/read" in prompt
    assert "writer: read/write" in prompt
    assert "{{sandbox_name}}" not in prompt


@pytest.mark.parametrize(
    ("role", "heading"),
    [
        ("worker:retriever", "# Clean Room Retriever Worker"),
        ("worker:writer", "# Clean Room Writer Worker"),
        ("worker:verifier", "# Clean Room Verifier Worker"),
    ],
)
def test_worker_builtin_prompts_resolve(role: str, heading: str) -> None:
    prompt = resolve_role_prompt(manifest(), role)
    assert prompt.startswith(heading)
    assert "sandbox `prompt-test`" in prompt


def test_append_mode_combines_base_path_and_inline(tmp_path: Path) -> None:
    override = tmp_path / "extra.md"
    override.write_text("Path instructions.", encoding="utf-8")
    data = manifest_data()
    prompt_config = data["agents"]["director"]["prompt"]
    prompt_config["path"] = str(override)
    prompt_config["inline"] = "Inline instructions."
    resolved = resolve_role_prompt(CleanRoomManifest.model_validate(data), "director")
    assert "# Clean Room Director" in resolved
    assert "\n\nPath instructions.\n\nInline instructions." in resolved


def test_append_mode_resolves_relative_path_from_manifest_dir(tmp_path: Path) -> None:
    override = tmp_path / "extra.md"
    override.write_text("Relative path instructions.", encoding="utf-8")
    data = manifest_data()
    data["agents"]["director"]["prompt"]["path"] = "extra.md"
    resolved = resolve_role_prompt(
        CleanRoomManifest.model_validate(data), "director", manifest_dir=tmp_path
    )
    assert "Relative path instructions." in resolved


def test_replace_mode_uses_path_and_inline_without_base(tmp_path: Path) -> None:
    override = tmp_path / "replacement.md"
    override.write_text("Replacement path.", encoding="utf-8")
    data = manifest_data()
    data["agents"]["director"]["prompt"] = {
        "base": "builtin://director",
        "mode": "replace",
        "path": str(override),
        "inline": "Replacement inline.",
    }
    resolved = resolve_role_prompt(CleanRoomManifest.model_validate(data), "director")
    assert resolved == "Replacement path.\n\nReplacement inline."
    assert "# Clean Room Director" not in resolved


def test_replace_mode_requires_path_or_inline() -> None:
    data = manifest_data()
    data["agents"]["director"]["prompt"] = {"mode": "replace"}
    with pytest.raises(ValueError, match="requires path or inline"):
        resolve_role_prompt(CleanRoomManifest.model_validate(data), "director")


def test_variables_and_extra_vars_interpolate_without_breaking_literal_braces() -> None:
    data = manifest_data()
    data["agents"]["director"]["prompt"] = {
        "mode": "replace",
        "inline": "Hello {{custom}} at {{as_of}}; keep {{unknown}} and JSON {\"a\": 1}.",
        "variables": {"custom": "configured"},
    }
    resolved = resolve_role_prompt(
        CleanRoomManifest.model_validate(data),
        "director",
        extra_vars={"custom": "override"},
    )
    assert resolved == (
        "Hello override at 2024-01-01T00:00:00Z; "
        "keep {{unknown}} and JSON {\"a\": 1}."
    )


def test_unknown_role_and_worker_raise_value_error() -> None:
    instance = manifest()
    with pytest.raises(ValueError, match="Unknown agent role"):
        resolve_role_prompt(instance, "planner")
    with pytest.raises(ValueError, match="Unknown worker role"):
        resolve_role_prompt(instance, "worker:missing")


def test_custom_worker_defaults_to_generic_builtin_prompt() -> None:
    data = manifest_data()
    data["agents"]["workers"]["analyzer"] = {
        "model": "fast-worker",
        "operations": ["read"],
        "allowedTools": ["inspect_upstream_snapshot"],
        "writablePaths": [],
    }
    resolved = resolve_role_prompt(CleanRoomManifest.model_validate(data), "worker:analyzer")
    assert resolved.startswith("# Clean Room Worker")


def test_custom_base_file_resolves_relative_to_manifest_dir(tmp_path: Path) -> None:
    base = tmp_path / "custom_base.md"
    base.write_text("Custom base for {{role_name}}.", encoding="utf-8")
    data = manifest_data()
    data["agents"]["director"]["prompt"] = {"base": "custom_base.md"}
    resolved = resolve_role_prompt(
        CleanRoomManifest.model_validate(data), "director", manifest_dir=tmp_path
    )
    assert resolved == "Custom base for director."


def test_prompts_directory_is_discovered_from_manifest_ancestors(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    manifest_dir = repo / "examples" / "nested"
    prompt_dir = repo / "prompts"
    manifest_dir.mkdir(parents=True)
    prompt_dir.mkdir(parents=True)
    (prompt_dir / "custom.md").write_text("Repo prompt.", encoding="utf-8")
    data = manifest_data()
    data["agents"]["director"]["prompt"] = {"base": "custom.md"}
    resolved = resolve_role_prompt(
        CleanRoomManifest.model_validate(data), "director", manifest_dir=manifest_dir
    )
    assert resolved == "Repo prompt."
