from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.models.turn import ChatMessage
from app.models.session_zero_interview import LocationLabel, SessionZeroStarterItem, SessionZeroWorldDraft, StarterSlot


class OpeningAgreementConflict(ValueError):
    """A semantic conflict in the opening agreement, not a transport failure."""


def correct_starter_items(
    previous: list[SessionZeroStarterItem], snapshot: list[SessionZeroStarterItem],
) -> list[SessionZeroStarterItem]:
    """Correct physical item slots, never append a second copy of an edited item."""
    if len(snapshot) < len(previous):
        raise OpeningAgreementConflict(
            "Уточни, какие стартовые предметы остаются. Чтобы убрать предмет, его прежний "
            "слот нужно сохранить как отсутствующий, не сдвигая остальные.")
    result = []
    for slot, item in enumerate(snapshot):
        if slot >= len(previous):
            result.append(item)
            continue
        old = previous[slot].model_dump()
        changes = item.model_dump(exclude_unset=True)
        carriers = {"held_by_player", "held_by_npc", "keeper_at"}
        if any(changes.get(key) is not None and changes[key] is not False for key in carriers):
            old.update({"held_by_player": False, "held_by_npc": None, "keeper_at": None})
        result.append(SessionZeroStarterItem.model_validate(old | changes))
    return result


def freeze_opening_world(world: SessionZeroWorldDraft) -> SessionZeroWorldDraft:
    """Resolve only typed slots. No text is evidence for a room, deadline, or item ID."""
    items = [item.model_copy(deep=True) for item in world.starter_items]
    for item in items:
        if not item.present_at_start:
            continue
        for index in (item.keeper_at, item.responsible_at):
            if index is not None and (
                not world.starter_presence_confirmed or index >= len(world.starter_npcs)
                or not world.starter_npcs[index].present_at_start
            ):
                raise OpeningAgreementConflict(
                    f"Для «{item.canonical_name}» неясно, кто именно из стартовых персонажей "
                    "держит предмет или отвечает за него. Уточни человека и его роль.")
        if item.location_at is not None and (
            item.location_at >= len(world.starter_locations) or item.held_by_player or item.held_by_npc
            or item.keeper_at is not None
        ):
            raise OpeningAgreementConflict(
                f"Не удалось согласовать место предмета «{item.canonical_name}». Где он физически "
                "находится и кто лишь отвечает за его сохранность, не держа его при себе?")
        if item.dispatch_at is not None and (
            item.dispatch_at >= len(world.scheduled_deadlines) or item.held_by_player
        ):
            raise OpeningAgreementConflict(
                f"Уточни, при каком событии и из какого места передают «{item.canonical_name}».")
    assigned = set()
    for deadline_index, deadline in enumerate(world.scheduled_deadlines):
        for slot in deadline.dispatch_items:
            if slot >= len(items) or not items[slot].present_at_start:
                raise OpeningAgreementConflict(
                    "Какой из стартовых предметов должен быть передан и при каком событии?")
            item = items[slot]
            if slot in assigned or item.held_by_player or item.dispatch_at not in (None, deadline_index):
                raise OpeningAgreementConflict(
                    f"Для «{item.canonical_name}» указаны несовместимые условия выдачи. "
                    "Где предмет на старте и какое событие запускает выдачу?")
            assigned.add(slot)
            item.dispatch_at = deadline_index
    return world.model_copy(update={"starter_items": items})


def _grounded_inscription(text, description, messages):
    if not text or not text.strip():
        return None
    agreements = [message["content"] for message in messages
                  if message.get("role") == "user" and message.get("content")]
    if any(text in agreement for agreement in agreements):
        return text
    # A register can be described as two separate quoted entries in one paragraph.
    # Require each selected entry verbatim, in order; ordinary descriptive prose is not a quote.
    lines = text.splitlines()
    for source in [*agreements, description]:
        cursor = 0
        for line in lines:
            quotes = [(source.find(left + line + right, cursor), left, right)
                      for left, right in (("«", "»"), ('"', '"'), ("“", "”"))]
            positions = [(offset, left, right) for offset, left, right in quotes if offset >= 0]
            if not line or not positions:
                break
            at, left, right = min(positions)
            cursor = at + len(left + line + right)
        else:
            return text
    return None


async def reconcile_starter_item_custody(router, provider, selection, draft, messages):
    """Bind opening custody to session-zero agreements before materializing any item.

    Physical placement and custody are separate: a keeper can control a key on a
    board. Only the session-zero compiler calls this, never the prose renderer.
    """
    items = draft.world.starter_items
    indices = tuple(index for index, item in enumerate(items) if item.present_at_start)
    if not indices:
        return draft
    npcs = draft.world.starter_npcs
    holders = tuple(index for index, npc in enumerate(npcs) if npc.present_at_start)

    schedule = getattr(draft.world, "scheduled_deadlines", [])
    slots = tuple(range(len(schedule)))

    class CustodyBinding(BaseModel):
        dispatch_at: Literal[slots] | None if slots else type(None) = Field(default=... if slots else None)
        item_index: Literal[indices]
        holder: Literal["player", "npc", "unowned"] = Field(description=(
            "player: the hero carries it (on the body, worn, in a bag or pocket, in hand); "
            "npc: a present NPC carries it or has immediate physical control; unowned: no physical holder."))
        npc_index: Literal[holders] | None if holders else type(None)
        responsible_at: Literal[holders] | None if holders else type(None) = Field(default=None,
            description="Slot accountable for safekeeping, if explicitly agreed. Independent "
                        "from the physical holder and remote location; not the dispatch keeper.")
        location_at: StarterSlot | None = Field(description=(
            "Zero-based slot in existing locations followed by new_locations. Null for the hero's "
            "scene or carried by a present person. Never turn a shelf or container into a room."))
        inscription: str | None = Field(default=None, max_length=2500, description=(
            "Exact established verbatim contents of this item. Preserve original words, punctuation and line breaks. "
            "May join separately quoted entries with a newline. Not the title, appearance or paraphrase."))
        source: str = Field(max_length=800)

        @model_validator(mode="after")
        def valid_holder(self):
            if (self.holder == "npc") != (self.npc_index is not None):
                raise ValueError("Only NPC custody selects a present starter NPC")
            return self

    class CustodyBindings(BaseModel):
        new_locations: list[LocationLabel] = Field(default_factory=list, max_length=6, description=(
            "Append only explicitly agreed remote places missing from the supplied catalog; "
            "a label names a new entity, never identifies an existing entity."))
        items: list[CustodyBinding] = Field(min_length=len(indices), max_length=len(indices))

        @model_validator(mode="after")
        def complete(self):
            if sorted(item.item_index for item in self.items) != list(indices):
                raise ValueError("Review every opening item exactly once")
            return self

    data = await router.generate_json(provider, selection, [
        ChatMessage(role="system", content=(
            "Bind the custody of EACH physically present opening item to the session-zero "
            "agreements. Player statements override a conflicting draft. Holding or personally "
            "controlling an item in reach is custody even when the item hangs on a board "
            "or lies on furniture. Placement is not proof of being ownerless. Select the "
            "existing present NPC's index, never invent a keeper or infer ownership merely "
            "from a profession. Choose for every item; unowned only when the agreed item is "
            "not on a person or under their immediate physical control. Choose holder=unowned "
            "and location_at for cargo stored in another room. Set responsible_at separately "
            "for an explicitly accountable NPC; this does not move them or the item. For unowned "
            "items in a new established room append it once to new_locations and use its slot. "
            "dispatch_at: select a scheduled deadline index ONLY if this exact opening item "
            "is to be handed outside the mapped world to an external party at that deadline. "
            "Null for a mere mention, player custody, a possible future action or no such transfer. "
            "If written_content is already the exact agreed text, leave inscription null rather than copying it. "
            "If missing or incorrect, bind inscription to the exact player-agreed passage or exact entries "
            "explicitly quoted as its written contents in its own established item description. Null if only a "
            "description or synopsis is available. Do not expand entries, append signatures, or invent wording. "
            "source briefly explains the agreed evidence. Do not add items or change the scene."
        )),
        ChatMessage(role="user", content=json.dumps({
            "player_agreements": [m["content"] for m in messages if m.get("role") == "user" and m.get("content")],
            "deadlines": [{"index": i, **d.model_dump(mode="json")} for i, d in enumerate(schedule)],
            "starting_location": getattr(draft.world, "starting_location_name", None),
            "locations": [{"index": i, "label": label} for i, label in
                          enumerate(getattr(draft.world, "starter_locations", []))],
            "starting_situation": draft.world.starting_situation,
            "items": [{"item_index": index, **items[index].model_dump(mode="json")} for index in indices],
            "npcs": [{"npc_index": index, **npcs[index].model_dump(mode="json")} for index in holders],
        }, ensure_ascii=False)),
    ], max_tokens=400 + 180 * len(indices) + sum(
        len(items[i].description or "") for i in indices if not items[i].written_content),
        temperature=0.0, response_model=CustodyBindings)
    bindings = CustodyBindings.model_validate(data)
    updated = [item.model_copy(deep=True) for item in items]
    for binding in bindings.items:
        item = updated[binding.item_index]
        # The semantic reviewer selects the slot and the passage; it cannot author the text
        # at this stage. Drop ungrounded passages as a unit, not just their invented lines.
        item.written_content = (
            _grounded_inscription(binding.inscription, item.description or "", messages)
            or _grounded_inscription(item.written_content, item.description or "", messages)
        )
        item.dispatch_at = binding.dispatch_at if binding.holder != "player" else None
        item.location_at = binding.location_at
        item.held_by_player = binding.holder == "player"
        item.keeper_at = binding.npc_index if binding.holder == "npc" else None
        item.responsible_at = binding.responsible_at
        item.held_by_npc = None
    locations = [*getattr(draft.world, "starter_locations", []), *bindings.new_locations]
    if len(locations) > 6:
        raise OpeningAgreementConflict("Какие шесть или меньше удалённых мест важны для стартовых предметов?")
    return draft.model_copy(update={"world": draft.world.model_copy(
        update={"starter_items": updated, "starter_locations": locations})})
