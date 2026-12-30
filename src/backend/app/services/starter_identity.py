from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from app.models.session_zero_interview import SessionZeroStarterNPC


def _key(value: object) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def names_are_same_identity(left: object, right: object) -> bool:
    """Treat a role-name as the same person as a more specific name with that role as prefix.

    ``Хозяин`` and ``Хозяин трактира`` are one starter. Two different explicit names are not.
    """
    left_key = _key(left)
    right_key = _key(right)
    if not left_key or not right_key:
        return False
    if left_key == right_key:
        return True
    left_tokens = left_key.split()
    right_tokens = right_key.split()
    shorter, longer = (
        (left_tokens, right_tokens)
        if len(left_tokens) <= len(right_tokens)
        else (right_tokens, left_tokens)
    )
    return bool(shorter) and longer[: len(shorter)] == shorter


class StarterRosterConflict(ValueError):
    """The submitted snapshot would silently reassign an existing person's slot."""


def merge_starter_roster(
    previous: list[SessionZeroStarterNPC], snapshot: list[SessionZeroStarterNPC], *,
    explicit_correction: bool,
) -> list[SessionZeroStarterNPC]:
    """Indices are identities. Never dedupe people or reindex custody references by label."""
    result = list(previous)
    for index, update in enumerate(snapshot):
        if index == len(result):
            result.append(update)
            continue
        old = result[index]
        changes = update.model_dump(exclude_unset=True)
        if not explicit_correction:
            if (_key(update.role) != _key(old.role)
                    or (old.name and update.name and _key(update.name) != _key(old.name))):
                raise StarterRosterConflict(
                    f"Уточни состав первой сцены: «{old.name or old.role}» ({old.role}) и "
                    f"«{update.name or update.role}» ({update.role}) — это два разных человека "
                    "или нужно исправить запись об одном?")
            changes = {key: value for key, value in changes.items()
                       if value is not None and getattr(old, key) is None}
            if not old.name and update.name and update.name_kind == "personal":
                changes["name_kind"] = "personal"
        result[index] = SessionZeroStarterNPC.model_validate(old.model_dump() | changes)
    if explicit_correction:
        # Never shift slots which may already have custody/deadline references.
        for index in range(len(snapshot), len(result)):
            result[index] = result[index].model_copy(update={"present_at_start": False})
    return result


def apply_established_starter_names(
    specs: Iterable[SessionZeroStarterNPC],
    bindings: Iterable[tuple[int, object]],
) -> list[SessionZeroStarterNPC]:
    """Write a personal name the control model already established. A role is not a name."""
    result = [SessionZeroStarterNPC.model_validate(raw) for raw in specs]
    for index, name in bindings:
        if not isinstance(index, int) or index < 0 or index >= len(result):
            continue
        spec = result[index]
        if _key(spec.name):
            continue
        cleaned = " ".join(str(name or "").split()).strip()
        if not cleaned or _key(cleaned) == _key(spec.role):
            continue
        spec.name = cleaned
    return result


def present_character_names(context_messages) -> frozenset[str]:
    """Read exact physical character names from the authoritative scene-state contract."""
    names: set[str] = set()
    prefix = "Physically present characters:"
    for message in context_messages or []:
        content = str(getattr(message, "content", "") or "")
        for line in content.splitlines():
            clean = line.strip()
            if not clean.startswith(prefix):
                continue
            raw = clean[len(prefix) :].strip()
            if not raw or _key(raw) == "player only / none recorded":
                continue
            for part in raw.split(","):
                name, marker, suffix = part.strip().rpartition(" [id=")
                if marker and suffix.endswith("]"):
                    try:
                        UUID(suffix[:-1])
                    except ValueError:
                        pass
                    else:
                        names.add(name)
                        continue
                if part.strip():
                    names.add(part.strip())
    return frozenset(names)


def sanitize_existing_present_npc_introductions(plan, present_names: Iterable[str]):
    """Drop introductions that exactly name a character already physically present.

    This is not permission for a genuinely new NPC: unsolicited introductions remain in the plan
    and are still rejected by the fail-closed authority contract.
    """
    known = [value for value in present_names if _key(value)]
    if not known or not getattr(plan, "npc_introductions", None):
        return plan
    plan.npc_introductions[:] = [
        intro
        for intro in plan.npc_introductions
        if not any(
            names_are_same_identity(getattr(intro, "canonical_name", None), present)
            for present in known
        )
    ]
    return plan


__all__ = [
    "names_are_same_identity",
    "apply_established_starter_names",
    "present_character_names",
    "merge_starter_roster",
    "StarterRosterConflict",
    "sanitize_existing_present_npc_introductions",
]
