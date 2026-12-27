"""Verified narration prefix of each turn in flight, held in process memory.

The saga writes the turn in one transaction; the prefix changes many times a second and is
never canon, so it stays out of SQLite. The detached run that owns the turn clears it.
"""

from __future__ import annotations

from uuid import UUID

_verified: dict[str, str] = {}
# The decided result of the turn, known once the world is prepared: typed outcomes, not prose.
_outcomes: dict[str, list[str]] = {}


def _trace(user_turn_id: UUID):
    from app.services.llm_usage_tracker import current_usage_context

    context = current_usage_context()
    if context and str(context.user_turn_id) == str(user_turn_id):
        return context.performance
    return None


def publish(user_turn_id: UUID, text: str) -> None:
    key = str(user_turn_id)
    previous = _verified.get(key, "")
    _verified[key] = text
    if text and (trace := _trace(user_turn_id)):
        trace.record_preview("provisional_text_ms", text=text, previous=previous)


def read(user_turn_id: UUID) -> str | None:
    return _verified.get(str(user_turn_id))


def publish_outcome(user_turn_id: UUID, lines: list[str]) -> None:
    if lines:
        _outcomes[str(user_turn_id)] = list(lines)
        if trace := _trace(user_turn_id):
            trace.record_preview("provisional_outcome_ms")


def read_outcome(user_turn_id: UUID) -> list[str] | None:
    return _outcomes.get(str(user_turn_id))


def clear(user_turn_id: UUID) -> None:
    _verified.pop(str(user_turn_id), None)
    _outcomes.pop(str(user_turn_id), None)


__all__ = ["clear", "publish", "publish_outcome", "read", "read_outcome"]
