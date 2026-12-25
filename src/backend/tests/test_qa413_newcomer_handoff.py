"""QA-413 D-3: the hero's coin for the boy met this turn existed only in prose."""
from __future__ import annotations

from uuid import uuid4

import pytest

from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Item
from app.models.turn import TurnCreate
from app.models.turn_authority import NewcomerItemHandoff, PlannedNpcIntroduction, TurnAuthority
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_outcome_resolver import _outcome_wire_model
from app.services.turn_planner import ActionSequencePlan, ActionStepPlan
from tests.test_qa219_regressions import _world

BOY = "Уличный продавец сухарей"


async def _prepared_turn(db_session):
    cid, _, _, hero, _, letter, scene = await _world(db_session)
    item = await db_session.get(Item, str(letter))
    item.current_owner_id, item.current_location_id = str(hero), None
    await db_session.flush()
    text = "Покличу мальчонку и вложу ему письмо в ладонь."
    user = await TurnRepository(db_session).create(cid, TurnCreate(role="user", content=text, scene_id=scene))
    execution = await ActionSequenceExecutor(db_session).execute(cid, scene, user.id, ActionSequencePlan(steps=[
        ActionStepPlan(action_type="interaction", intent="Покликать мальчонку.", resolution="auto_success",
                       observable_outcome="Мальчонка подходит."),
    ]))
    authority = TurnAuthority(
        campaign_id=cid, trigger_turn_id=user.id, player_input=text, target_scene_id=scene,
        action_sequence=execution.model_dump(mode="json"),
        allowed_new_npcs=[PlannedNpcIntroduction(canonical_name=BOY, local_ref="npc:1", role="продавец сухарей",
                                                 reason="Носит сухари на продажу.")],
        newcomer_item_handoffs=[NewcomerItemHandoff(
            item_id=letter, newcomer_ref="npc:1", evidence="Мальчонка сжимает письмо в ладони.")],
    )
    return hero, item, user, execution, authority


@pytest.mark.asyncio
async def test_an_offer_to_the_person_met_this_turn_is_a_custody_receipt(db_session):
    hero, item, user, execution, authority = await _prepared_turn(db_session)
    outcome = await TurnOutcomeMaterializer(db_session).materialize(authority, source_turn_id=user.id)
    [boy] = outcome.introduced_character_ids
    assert item.current_owner_id == str(boy)
    [receipt] = authority.inventory_receipts()
    assert (receipt["item_operation"], receipt["item_result_owner_id"]) == ("give", str(boy))
    assert authority.newcomer_item_handoffs == []


@pytest.mark.asyncio
async def test_rolling_back_the_prepared_turn_returns_the_item_and_removes_the_newcomer(db_session):
    hero, item, user, execution, authority = await _prepared_turn(db_session)
    materializer = TurnOutcomeMaterializer(db_session)
    await materializer.materialize(authority, source_turn_id=user.id)
    # Production order (prepared_turn_compensation): materializations first, then the sequence.
    await materializer.rollback(user.id)
    assert await ActionSequenceExecutor(db_session).rollback_prepared(execution.sequence_id)
    await db_session.flush()
    assert item.current_owner_id == str(hero)


def test_the_handoff_channel_is_open_for_the_newcomer_when_the_hero_is_alone_with_them():
    hero, coin = str(uuid4()), uuid4()
    from app.models.item_state import ItemStateSnapshot
    wire = _outcome_wire_model(
        1, known_cast={hero: "Гать"}, present_ids={hero}, controlled_id=hero,
        handoff_states=[ItemStateSnapshot(item_id=coin, name="монета", owner_id=hero, owner_name="Гать")],
    )
    schema = wire.model_json_schema()
    assert schema["properties"]["player_item_handoffs"]["maxItems"] == 4


@pytest.mark.asyncio
async def test_the_compiled_plan_defers_the_newcomer_handoff_instead_of_dropping_it(db_session):
    from app.models.player_intent import (ActionOutcomeDecision, PlayerActionIntent, PlayerIntentContract,
                                          PlayerItemHandoff, TurnOutcomeDecision)
    from app.services.action_plan_compiler import ActionPlanCompiler

    cid, _, _, hero, _, letter, _ = await _world(db_session)
    item = await db_session.get(Item, str(letter))
    item.current_owner_id = str(hero)
    await db_session.flush()
    offer = "Вложу письмо мальчонке в ладонь."
    accepted = "Мальчонка сжимает письмо в ладони."
    decision = TurnOutcomeDecision(
        action_outcomes=[ActionOutcomeDecision(action_index=0, resolution="auto_success", observable_outcome=accepted)],
        player_item_handoffs=[PlayerItemHandoff(item_id=letter, newcomer_ref="npc:1", offer_evidence=offer,
                                                evidence=accepted, after_action_index=0)],
    )
    plan = await ActionPlanCompiler(db_session).compile(cid, PlayerIntentContract(summary=offer, actions=[
        PlayerActionIntent(action_type="interaction", intent=offer)]), decision, player_input=offer)
    assert [(h.item_id, h.newcomer_ref) for h in plan.newcomer_item_handoffs] == [(letter, "npc:1")]
    assert not any(step.inventory_operation == "give" for step in plan.action_sequence.steps)


@pytest.mark.asyncio
async def test_resolver_binds_the_newcomer_recipient_to_the_single_person_met():
    from types import SimpleNamespace

    from app.models.item_state import ItemStateSnapshot
    from app.models.player_intent import PlayerActionIntent, PlayerIntentContract
    from app.models.turn import ChatMessage
    from app.services.turn_outcome_resolver import TurnOutcomeResolver

    hero, coin = uuid4(), uuid4()
    offer = "Покличу мальчонку и вложу монету ему в ладонь."

    class Router:
        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate({
                "action_outcomes": [{"action_index": 0, "resolution": "auto_success", "safe_mundane": True,
                                     "npc_response": "accepted", "observable_outcome": "Мальчонка подходит."}],
                "npc_introductions": [{
                    "cast_id": "newcomer", "canonical_name": BOY, "role": "продавец сухарей", "reason": "Подошёл на оклик.",
                    "description": "Худой мальчонка с корзинкой сухарей на сгибе локтя.",
                    "appearance": "Вихрастый, в латаной рубахе, босой, с цепким взглядом.",
                }],
                "player_item_handoffs": [{"item_id": str(coin), "recipient_id": "newcomer",
                                          "offer_evidence": "вложу монету ему в ладонь",
                                          "evidence": "Мальчонка сжимает монету.", "after_action_index": 0}],
                "observable_consequences": ["Мальчонка сжимает монету."],
            }).model_dump(mode="json")

    from app.services.planning_context import ITEM_POSITIONS_HEADER

    coin_state = ItemStateSnapshot(item_id=coin, name="монета", owner_id=hero, owner_name="Гать")
    context = "\n".join([
        "Пристань.", f"Controlled character: {hero}", f"Physically present characters: Гать [id={hero}]",
        ITEM_POSITIONS_HEADER, coin_state.model_dump_json(),
    ])
    decision = await TurnOutcomeResolver(Router()).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content=context)], offer,
        PlayerIntentContract(summary=offer, actions=[PlayerActionIntent(action_type="interaction", intent=offer)]),
        known_cast={str(hero): "Гать"},
    )
    assert [(h.item_id, h.recipient_id, h.newcomer_ref) for h in decision.player_item_handoffs] == [
        (coin, None, decision.npc_introductions[0].local_ref)]
