from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.models.turn import ChatMessage
from app.models.session_zero_interview import LocationLabel, SessionZeroWorldDraft, StarterSlot


def freeze_opening_world(world: SessionZeroWorldDraft) -> SessionZeroWorldDraft:
    """Resolve only typed slots. No text is evidence for a room, deadline, or item ID."""
    items = [item.model_copy(deep=True) for item in world.starter_items]
    for item in items:
        if not item.present_at_start:
            continue
        if item.keeper_at is not None and (
            not world.starter_presence_confirmed
            or item.keeper_at >= len(world.starter_npcs)
            or not world.starter_npcs[item.keeper_at].present_at_start
        ):
            raise ValueError("Item keeper must select a confirmed, present starter NPC")
        if item.location_at is not None and (
            item.location_at >= len(world.starter_locations) or item.held_by_player or item.held_by_npc
            or item.keeper_at is not None
        ):
            raise ValueError("Remote item must select an established location and not a present holder")
        if item.dispatch_at is not None and (
            item.dispatch_at >= len(world.scheduled_deadlines) or item.held_by_player
        ):
            raise ValueError("Item dispatch requires an existing deadline and non-player custody")
    assigned = set()
    for deadline_index, deadline in enumerate(world.scheduled_deadlines):
        for slot in deadline.dispatch_items:
            if slot >= len(items) or not items[slot].present_at_start:
                raise ValueError("Deadline dispatch must select an established starter item slot")
            item = items[slot]
            if slot in assigned or item.held_by_player or item.dispatch_at not in (None, deadline_index):
                raise ValueError("Conflicting startup dispatch or player custody")
            assigned.add(slot)
            item.dispatch_at = deadline_index
    return world.model_copy(update={"starter_items": items})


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
            "npc: a present starter NPC holds or controls it; unowned: nobody keeps it."))
        npc_index: Literal[holders] | None if holders else type(None)
        location_at: StarterSlot | None = Field(description=(
            "Zero-based slot in existing locations followed by new_locations. Null for the hero's "
            "scene or carried by a present person. Never turn a shelf or container into a room."))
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
            "agreements. Player statements override a conflicting draft. Holding, storing, "
            "guarding or controlling access is custody even when the item hangs on a board "
            "or lies on furniture. Placement is not proof of being ownerless. Select the "
            "existing present NPC's index, never invent a keeper or infer ownership merely "
            "from a profession. Choose for every item; unowned only when the agreed item is "
            "actually without a keeper. Select the remote place by location_at (null = opening); "
            "an NPC responsible for a distant cargo is not physically carrying it. For unowned "
            "items in a new established room append it once to new_locations and use its slot. "
            "dispatch_at: select a scheduled deadline index ONLY if this exact opening item "
            "is to be handed outside the mapped world to an external party at that deadline. "
            "Null for a mere mention, player custody, a possible future action or no such transfer. "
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
    ], max_tokens=400 + 180 * len(indices), temperature=0.0, response_model=CustodyBindings)
    bindings = CustodyBindings.model_validate(data)
    updated = [item.model_copy(deep=True) for item in items]
    for binding in bindings.items:
        item = updated[binding.item_index]
        item.dispatch_at = binding.dispatch_at if binding.holder != "player" else None
        item.location_at = binding.location_at
        item.held_by_player = binding.holder == "player"
        item.keeper_at = binding.npc_index if binding.holder == "npc" else None
        item.held_by_npc = None
    locations = [*getattr(draft.world, "starter_locations", []), *bindings.new_locations]
    if len(locations) > 6:
        raise ValueError("Opening location catalog exceeds its six slots")
    return draft.model_copy(update={"world": draft.world.model_copy(
        update={"starter_items": updated, "starter_locations": locations})})
