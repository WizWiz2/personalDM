"""K1.3b: world facts are written by the typed outcome into TE2, keyed by subject and slot ID."""
from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.db.repositories.turn_repo import TurnRepository
from app.db.truth_engine_table import FluentAssertion, SemanticType
from app.models.player_intent import PlayerIntentContract
from app.models.truth_engine import SemanticTypeCreate
from app.models.turn import ChatMessage, TurnCreate
from app.models.turn_authority import FactClaim, FactSlotDefinition, TurnAuthority
from app.models.fact_types import OUTCOME_FACT_TYPES
from app.services.outcome_fact_ledger import OutcomeFactLedger, ensure_fact_types, fact_slot_catalog
from app.services.truth_engine import SemanticTypeRegistry
from app.services.truth_engine_receipts import CORE_ENTITY_LOCATION
from app.services.turn_outcome_resolver import TurnOutcomeResolver, _outcome_wire_model
from app.services.turn_undo_service import TurnUndoService
from tests.test_qa219_regressions import _world


async def _publish(db_session, cid, scene, text, facts):
    turns = TurnRepository(db_session)
    user = await turns.create(cid, TurnCreate(role="user", content=text, scene_id=scene))
    assistant = await turns.create(cid, TurnCreate(
        role="assistant", content="Ответ мастера.", scene_id=scene, parent_turn_id=user.id))
    authority = TurnAuthority(campaign_id=cid, trigger_turn_id=user.id, player_input=text,
                              target_scene_id=scene, established_facts=facts)
    written = await OutcomeFactLedger(db_session).record(authority, assistant.id)
    await db_session.commit()
    return written


async def _current(db_session, cid) -> list[tuple[str, str, object]]:
    rows = (await db_session.execute(select(FluentAssertion).where(
        FluentAssertion.campaign_id == str(cid), FluentAssertion.is_current.is_(True)))).scalars()
    return sorted((row.subject_entity_id, row.semantic_type_id, json.loads(row.value_json)) for row in rows)


async def _slot(db_session, cid, label="Состояние двери") -> UUID:
    return await SemanticTypeRegistry(db_session).create(cid, SemanticTypeCreate(
        kind="fluent", canonical_label=label, description="Открыта ли дверь и чем заперта."))


@pytest.mark.asyncio
async def test_a_fact_supersedes_by_slot_id_and_undo_restores_the_previous_value(db_session):
    cid, room, _, _, npc, _, scene = await _world(db_session)
    door = await _slot(db_session, cid)
    claim = dict(subject_entity_id=room, subject_name="комната", semantic_type_id=door, slot_label="дверь")

    await _publish(db_session, cid, scene, "Запираю дверь.", [FactClaim(**claim, value="заперта на засов")])
    assert await _current(db_session, cid) == [(str(room), str(door), "заперта на засов")]

    # The same key with a new value replaces it: identity is the slot ID, never the wording.
    await _publish(db_session, cid, scene, "Выбиваю дверь.", [FactClaim(**claim, value="выбита")])
    assert await _current(db_session, cid) == [(str(room), str(door), "выбита")]

    assert await TurnUndoService(db_session).undo_last_pair(cid)
    assert await _current(db_session, cid) == [(str(room), str(door), "заперта на засов")]


@pytest.mark.asyncio
async def test_a_new_slot_gets_a_type_id_and_engine_owned_slots_are_refused(db_session):
    cid, room, _, _, npc, _, scene = await _world(db_session)
    location = (await db_session.execute(select(SemanticType).where(
        SemanticType.campaign_id == str(cid), SemanticType.system_key == CORE_ENTITY_LOCATION))).scalar_one_or_none()
    if location is None:
        location = SemanticType(campaign_id=str(cid), system_key=CORE_ENTITY_LOCATION, kind="fluent",
                                canonical_label="Entity location", description="Engine-owned position.")
        db_session.add(location)
        await db_session.flush()

    written = await _publish(db_session, cid, scene, "Бью Алису.", [
        FactClaim(subject_entity_id=npc, subject_name="Алиса", slot_label="рана", value="рассечена бровь",
                  new_slot=FactSlotDefinition(label="Рана", description="Свежая телесная травма персонажа.")),
        FactClaim(subject_entity_id=npc, subject_name="Алиса", slot_label="позиция", value=str(room),
                  semantic_type_id=UUID(location.id)),
        FactClaim(subject_entity_id=uuid4(), subject_name="чужой", slot_label="рана", value="нет",
                  new_slot=FactSlotDefinition(label="Рана", description="Свежая телесная травма персонажа.")),
    ])
    assert written == 1
    [(subject, slot_id, value)] = await _current(db_session, cid)
    assert (subject, value) == (str(npc), "рассечена бровь")
    offered = [slot["semantic_type_id"] for slot in (await fact_slot_catalog(db_session, cid)).values()]
    assert offered[-1] == slot_id and location.id not in offered


@pytest.mark.asyncio
async def test_the_closed_fact_type_catalog_is_offered_without_positions_or_custody(db_session):
    cid, *_ = await _world(db_session)
    types = await ensure_fact_types(db_session, cid)
    assert await ensure_fact_types(db_session, cid) == types  # seeded once per campaign

    offered = [slot["semantic_type_id"] for slot in (await fact_slot_catalog(db_session, cid)).values()]
    assert offered == [types[type_id] for type_id in OUTCOME_FACT_TYPES]
    assert types["location"] not in offered and types["holder"] not in offered
    assert types["legacy_note"] not in offered


def test_fact_claims_choose_subjects_and_slots_only_from_the_catalog():
    cast, place = str(uuid4()), str(uuid4())
    slots = {"S1": {"semantic_type_id": str(uuid4()), "label": "дверь", "description": "d", "cardinality": "single"}}
    wire = _outcome_wire_model(0, known_cast={cast: "Алиса"}, known_places=(place,), fact_slots=slots)
    base = {"action_outcomes": [], "npc_introductions": [], "observable_consequences": ["Дверь хлопает."]}

    draft = wire.model_validate({**base, "established_facts": [{"subject": place, "slot": "S1", "value": "заперта"}]})
    assert [(item.subject, item.slot) for item in draft.established_facts] == [(place, "S1")]
    for bad in ({"subject": str(uuid4()), "slot": "S1", "value": "x"},
                {"subject": cast, "slot": "S9", "value": "x"},
                {"subject": cast, "slot": "new", "value": "x"},
                {"subject": cast, "slot": "S1", "value": "x",
                 "new_slot": {"label": "Рана", "description": "Свежая травма."}}):
        with pytest.raises(ValidationError):
            wire.model_validate({**base, "established_facts": [bad]})
    # Without a cast/place catalog there is nothing a fact could be about.
    assert _outcome_wire_model(0).model_json_schema()["properties"]["established_facts"]["maxItems"] == 0


@pytest.mark.asyncio
async def test_resolver_binds_fact_claims_to_entity_and_slot_ids():
    cast, door = uuid4(), uuid4()
    slots = {"S1": {"semantic_type_id": str(door), "label": "дверь", "description": "d", "cardinality": "single"}}

    class Router:
        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate({
                "npc_introductions": [], "action_outcomes": [], "observable_consequences": ["Алиса кивает."],
                "established_facts": [
                    {"subject": str(cast), "slot": "S1", "value": " заперта "},
                    {"subject": str(cast), "slot": "S1", "value": "открыта"},
                    {"subject": str(cast), "slot": "new", "value": "должна герою",
                     "new_slot": {"label": "Долг", "description": "Кому и что персонаж должен."}},
                ],
            }).model_dump(mode="json")

    decision = await TurnOutcomeResolver(Router()).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content="Комната.")], "Алиса, запри дверь.",
        PlayerIntentContract(summary="Прошу Алису."), known_cast={str(cast): "Алиса"}, fact_slots=slots,
    )
    assert [(fact.subject_entity_id, fact.subject_name, fact.semantic_type_id, fact.slot_label, fact.value)
            for fact in decision.established_facts] == [
        (cast, "Алиса", door, "дверь", "заперта"), (cast, "Алиса", None, "Долг", "должна герою")]


def test_each_kind_of_change_has_one_channel():
    """QA-411 K-4/K-2: a debt or promise went into facts, so neither relationships nor threads saw it."""
    from app.services.turn_outcome_resolver import _OUTCOME_PROMPT

    assert "agreement" not in OUTCOME_FACT_TYPES
    assert "allegiance" not in OUTCOME_FACT_TYPES
    prompt = " ".join(_OUTCOME_PROMPT.split())
    assert "owes the hero" not in prompt
    assert "A promise, errand or pending agreement is a thread" in prompt
    assert "A bond between two people (a debt, an alliance, a rivalry) is a relationship" in prompt
    # QA-412 N-1: a debt is a relationship plus the thread of its deadline; both end together.
    assert "review the thread of that same matter resolved" in prompt
