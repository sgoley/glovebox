"""Runtime honeytoken and forbidden-pattern tripwires."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from glovebox.manifest import TripwireConfig


@dataclass(frozen=True)
class TripwireEvent:
    surface: str
    trigger_kind: Literal["honeytoken", "forbidden_pattern"]
    fingerprint: str
    tool_name: str | None = None
    timestamp_utc: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class TripwireTriggeredError(RuntimeError):
    """Raised when governed runtime traffic trips a configured tripwire."""

    def __init__(self, event: TripwireEvent, message: str | None = None) -> None:
        self.event = event
        self.surface = event.surface
        self.trigger_kind = event.trigger_kind
        self.fingerprint = event.fingerprint
        tool = event.tool_name or "unknown"
        detail = (
            f"Runtime tripwire triggered on {event.surface} "
            f"({event.trigger_kind}, tool={tool}, fingerprint={event.fingerprint[:12]})"
        )
        super().__init__(message or detail)


class TripwireGuard:
    """Inspect runtime payloads and permanently lock after an aborting tripwire hit."""

    def __init__(self, config: TripwireConfig | None = None) -> None:
        self.config = config
        self._honeytokens = list(config.honeytokens) if config else []
        patterns = config.forbidden_patterns if config else []
        self._patterns = [(pattern, re.compile(pattern)) for pattern in patterns]
        self.locked = False
        self.events: list[TripwireEvent] = []
        self.last_event: TripwireEvent | None = None

    @property
    def active(self) -> bool:
        return bool(
            self.config
            and self.config.enabled
            and (self.config.honeytokens or self.config.forbidden_patterns)
        )

    def assert_unlocked(self) -> None:
        if self.locked and self.last_event is not None:
            raise TripwireTriggeredError(
                self.last_event,
                message=(
                    "Runtime tripwire lock is active after "
                    f"{self.last_event.trigger_kind} trigger on {self.last_event.surface} "
                    f"(tool={self.last_event.tool_name or 'unknown'}, "
                    f"fingerprint={self.last_event.fingerprint[:12]})"
                ),
            )

    def inspect(
        self,
        payload: Any,
        *,
        surface: str,
        tool_name: str | None = None,
    ) -> TripwireEvent | None:
        self.assert_unlocked()
        if not self.active:
            return None
        for text in self._text_fragments(payload):
            for token in self._honeytokens:
                if token in text:
                    return self._trigger("honeytoken", token, surface, tool_name)
            for raw_pattern, pattern in self._patterns:
                if pattern.search(text):
                    return self._trigger("forbidden_pattern", raw_pattern, surface, tool_name)
        return None

    def _trigger(
        self,
        trigger_kind: Literal["honeytoken", "forbidden_pattern"],
        rule: str,
        surface: str,
        tool_name: str | None,
    ) -> TripwireEvent:
        event = TripwireEvent(
            surface=surface,
            trigger_kind=trigger_kind,
            fingerprint=hashlib.sha256(rule.encode("utf-8")).hexdigest(),
            tool_name=tool_name,
        )
        self.events.append(event)
        self.last_event = event
        if self.config and self.config.abort_on_trigger:
            self.locked = True
            raise TripwireTriggeredError(event)
        return event

    def _text_fragments(self, payload: Any):
        if isinstance(payload, str):
            yield payload
        elif isinstance(payload, bytes):
            yield payload.decode("utf-8", errors="replace")
        elif isinstance(payload, Mapping):
            for key, value in payload.items():
                yield from self._text_fragments(key)
                yield from self._text_fragments(value)
        elif isinstance(payload, Sequence):
            for item in payload:
                yield from self._text_fragments(item)
        else:
            yield str(payload)


__all__ = ["TripwireEvent", "TripwireGuard", "TripwireTriggeredError"]
