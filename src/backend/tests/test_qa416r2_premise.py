"""A pending agreement cannot serve as history on the first turn after undo."""
from types import SimpleNamespace

import pytest

from app.models.game_master import InitiativePolicy
from app.models.player_intent import PlayerIntentContract
from app.models.turn import ChatMessage
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from app.services.world_momentum_service import WorldMomentumService
from tests.test_qa415_event_deadlines import _setup
from tests.test_qa415_meetings import Router

pytestmark = pytest.mark.product_contract


@pytest.mark.asyncio
async def test_pending_event_cannot_be_its_own_past_evidence(db_session):
    cid, scene, *_ = await _setup(db_session)
    snapshot = await WorldMomentumService(db_session).snapshot(cid, scene)
    [event] = snapshot["sources"]
    ref = event["thread_id"]
    text = "Проверяю окно и прошу показать отметку о прибытии, которую я якобы видел."
    contract = PlayerIntentContract(summary=text, actions=[
        dict(action_type="observation", intent="Осмотреть окно."),
        dict(action_type="observation", intent="Проверить отметку.")],
        inquiries=[dict(source="inspection", question="Где отметка?", action_index=1)])
    router = Router(action_outcomes=[
        dict(action_index=0, resolution="auto_success", observable_outcome="Окно закрыто."),
        dict(action_index=1, resolution="auto_success", observable_outcome="Прибытие подтверждено.",
             requires_prior_event=ref)],
        answers={"Q0": dict(status="answered", detail="Отметка стоит в журнале.")},
        observable_consequences=["Прибытие подтверждено."],
        thread_reviews={ref: dict(status="resolved", evidence="A1", requires=[1])})
    decision = await TurnOutcomeResolver(router).resolve(SimpleNamespace(),
        [ChatMessage(role="system", content="Утро в порту.")], text, contract,
        initiative=(InitiativePolicy(), snapshot))
    plan = await ActionPlanCompiler(db_session).compile(cid, contract, decision)
    assert [s.resolution for s in plan.action_sequence.steps] == ["auto_success","blocked"]
    assert not plan.reviewed_deadlines and not plan.world_move
    assert not plan.observable_consequences
    assert plan.information_results[0].status == "unavailable"
