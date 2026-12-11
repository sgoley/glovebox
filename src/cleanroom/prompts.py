"""Built-in and manifest-configured system prompt resolution."""

from __future__ import annotations

import re
from importlib.resources import files
from pathlib import Path

from cleanroom.manifest import CleanRoomManifest, PromptConfig

BUILTIN_PROMPTS = {
    "builtin://director": "director.md",
    "builtin://worker": "worker.md",
    "builtin://worker-retriever": "worker_retriever.md",
    "builtin://worker-writer": "worker_writer.md",
    "builtin://worker-verifier": "worker_verifier.md",
}

_ROLE_DEFAULTS = {
    "director": "builtin://director",
    "retriever": "builtin://worker-retriever",
    "writer": "builtin://worker-writer",
    "verifier": "builtin://worker-verifier",
}
_PLACEHOLDER = re.compile(r"\{\{([^{}]+)\}\}")


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(f"Prompt file is not readable: {path}") from exc


def _candidate_paths(name: str, manifest_dir: Path | None) -> list[Path]:
    relative = Path(name)
    candidates: list[Path] = []
    if relative.is_absolute():
        candidates.append(relative)
    else:
        prompt_name = str(relative).removeprefix("prompts/")
        if manifest_dir is None:
            candidates.append(relative)
        else:
            candidates.append(manifest_dir / relative)
            candidates.extend(
                parent / "prompts" / prompt_name
                for parent in (manifest_dir, *manifest_dir.parents)
            )
        module_root = Path(__file__).resolve()
        repo_root = module_root.parents[2]
        candidates.extend(
            [
                repo_root / "prompts" / prompt_name,
                module_root.parent / "prompt_templates" / prompt_name,
            ]
        )
    return candidates


def _load_base(base: str, manifest_dir: Path | None) -> str:
    if base in BUILTIN_PROMPTS:
        name = BUILTIN_PROMPTS[base]
        packaged = files("cleanroom").joinpath("prompt_templates").joinpath(name)
        if packaged.is_file():
            return packaged.read_text(encoding="utf-8").strip()
        for candidate in reversed(_candidate_paths(name, manifest_dir)):
            if candidate.is_file():
                return _read_text(candidate)
        raise ValueError(f"Built-in prompt is not available: {base}")

    for candidate in _candidate_paths(base, manifest_dir):
        if candidate.is_file():
            return _read_text(candidate)
    raise ValueError(f"Prompt base is not readable or unknown: {base}")


def _load_optional_path(path_value: str | None, manifest_dir: Path | None) -> str | None:
    if path_value is None:
        return None
    path = Path(path_value)
    if not path.is_absolute() and manifest_dir is not None:
        path = manifest_dir / path
    return _read_text(path)


def _join(parts: list[str | None]) -> str:
    return "\n\n".join(part.strip() for part in parts if part and part.strip())


def _render(template: str, variables: dict[str, str]) -> str:
    return _PLACEHOLDER.sub(
        lambda match: variables.get(match.group(1).strip(), match.group(0)), template
    )


def _role_config(
    manifest: CleanRoomManifest, role: str
) -> tuple[PromptConfig | None, list[str], list[str], str, list[str], str]:
    agents = manifest.agents
    if role == "director":
        director = agents.director if agents else None
        return (
            director.prompt if director else None,
            director.allowed_tools if director else [],
            director.writable_paths if director else [],
            "director",
            director.operations if director else [],
            "director",
        )
    if not role.startswith("worker:") or not (worker_name := role.removeprefix("worker:")):
        raise ValueError(f"Unknown agent role: {role}")
    worker = agents.workers.get(worker_name) if agents else None
    if worker is None:
        raise ValueError(f"Unknown worker role: {worker_name}")
    return (
        worker.prompt,
        worker.allowed_tools,
        worker.writable_paths,
        worker_name,
        worker.operations,
        f"worker:{worker_name}",
    )


def _worker_roster(manifest: CleanRoomManifest) -> str:
    agents = manifest.agents
    if not agents or not agents.workers:
        return "none"
    entries = []
    for name, worker in agents.workers.items():
        entries.append(f"{name}: {'/'.join(worker.operations)}")
    return "; ".join(entries)


def resolve_role_prompt(
    manifest: CleanRoomManifest,
    role: str,
    manifest_dir: Path | None = None,
    profile_name: str | None = None,
    extra_vars: dict[str, str] | None = None,
) -> str:
    """Resolve and interpolate the effective prompt for ``director`` or ``worker:<name>``."""
    prompt, allowed_tools, writable_paths, role_name, operations, canonical_role = _role_config(
        manifest, role
    )
    worker_name = role_name if canonical_role.startswith("worker:") else role_name
    default_base = _ROLE_DEFAULTS.get(worker_name, "builtin://worker")
    base_uri = prompt.base if prompt and prompt.base else default_base

    path_text = _load_optional_path(prompt.path if prompt else None, manifest_dir)
    inline_text = prompt.inline if prompt else None
    mode = prompt.mode if prompt else "append"
    if mode == "replace":
        if not path_text and not inline_text:
            raise ValueError("Prompt mode 'replace' requires path or inline content")
        text = _join([path_text, inline_text])
    else:
        text = _join([_load_base(base_uri, manifest_dir), path_text, inline_text])

    selected_profile = profile_name or manifest.default_profile or next(iter(manifest.profiles), "")
    time_config = manifest.time
    runtime_vars = {
        "sandbox_name": manifest.name,
        "profile_name": selected_profile,
        "as_of": (
            time_config.as_of.isoformat().replace("+00:00", "Z")
            if time_config and time_config.as_of
            else "unset"
        ),
        "timezone": time_config.timezone if time_config else "UTC",
        "allowed_tools": ", ".join(allowed_tools) if allowed_tools else "none",
        "writable_paths": ", ".join(writable_paths) if writable_paths else "[]",
        "worker_roster": _worker_roster(manifest),
        "role_name": canonical_role,
        "operations": ", ".join(operations) if operations else "none",
    }
    variables = {
        **runtime_vars,
        **(prompt.variables if prompt else {}),
        **(extra_vars or {}),
    }
    return _render(text, variables)
