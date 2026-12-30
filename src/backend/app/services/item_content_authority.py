from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import select

from app.db.action_sequence_table import ActionSequence, ActionStep
from app.db.tables import Entity, Item, ItemContentDisclosure
from app.models.item_state import ItemContentRevelation
from app.services.turn_planner import PlanContractError


def is_registered_record(text, fields) -> bool:
    return text is not None or (json.loads(fields or "{}") or {}).get("source") == "session_zero_structured_items"


async def bind_registered_readings(session, campaign_id, contract, decision):
    """Resolve opening documents at their source, not from the reader model's proposed text.

    A missing literal (including old saves with only a description) is not a licence to
    synthesize a transcript. Previously disclosed text in an old save is not overwritten.
    Unspecified discoveries for ordinary, non-opening items retain their original contract.
    """
    proposed = {(r.action_index, r.item_id) for r in decision.item_revelations}
    if len(proposed) != len(decision.item_revelations):
        raise PlanContractError("A revelation must identify one distinct source action")
    inquiries = {q.action_index for q in contract.inquiries if q.source == "document"}
    targets = {
        idx: act.subject_item_id for idx, act in enumerate(contract.actions)
        if act.subject_item_id and (act.expected_effect == "item_read" or idx in inquiries
                                    or (idx, act.subject_item_id) in proposed)
    }
    refs = set(targets.values()) | {ref for _, ref in proposed}
    if not refs:
        return decision
    rows = (await session.execute(
        select(Item.entity_id, Item.registered_text, Entity.custom_fields)
        .join(Entity, Entity.id == Item.entity_id)
        .where(Entity.campaign_id == str(campaign_id), Entity.status != "destroyed",
               Item.entity_id.in_([str(ref) for ref in refs]))
    )).all()
    sources = {
        UUID(ref): text for ref, text, meta in rows
        if is_registered_record(text, meta)
    }
    if not sources:
        return decision
    if any(ref in sources and targets.get(index) != ref for index, ref in proposed):
        raise PlanContractError("Reading a registered record requires its frozen item and source action")
    active = await revealed_item_contents(session, campaign_id)
    resolved = {index: (ref, sources[ref] or active.get(str(ref), (None, None))[0])
                for index, ref in targets.items() if ref in sources}
    success = {result.action_index for result in decision.action_outcomes if result.resolution == "auto_success"}
    reveals = [r for r in decision.item_revelations if r.item_id not in sources]
    reveals.extend(ItemContentRevelation(action_index=index, item_id=ref, content=text)
                   for index, (ref, text) in resolved.items() if text and index in success)
    no_text = {index for index, (_, text) in resolved.items() if not text and index in success}
    outcomes = [outcome.model_copy(update={
        "resolution": "blocked", "safe_mundane": False, "observable_outcome": None,
        "blocking_reason": "Точный текст документа не установлен.",
    }) if outcome.action_index in no_text else outcome for outcome in decision.action_outcomes]
    # Generic unbound prose may repeat the forged passage. Other typed actions and effects survive.
    return decision.model_copy(update={"action_outcomes": outcomes, "item_revelations": reveals,
                                       "observable_consequences": [], "character_beats": [], "narration_guidance": []})


async def revealed_item_contents(session, campaign_id: UUID) -> dict[str, tuple[str, str]]:
    """First active disclosure wins, independently of prose history and Scribe jobs.

    Undo/failed publication retires the source sequence. A later reading cannot
    overwrite a document or another document's disclosure.
    """
    rows = (await session.execute(
        select(ItemContentDisclosure.item_id, ItemContentDisclosure.content, ActionStep.id)
        .select_from(ItemContentDisclosure)
        .join(ActionStep, ActionStep.id == ItemContentDisclosure.source_step_id)
        .join(ActionSequence, ActionSequence.id == ActionStep.sequence_id)
        .join(Entity, Entity.id == ItemContentDisclosure.item_id)
        .where(Entity.campaign_id == str(campaign_id), Entity.status != "destroyed",
               ActionSequence.campaign_id == str(campaign_id),
               ActionSequence.status.in_(("prepared", "applied")), ActionStep.status == "completed")
        .order_by(ActionSequence.created_at, ActionStep.step_index)
    )).all()
    result = {}
    for item_id, content, source_id in rows:
        result.setdefault(item_id, (content, source_id))
    return result
