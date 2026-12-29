"""A first pickup establishes the item's identity before travel and later placement."""
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.db.tables import Campaign, Entity, Item
from app.models.player_intent import PlayerIntentContract, TurnOutcomeDecision
from app.models.turn import ChatMessage
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.providers.llm_provider import LLMProvider
from app.services.player_intent_interpreter import (
    PlayerIntentContractDraft, _intent_wire_model, normalize_intent_draft,
)
from app.services.turn_outcome_resolver import _outcome_wire_model
from tests.test_qa223_regressions import _execute
from tests.test_qa416_strict_outcome import _check_refs
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.product_contract


def test_intent_can_address_one_found_object_by_source_before_it_has_an_id():
    hero = str(uuid4())
    wire = _intent_wire_model([ChatMessage(role="system", content=(
        f"Controlled character: {hero}\nPhysically present characters: Ирма [id={hero}]"))])
    common = dict(contribution_kind="world_action", actor_id=hero, evidence_quote="Беру свёрток.")
    take = dict(**common, action_type="interaction", intent="Взять свёрток.", spatial_effect="local",
                expected_effect="item_pickup")
    place = dict(**common, action_type="inventory", inventory_operation="place", intent="Положить на стол.",
                 produced_item_action_index=0, produced_item_ordinal=0, item_placement_detail="на столе")
    _check_refs(LLMProvider._strict_schema(LLMProvider._compact_schema(wire.model_json_schema())))
    data = wire.model_validate(dict(summary="Перекладываю свёрток.", actions=[take, place]))
    draft = PlayerIntentContractDraft.model_validate(data.model_dump(mode="json"))
    actions = normalize_intent_draft(draft, draft.summary).actions
    assert actions[0].expected_effect == "item_pickup"
    assert actions[1].produced_item_action_index == 0
    with pytest.raises(ValidationError):
        wire.model_validate(dict(summary=draft.summary, actions=[take, dict(place, produced_item_ordinal=1)]))
    for invalid in (dict(take, expected_effect="ordinary"), dict(take, subject_item_id=str(uuid4()))):
        with pytest.raises(ValidationError):
            wire.model_validate(dict(summary="Перекладываю свёрток.", actions=[invalid, place]))


def test_successful_pickup_requires_exactly_one_new_object_in_custody():
    wire = _outcome_wire_model(1, required_effects={0: "item_pickup"})
    found = dict(canonical_name="Свёрток", evidence="Поднят свёрток.", after_action_index=0, owned_by_player=True)

    def parse(items):
        return wire.model_validate(dict(action_outcomes=[dict(action_index=0, resolution="auto_success",
            observable_outcome="Свёрток в руках.")], item_introductions=items))
    assert parse([found]).item_introductions[0].owned_by_player
    for invalid in ([], [found, found], [dict(found, owned_by_player=False)]):
        with pytest.raises(ValidationError):
            parse(invalid)


@pytest.mark.asyncio
@pytest.mark.parametrize("place", [True, False])
async def test_pickup_travel_and_placement_follow_one_identity_and_undo(file_db, place):
    async with file_db() as session:
        cid, scene, _, _, pier = await _world(session)
        hero = (await session.get(Campaign, str(cid))).player_character_id
        actions = [dict(action_type="interaction", intent="Беру свёрток.", expected_effect="item_pickup"),
                   dict(action_type="movement", intent="Иду к причалу.", destination_location_id=pier,
                        destination_location="Пристань")]
        if place:
            actions.append(dict(action_type="inventory", intent="Кладу на скамью.", inventory_operation="place",
                produced_item_action_index=0, produced_item_ordinal=0, item_placement_detail="на скамье"))
        contract = PlayerIntentContract(summary="Беру свёрток и выхожу.", actions=actions)
        decision = TurnOutcomeDecision(action_outcomes=[dict(action_index=i, resolution="auto_success",
            safe_mundane=True, observable_outcome=a["intent"]) for i, a in enumerate(actions)],
            item_introductions=[dict(canonical_name="Свёрток", evidence="Рем берёт свёрток.",
                                     owned_by_player=True, after_action_index=0)])
        report = await _execute(session, cid, scene, contract, decision)
        assert report.completed_steps == len(actions)
        [created] = report.steps[0].created_items
        item_id = str(created["item_id"])
        assert str(created["item_result_owner_id"]) == str(hero)
        if place:
            assert str(report.steps[-1].item_id) == item_id
            assert str(report.steps[-1].item_previous_owner_id) == str(hero)
        await ActionSequenceExecutor(session).mark_applied(report.sequence_id)
        await session.commit()
    async with file_db() as session:
        item = await session.get(Item, item_id)
        assert (item.current_owner_id, item.current_location_id) == (
            (None, str(pier)) if place else (str(hero), None))
        await ActionSequenceExecutor(session).undo_applied(report.sequence_id)
        await session.commit()
    async with file_db() as session:
        assert await session.get(Entity, item_id) is None
