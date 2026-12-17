# Launching sandboxes and agent drivers

`glovebox launch` runs an isolated, credential-free sandbox container with a host-side broker bridge, hardened runtime flags, and structured runtime attestation. On the host side, `glovebox run` pairs that governed tool surface with pluggable LLM drivers across OpenAI, Gemini, LiteLLM, Claude Agent SDK, and custom subprocesses.

## Turnkey launch with `glovebox launch`

Use `glovebox launch` to start a hardened container bound to a manifest profile:

```bash
glovebox launch examples/minimal-duckdb/glovebox.yaml \
  --profile local \
  --workspace . \
  --fixtures ./fixtures \
  --state-dir ./.glovebox/state \
  --dry-run
```

Remove `--dry-run` to execute the container. Pass `--provision` to run adapter provisioning before container startup (and `--no-teardown` to retain sandbox state after exit for debugging). Pass `--host-executor` (outside containers only) to bind live cloud executors to the host broker.

In Python, `SandboxLauncher` and `LaunchConfig` drive the same contract:

```python
from pathlib import Path
from glovebox.launcher import LaunchConfig, SandboxLauncher
from glovebox.manifest import load_manifest

manifest = load_manifest(Path("glovebox.yaml"))
launcher = SandboxLauncher(manifest, broker=broker, adapter=adapter)

result = launcher.launch(
    LaunchConfig(
        image="ghcr.io/sgoley/glovebox:dbt",
        workspace_dir=Path("."),
        fixtures_dir=Path("./fixtures"),
        state_dir=Path("./.glovebox/state"),
        profile_name="local",
    ),
    provision_adapter=True,
)
print(result.run_id, result.exit_code, result.runtime_attestation)
```

`SandboxLauncher.plan(config)` validates the environment and returns the exact container command list without executing it. `SandboxLauncher.launch(...)` returns a `LaunchResult` containing `run_id`, `runtime`, `command`, `exit_code`, `stdout`, `stderr`, `broker_socket_path`, `runtime_attestation`, `audit_chain_root`, `audit_entry_count`, and `teardown_ran`.

## Hardened container defaults

`build_container_command()` applies fail-closed isolation flags by default:

- **Read-only root filesystem:** `--rm --read-only` with a bounded writable `--tmpfs /tmp:rw,noexec,nosuid,size=256m`.
- **No network egress:** `--network none` unless `--allow-network` (`allow_network=True`) is explicitly set.
- **Privilege and resource caps:** `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit 256`, `--memory 2g`, and `--cpus 2` (on `docker` and `podman`).
- **Standard mount layout:** `--workdir /workspace`, `/workspace:rw` (or `:ro` with `--readonly-workspace`), optional `/fixtures:ro`, optional `/state:rw`, and the host broker Unix socket mounted at `/run/glovebox/broker.sock:rw`.
- **Self-test enforcement:** injects `GLOVEBOX_IN_SANDBOX=1`, `GLOVEBOX_SELFTEST=1` (disable with `--no-selftest`), `GLOVEBOX_SELFTEST_CLEAN_HOME=1`, `GLOVEBOX_REQUIRE_NO_NETWORK=1` / `GLOVEBOX_SELFTEST_REQUIRE_NO_NETWORK=1`, `GLOVEBOX_REQUIRE_RO_FIXTURES=1` (when fixtures are mounted), and `GLOVEBOX_BROKER_SOCKET=/run/glovebox/broker.sock`.

Before building the command, `validate_sandbox_env()` rejects malformed keys, null bytes, and any credential environment variable matching `FORBIDDEN_SANDBOX_ENV_EXACT` (such as `AWS_ACCESS_KEY_ID`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `SNOWFLAKE_PRIVATE_KEY`, `DATABRICKS_TOKEN`, `GITHUB_TOKEN`, `GLOVEBOX_SIGNING_KEY`) or `FORBIDDEN_SANDBOX_ENV_PREFIXES` (`AWS_`, `AZURE_`, `SNOWFLAKE_`, `DATABRICKS_`, `OPENAI_`, `ANTHROPIC_`, `GEMINI_`, `GITHUB_`, `GH_`, `SSH_`, and related prefixes).

## Container runtime matrix

`detect_container_runtime()` probes `PATH` in order (`docker`, `podman`, `container`) or selects the runtime requested via `--runtime`:

| Runtime flag | CLI binary | Hardening flags applied | Notes |
| --- | --- | --- | --- |
| `docker` | `docker` | `--read-only`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--network none`, `--tmpfs`, `--pids-limit`, `--memory`, `--cpus` | Default when `docker` is on `PATH`. |
| `podman` | `podman` | Same as `docker` | Rootless Podman compatible. |
| `apple-container` | `container` | `--read-only`, `--network none`, `--tmpfs`, `--memory`, `--cpus` | Native macOS Apple Container runtime; omits Linux `--cap-drop`, `--security-opt`, and `--pids-limit`. |

## Host broker Unix socket bridge

When a `HostBroker` is attached to `SandboxLauncher`, the host starts `HostBrokerBridge` before launching the container and stops it in a `finally` block:

1. `HostBrokerBridge` binds an `AF_UNIX` stream socket (`socketserver.ThreadingUnixStreamServer`) with `0o600` file permissions and `0o700` parent directory permissions. Because macOS and Linux limit Unix socket paths, the path must not exceed `MAX_UNIX_SOCKET_PATH_BYTES` (`103` bytes); auto-created sockets use a short `/tmp/gbx-*/b.sock` path unless `--broker-socket` is provided.
2. Inside the container, `UnixSocketBrokerClient.from_env()` connects to `GLOVEBOX_BROKER_SOCKET` (`/run/glovebox/broker.sock`) and speaks newline-delimited JSON-RPC over `AF_UNIX`.
3. Supported JSON-RPC methods are `health`, `dispatch`, and `list_tools`. Errors preserve typed boundary exceptions (`ToolPolicyViolationError`, `PermissionError`, `BrokerBudgetError`).

```python
from glovebox.launcher import UnixSocketBrokerClient

client = UnixSocketBrokerClient.from_env(timeout=30.0)
status = client.health()
result = client.call_tool(
    "preview_sample",
    {"relation": "orders", "limit": 20},
    actor="worker",
    worker_name="retriever",
)
```

Because credentials live exclusively in the host process behind `HostBroker`, container code only ever accesses the Unix socket and policy-checked tool outputs.

## Multi-provider agent drivers

`glovebox.drivers` provides stdlib HTTP drivers (`urllib.request`) alongside the Claude Agent SDK and subprocess drivers, unified behind `resolve_agent_driver()`:

| `--driver` value | Class | Default endpoint / transport | Default API key env |
| --- | --- | --- | --- |
| `openai` | `OpenAICompatibleDriver` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `litellm` | `OpenAICompatibleDriver` | `http://localhost:4000/v1` | `LITELLM_API_KEY` (optional) |
| `openai-compatible` | `OpenAICompatibleDriver` | `http://localhost:8000/v1` | `OPENAI_API_KEY` (optional) |
| `gemini` | `GeminiDriver` | `https://generativelanguage.googleapis.com/v1beta` | `GEMINI_API_KEY` or `GOOGLE_API_KEY` |
| `claude` | `ClaudeAgentSDKDriver` | `claude-agent-sdk` + `glovebox mcp` stdio | Host SDK auth |
| `subprocess` | `HostSubprocessDriver` | JSON-over-stdio external command | Scrubbed by default |

Run the host-side Director + Worker loop with any supported provider:

```bash
export GEMINI_API_KEY="..."
glovebox run examples/hybrid-warehouse/glovebox.yaml \
  --profile warehouse-sandbox \
  --goal "Fix stg_orders null handling and verify tests pass" \
  --driver gemini \
  --driver-model gemini-2.5-flash \
  --host-executor
```

Or target a local OpenAI-compatible server (such as vLLM, Ollama, or a LiteLLM proxy):

```bash
glovebox run examples/minimal-duckdb/glovebox.yaml \
  --goal "Validate model tests" \
  --driver openai-compatible \
  --driver-model qwen2.5-coder:32b \
  --driver-base-url http://localhost:8000/v1 \
  --driver-api-key-env OPENAI_API_KEY
```

`OpenAICompatibleDriver` supports both native `tool_calls` function calling and structured JSON actions (`kind`: `tool_call`, `delegate_worker`, `complete`), while `GeminiDriver` uses Gemini `generateContent` with `responseMimeType: "application/json"`, optional `thinkingBudget`, and native `functionCall` parsing. Both record token usage into `AgentTurnAction.tokens_used` so `BudgetTracker` enforces per-intent and task-level token caps.
