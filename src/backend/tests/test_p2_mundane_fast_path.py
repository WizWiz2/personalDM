"""P2 fast path: one planner call when the intent call already typed the certain result of one ordinary act."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.player_intent import ActionOutcomeDecision, PlayerActionIntent, PlayerIntentContract, TurnOutcomeDecision
from app.models.turn import ChatMessage
from app.services.player_intent_interpreter import is_mundane_contract
from app.services.turn_intent_pipeline import TurnIntentPlanningPipeline
from app.services.world_momentum_service import WorldMomentumService
from tests.test_qa219_regressions import _world

RESULT = "Вера садится на скамью у окна."


def _act(hero, **extra):
    return {"evidence_quote": "Сажусь на скамью", "contribution_kind": "world_action", "actor_id": str(hero),
            "intent": "Сесть на скамью.", "action_type": "other", "spatial_effect": "local",
            "subject_item_id": None, "expected_effect": "ordinary", **extra}


@pytest.mark.asyncio
@pytest.mark.product_contract
@pytest.mark.parametrize("case", ["mundane", "world_due", "speech_to_npc", "no_result"])
async def test_one_ordinary_act_skips_the_outcome_call_only_when_nothing_else_is_in_play(
    db_session, monkeypatch, case,
):
    cid, _, _, hero, npc, _, _ = await _world(db_session)
    text = "Сажусь на скамью."
    context = [ChatMessage(role="system", content=(
        f"Controlled character: {hero}\nPhysically present characters: Вера [id={hero}], Алиса [id={npc}]"
    ))]
    outcome_calls = []

    async def generate_json(provider, selection, messages, *, response_model, **kwargs):
        if response_model.__name__ != "PlayerIntentContractDraft":
            raise AssertionError("Unexpected second model call")
        payload = {}
        if "stated_act_entries" in response_model.model_fields:  # fixture not about coverage
            payload["stated_act_entries"] = dict.fromkeys(
                response_model.model_fields["stated_act_entries"].annotation.model_fields, 0)
        return response_model.model_validate({
            **payload, "summary": text, "actions": [_act(hero)],
            "addressed_response_requested": case == "speech_to_npc",
            "addressed_character_name": "Алиса" if case == "speech_to_npc" else None,
            "mundane_result": None if case == "no_result" else {"observable_outcome": RESULT},
        }).model_dump(mode="json")

    monkeypatch.setattr(WorldMomentumService, "snapshot", AsyncMock(return_value={
        "sources": [{"thread_id": "thread_0", "source": "Доставить письмо."}] if case == "world_due" else [],
        "pressure_due": case == "world_due",
    }))
    pipeline = TurnIntentPlanningPipeline(db_session, SimpleNamespace(generate_json=generate_json))

    async def resolve(*args, **kwargs):
        outcome_calls.append(args)
        return TurnOutcomeDecision(observable_consequences=["Внешний исход."], action_outcomes=[
            ActionOutcomeDecision(action_index=0, resolution="auto_success", observable_outcome="Внешний исход.")])
    pipeline._outcomes.resolve = resolve

    plan, metadata = await pipeline.plan(
        campaign_id=cid, user_input=text, context_messages=context, selection=SimpleNamespace(),
    )
    if case == "mundane":
        assert metadata["outcome_owner"] == "combined_mundane" and outcome_calls == []
        assert plan.observable_consequences == [RESULT]
        [step] = plan.action_sequence.steps
        assert step.observable_outcome == RESULT
    else:
        assert metadata["outcome_owner"] == "external_resolver" and len(outcome_calls) == 1


def test_only_one_ordinary_own_act_is_mundane():
    act = PlayerActionIntent(action_type="other", intent="Сесть на скамью.")
    assert is_mundane_contract(PlayerIntentContract(summary="ход", actions=[act]))
    for contract in (
        PlayerIntentContract(summary="ход", actions=[act, act]),
        PlayerIntentContract(summary="ход", actions=[act.model_copy(update={"action_type": "observation"})]),
        PlayerIntentContract(summary="ход", actions=[act.model_copy(update={"expected_effect": "presence_check"})]),
        PlayerIntentContract(summary="ход", actions=[act], time_advance="evening"),
        PlayerIntentContract(summary="ход", actions=[act], world_state_question=True),
        PlayerIntentContract(summary="ход", actions=[]),
    ):
        assert not is_mundane_contract(contract)


def test_only_controlled_actor_is_injected_and_multiple_actors_stay_closed():
    from uuid import uuid4
    from pydantic import ValidationError
    from app.services.player_intent_interpreter import _intent_wire_model
    hero, npc = str(uuid4()), str(uuid4())
    def wire(others):
        return _intent_wire_model([ChatMessage(role="system", content=(
            f"Controlled character: {hero}\nPhysically present characters: Вера [id={hero}]{others}"
        ))])
    solo = wire("")
    act = _act(hero)
    act.pop("actor_id")
    data = {"summary": RESULT, "actions": [act]}
    assert solo.model_validate(data).actions[0].actor_id == hero
    assert all("actor_id" not in variant.get("properties", {})
               for variant in solo.model_json_schema()["$defs"].values())
    act["actor_id"] = npc
    with pytest.raises(ValidationError):
        solo.model_validate(data)
    shared = wire(f", Алиса [id={npc}]")
    assert shared.model_validate(data).actions[0].actor_id == npc
    act.pop("actor_id")
    with pytest.raises(ValidationError):
        shared.model_validate(data)


@pytest.mark.asyncio
@pytest.mark.product_contract
@pytest.mark.parametrize("case", ["pending", "pressure", "deadline", "speech", "actions"])
async def test_choice_only_skips_world_resolution_without_executing_the_hero(db_session, monkeypatch, case):
    cid, _, _, hero, npc, _, _ = await _world(db_session)
    context = [ChatMessage(role="system", content=(
        f"Controlled character: {hero}\nPhysically present characters: Вера [id={hero}], Алиса [id={npc}]"
    ))]
    contract = PlayerIntentContract(
        summary="Выбери за меня.", pending_player_choice="Что ответить?",
        spoken_contributions=["Подожди."] if case == "speech" else [],
        actions=[PlayerActionIntent(action_type="other", intent="Встать.")] if case == "actions" else [],
    )
    monkeypatch.setattr(WorldMomentumService, "snapshot", AsyncMock(return_value={
        "sources": [{"thread_id": "thread_0", "source": "Письмо."}] if case == "pressure" else [],
        "pressure_due": case == "pressure",
        "automatic_deadline": {"thread_id": "thread_0"} if case == "deadline" else None,
    }))
    pipeline = TurnIntentPlanningPipeline(db_session, SimpleNamespace())
    pipeline._intent.interpret = AsyncMock(return_value=contract)
    pipeline._outcomes.resolve = AsyncMock(return_value=TurnOutcomeDecision(
        action_outcomes=[ActionOutcomeDecision(action_index=0, resolution="auto_success",
                          observable_outcome="Вера встаёт.")] if case == "actions" else []))
    plan, audit = await pipeline.plan(campaign_id=cid, user_input=contract.summary,
                                       context_messages=context, selection=SimpleNamespace())
    assert plan.narration_policy.pending_player_choice == contract.pending_player_choice
    if case == "pending":
        assert not plan.action_sequence.steps and not plan.observable_consequences
        pipeline._outcomes.resolve.assert_not_awaited()
        assert audit["outcome_owner"] == "pending_choice"
    else:
        pipeline._outcomes.resolve.assert_awaited_once()


def test_mundane_cannot_skip_spoken_contributions():
    assert not is_mundane_contract(PlayerIntentContract(
        summary="Жестикулирую и говорю.", spoken_contributions=["Стой."],
        actions=[PlayerActionIntent(action_type="other", intent="Поднять руку.")]))
