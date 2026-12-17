"""Multi-provider host-side agent turn drivers using stdlib HTTP."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from glovebox.runtime_loop import (
    AgentTurnAction,
    AgentTurnContext,
    AgentTurnDriver,
    ClaudeAgentSDKDriver,
    HostSubprocessDriver,
    _jsonable,
    _parse_action,
)

HttpPostFn = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_LITELLM_BASE_URL = "http://localhost:4000/v1"
DEFAULT_LOCAL_OPENAI_BASE_URL = "http://localhost:8000/v1"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


def urllib_post_json(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_seconds: float,
) -> dict[str, Any]:
    """Send an HTTP POST JSON request via ``urllib.request`` and parse the JSON object."""
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Agent driver URL must use http or https scheme, got {scheme!r}")
    body = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    merged_headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        **headers,
    }
    request = urllib.request.Request(url, data=body, headers=merged_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:  # noqa: S310
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"Agent driver HTTP {exc.code} error: {detail[:500] or exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Agent driver network error: {exc.reason}") from exc

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Agent driver endpoint returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Agent driver endpoint did not return a JSON object")
    return parsed


def _context_tools(ctx: AgentTurnContext) -> list[dict[str, Any]]:
    tools = getattr(ctx, "available_tools", None)
    if tools is None:
        tools = getattr(ctx, "tools", [])
    return [dict(tool) for tool in (tools or [])]


def _context_history(
    ctx: AgentTurnContext, history: Sequence[Mapping[str, Any]] | None
) -> list[dict[str, Any]]:
    raw = history if history is not None else getattr(ctx, "history", [])
    return [dict(item) for item in (raw or [])]


def _build_system_instruction(ctx: AgentTurnContext, tools: Sequence[dict[str, Any]]) -> str:
    sections: list[str] = []
    if ctx.system_prompt:
        sections.append(ctx.system_prompt.strip())
    worker_name = getattr(ctx, "worker_name", None)
    if not worker_name and ctx.role.startswith("worker:"):
        worker_name = ctx.role.removeprefix("worker:")
    meta: dict[str, Any] = {
        "role": ctx.role,
        "budget_snapshot": _jsonable(ctx.budget_snapshot),
    }
    if worker_name:
        meta["worker_name"] = worker_name
    if ctx.projection is not None:
        meta["projection"] = _jsonable(ctx.projection)
    if tools:
        meta["available_tools"] = [
            {
                "name": tool.get("name"),
                "description": tool.get("description", ""),
                "inputSchema": tool.get("inputSchema", {}),
            }
            for tool in tools
        ]
    sections.append("Execution context:\n" + json.dumps(meta, sort_keys=True, default=str))
    if ctx.handoff_markdown:
        sections.append("Handoff:\n" + ctx.handoff_markdown.strip())
    sections.append(
        "Respond with a single JSON object containing: "
        "kind ('tool_call', 'delegate_worker', or 'complete'), "
        "tool_name, arguments, worker_name, worker_goal, target_assets, summary, and tokens_used."
    )
    return "\n\n".join(sections)


def _serialize_history_entry(entry: Mapping[str, Any]) -> str:
    if set(entry.keys()) <= {"role", "content"} and isinstance(entry.get("content"), str):
        return str(entry["content"])
    return json.dumps(dict(entry), sort_keys=True, default=str)


def _resolve_api_key(
    api_key: str | None,
    env_names: Sequence[str],
    *,
    allow_empty: bool = False,
) -> str:
    if api_key is not None:
        if not api_key and not allow_empty:
            raise RuntimeError("Explicit api_key must not be empty")
        return api_key
    for env_name in env_names:
        value = os.environ.get(env_name, "")
        if value:
            return value
    if allow_empty:
        return ""
    raise RuntimeError(
        "Missing API key; set one of environment variables: " + ", ".join(env_names)
    )


def _with_tokens(action: AgentTurnAction, tokens_used: int) -> AgentTurnAction:
    if action.tokens_used == 0 and tokens_used > 0:
        action.tokens_used = tokens_used
    return action


class OpenAICompatibleDriver:
    """Driver for OpenAI, LiteLLM, Azure, and local OpenAI-compatible chat endpoints."""

    def __init__(
        self,
        *,
        model: str = "gpt-4o-mini",
        api_key: str | None = None,
        api_key_env: str = "OPENAI_API_KEY",
        base_url: str = DEFAULT_OPENAI_BASE_URL,
        allow_empty_key: bool = False,
        temperature: float | None = 0.0,
        max_tokens: int | None = None,
        use_response_format: bool = True,
        send_tools: bool = True,
        timeout_seconds: float = 60.0,
        extra_headers: Mapping[str, str] | None = None,
        http_client: HttpPostFn | None = None,
    ) -> None:
        self.model = model
        self.api_key = api_key
        self.api_key_env = api_key_env
        self.base_url = base_url.rstrip("/")
        self.allow_empty_key = allow_empty_key
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.use_response_format = use_response_format
        self.send_tools = send_tools
        self.timeout_seconds = timeout_seconds
        self.extra_headers = dict(extra_headers) if extra_headers is not None else {}
        self.http_client = http_client or urllib_post_json

    def _endpoint_url(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _build_messages(
        self,
        ctx: AgentTurnContext,
        tools: Sequence[dict[str, Any]],
        history: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = [
            {"role": "system", "content": _build_system_instruction(ctx, tools)}
        ]
        for entry in history:
            raw_role = str(entry.get("role", "user"))
            role = raw_role if raw_role in {"user", "assistant", "system"} else "user"
            messages.append({"role": role, "content": _serialize_history_entry(entry)})
        return messages

    def next_action(
        self,
        ctx: AgentTurnContext,
        history: list[dict[str, Any]] | None = None,
    ) -> AgentTurnAction:
        """Request the next structured action from an OpenAI-compatible chat endpoint."""
        key = _resolve_api_key(
            self.api_key,
            (self.api_key_env,),
            allow_empty=self.allow_empty_key,
        )
        headers = dict(self.extra_headers)
        if key:
            headers["Authorization"] = f"Bearer {key}"

        tools = _context_tools(ctx)
        turns = _context_history(ctx, history)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self._build_messages(ctx, tools, turns),
        }
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        if self.use_response_format:
            payload["response_format"] = {"type": "json_object"}
        if self.send_tools and tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": str(tool["name"]),
                        "description": str(tool.get("description", "")),
                        "parameters": dict(
                            tool.get("inputSchema") or {"type": "object", "properties": {}}
                        ),
                    },
                }
                for tool in tools
            ]

        response = self.http_client(
            self._endpoint_url(), headers, payload, self.timeout_seconds
        )
        return self._parse_response(response)

    def _parse_response(self, response: Mapping[str, Any]) -> AgentTurnAction:
        usage = response.get("usage")
        tokens_used = 0
        if isinstance(usage, Mapping):
            tokens_used = int(
                usage.get("total_tokens")
                or (int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0))
            )

        choices = response.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("OpenAI-compatible response missing choices")
        first_choice = choices[0]
        if not isinstance(first_choice, Mapping):
            raise ValueError("OpenAI-compatible choice must be an object")
        message = first_choice.get("message")
        if not isinstance(message, Mapping):
            raise ValueError("OpenAI-compatible choice missing message")

        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            first_call = tool_calls[0]
            if not isinstance(first_call, Mapping):
                raise ValueError("OpenAI-compatible tool_call entry must be an object")
            fn = first_call.get("function")
            if not isinstance(fn, Mapping) or not fn.get("name"):
                raise ValueError("OpenAI-compatible tool_call missing function name")
            raw_args = fn.get("arguments", "{}")
            if isinstance(raw_args, Mapping):
                arguments = dict(raw_args)
            elif isinstance(raw_args, str):
                try:
                    parsed_args = json.loads(raw_args or "{}")
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"OpenAI-compatible tool_call arguments are not valid JSON: {exc}"
                    ) from exc
                if not isinstance(parsed_args, Mapping):
                    raise ValueError("OpenAI-compatible tool_call arguments must be a JSON object")
                arguments = dict(parsed_args)
            else:
                raise ValueError("OpenAI-compatible tool_call arguments must be a string or object")
            return AgentTurnAction(
                kind="tool_call",
                tool_name=str(fn["name"]),
                arguments=arguments,
                tokens_used=max(0, tokens_used),
            )

        content = message.get("content")
        if isinstance(content, list):
            text_parts = [
                str(part.get("text", ""))
                for part in content
                if isinstance(part, Mapping) and part.get("text")
            ]
            content_text = "\n".join(text_parts)
        elif isinstance(content, str):
            content_text = content
        else:
            content_text = ""

        if not content_text.strip():
            raise ValueError("OpenAI-compatible response contained neither tool_calls nor content")
        action = _parse_action(content_text)
        return _with_tokens(action, max(0, tokens_used))


class GeminiDriver:
    """Driver for the Google Gemini ``generateContent`` REST API."""

    def __init__(
        self,
        *,
        model: str = "gemini-2.5-flash",
        api_key: str | None = None,
        api_key_env: str = "GEMINI_API_KEY",
        base_url: str = DEFAULT_GEMINI_BASE_URL,
        temperature: float | None = 0.0,
        thinking_budget: int | None = None,
        max_output_tokens: int | None = None,
        timeout_seconds: float = 60.0,
        http_client: HttpPostFn | None = None,
    ) -> None:
        self.model = model
        self.api_key = api_key
        self.api_key_env = api_key_env
        self.base_url = base_url.rstrip("/")
        self.temperature = temperature
        self.thinking_budget = thinking_budget
        self.max_output_tokens = max_output_tokens
        self.timeout_seconds = timeout_seconds
        self.http_client = http_client or urllib_post_json

    def _endpoint_url(self) -> str:
        if self.base_url.endswith(":generateContent"):
            return self.base_url
        return f"{self.base_url}/models/{self.model}:generateContent"

    def next_action(
        self,
        ctx: AgentTurnContext,
        history: list[dict[str, Any]] | None = None,
    ) -> AgentTurnAction:
        """Request the next structured action from Gemini ``generateContent``."""
        env_candidates = (
            (self.api_key_env, "GOOGLE_API_KEY")
            if self.api_key_env != "GOOGLE_API_KEY"
            else ("GOOGLE_API_KEY", "GEMINI_API_KEY")
        )
        key = _resolve_api_key(self.api_key, env_candidates, allow_empty=False)
        headers = {"x-goog-api-key": key}

        tools = _context_tools(ctx)
        turns = _context_history(ctx, history)
        contents: list[dict[str, Any]] = []
        for entry in turns:
            raw_role = str(entry.get("role", "user"))
            gemini_role = "model" if raw_role == "assistant" else "user"
            contents.append(
                {"role": gemini_role, "parts": [{"text": _serialize_history_entry(entry)}]}
            )
        if not contents:
            contents.append({"role": "user", "parts": [{"text": "Begin task."}]})

        generation_config: dict[str, Any] = {"responseMimeType": "application/json"}
        if self.temperature is not None:
            generation_config["temperature"] = self.temperature
        if self.max_output_tokens is not None:
            generation_config["maxOutputTokens"] = self.max_output_tokens
        if self.thinking_budget is not None:
            generation_config["thinkingConfig"] = {"thinkingBudget": self.thinking_budget}

        payload: dict[str, Any] = {
            "systemInstruction": {
                "parts": [{"text": _build_system_instruction(ctx, tools)}]
            },
            "contents": contents,
            "generationConfig": generation_config,
        }

        response = self.http_client(
            self._endpoint_url(), headers, payload, self.timeout_seconds
        )
        return self._parse_response(response)

    def _parse_response(self, response: Mapping[str, Any]) -> AgentTurnAction:
        usage = response.get("usageMetadata")
        tokens_used = 0
        if isinstance(usage, Mapping):
            tokens_used = int(usage.get("totalTokenCount") or 0)

        candidates = response.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise ValueError("Gemini response missing candidates")
        first = candidates[0]
        if not isinstance(first, Mapping):
            raise ValueError("Gemini candidate must be an object")
        content = first.get("content")
        if not isinstance(content, Mapping):
            raise ValueError("Gemini candidate missing content")
        parts = content.get("parts")
        if not isinstance(parts, list) or not parts:
            raise ValueError("Gemini candidate missing parts")

        text_chunks: list[str] = []
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            function_call = part.get("functionCall")
            if isinstance(function_call, Mapping) and function_call.get("name"):
                args = function_call.get("args") or {}
                if not isinstance(args, Mapping):
                    raise ValueError("Gemini functionCall args must be an object")
                return AgentTurnAction(
                    kind="tool_call",
                    tool_name=str(function_call["name"]),
                    arguments=dict(args),
                    tokens_used=max(0, tokens_used),
                )
            if part.get("thought") is True:
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                text_chunks.append(text)

        combined = "\n".join(text_chunks)
        if not combined.strip():
            raise ValueError("Gemini response contained no actionable parts")
        action = _parse_action(combined)
        return _with_tokens(action, max(0, tokens_used))


def resolve_agent_driver(
    provider: str,
    *,
    model: str | None = None,
    api_key_env: str | None = None,
    base_url: str | None = None,
    command: Sequence[str] | str | None = None,
    http_client: HttpPostFn | None = None,
    **kwargs: Any,
) -> AgentTurnDriver:
    """Instantiate an ``AgentTurnDriver`` for a named provider."""
    normalized = provider.strip().lower()
    if normalized == "openai":
        return OpenAICompatibleDriver(
            model=model or "gpt-4o-mini",
            api_key_env=api_key_env or "OPENAI_API_KEY",
            base_url=base_url or DEFAULT_OPENAI_BASE_URL,
            http_client=http_client,
            **kwargs,
        )
    if normalized == "litellm":
        allow_empty = kwargs.pop("allow_empty_key", True)
        return OpenAICompatibleDriver(
            model=model or "gpt-4o-mini",
            api_key_env=api_key_env or "LITELLM_API_KEY",
            base_url=base_url or DEFAULT_LITELLM_BASE_URL,
            allow_empty_key=allow_empty,
            http_client=http_client,
            **kwargs,
        )
    if normalized in {"openai-compatible", "openai_compatible"}:
        allow_empty = kwargs.pop("allow_empty_key", True)
        return OpenAICompatibleDriver(
            model=model or "gpt-4o-mini",
            api_key_env=api_key_env or "OPENAI_API_KEY",
            base_url=base_url or DEFAULT_LOCAL_OPENAI_BASE_URL,
            allow_empty_key=allow_empty,
            http_client=http_client,
            **kwargs,
        )
    if normalized == "gemini":
        return GeminiDriver(
            model=model or "gemini-2.5-flash",
            api_key_env=api_key_env or "GEMINI_API_KEY",
            base_url=base_url or DEFAULT_GEMINI_BASE_URL,
            http_client=http_client,
            **kwargs,
        )
    if normalized == "claude":
        manifest = kwargs.pop("manifest", None)
        if manifest is None:
            raise ValueError("provider 'claude' requires a 'manifest' keyword argument")
        mcp_command = command if command is not None else kwargs.pop("mcp_command", "glovebox mcp")
        return ClaudeAgentSDKDriver(manifest=manifest, mcp_command=mcp_command, **kwargs)
    if normalized == "subprocess":
        if not command:
            raise ValueError("provider 'subprocess' requires 'command'")
        return HostSubprocessDriver(command, **kwargs)
    raise ValueError(f"Unknown agent driver provider: {provider!r}")


__all__ = [
    "DEFAULT_GEMINI_BASE_URL",
    "DEFAULT_LITELLM_BASE_URL",
    "DEFAULT_LOCAL_OPENAI_BASE_URL",
    "DEFAULT_OPENAI_BASE_URL",
    "GeminiDriver",
    "HttpPostFn",
    "OpenAICompatibleDriver",
    "resolve_agent_driver",
    "urllib_post_json",
]
