"""Deterministic loop breakers and task/intent budget accounting."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from cleanroom.manifest import AgentBudgetsConfig


class FailLoopError(RuntimeError):
    pass


class AntiPollError(RuntimeError):
    pass


class BudgetExceededError(RuntimeError):
    pass


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


class FailLoopGuard:
    def __init__(self, threshold: int = 3):
        self.threshold, self._last, self._count = threshold, None, 0

    def failure(self, tool_name: str, arguments: Mapping[str, object], error: str) -> None:
        normalized = " ".join(error.lower().split())
        key = _digest(
            (tool_name, json.dumps(arguments, sort_keys=True, separators=(",", ":")), normalized)
        )
        self._count = self._count + 1 if key == self._last else 1
        self._last = key
        if self._count >= self.threshold:
            raise FailLoopError(f"Repeated identical failure for {tool_name}")

    def success(self) -> None:
        self._last, self._count = None, 0

    record_failure = failure
    record_success = success


class AntiPollGuard:
    def __init__(self, threshold: int = 5):
        self.threshold, self._last, self._count = threshold, None, 0

    def record(self, result: object) -> None:
        key = _digest(result)
        self._count = self._count + 1 if key == self._last else 1
        self._last = key
        if self._count >= self.threshold:
            raise AntiPollError("Status result unchanged across polls")

    record_poll = record


class BudgetTracker:
    def __init__(self, policy: AgentBudgetsConfig):
        self.policy = policy
        self.task_tokens_used = 0
        self.task_turns_used = 0
        self.intent_tokens = {}
        self.intent_turns = {}

    def record_usage(self, tokens: int, turns: int, intent_id: str | None = None) -> None:
        self.task_tokens_used += tokens
        self.task_turns_used += turns
        if intent_id is not None:
            self.intent_tokens[intent_id] = self.intent_tokens.get(intent_id, 0) + tokens
            self.intent_turns[intent_id] = self.intent_turns.get(intent_id, 0) + turns

    def in_wrap_up_reserve(self) -> bool:
        p = self.policy
        return (
            p.task_max_tokens - self.task_tokens_used <= p.wrap_up_reserve_tokens
            or p.task_max_turns - self.task_turns_used <= p.wrap_up_reserve_turns
        )

    def can_dispatch_worker(
        self, estimated_tokens: int | None = None, estimated_turns: int | None = None
    ) -> bool:
        p = self.policy
        return (
            not self.in_wrap_up_reserve()
            and self.task_tokens_used + (estimated_tokens or 0)
            <= p.task_max_tokens - p.wrap_up_reserve_tokens
            and self.task_turns_used + (estimated_turns or 0)
            <= p.task_max_turns - p.wrap_up_reserve_turns
        )

    def check_intent_budget(self, intent_id: str) -> None:
        p = self.policy
        if (
            self.task_tokens_used > p.task_max_tokens
            or self.task_turns_used > p.task_max_turns
            or self.intent_tokens.get(intent_id, 0) > p.intent_max_tokens
            or self.intent_turns.get(intent_id, 0) > p.intent_max_turns
        ):
            raise BudgetExceededError(f"Budget exceeded for intent {intent_id}")
