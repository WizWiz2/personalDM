"""P4. A new destination can be profiled in the result that permits this move."""
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from app.db.repositories.location_repo import LocationRepository
from app.db.repositories.turn_repo import TurnRepository
from app.models.player_intent import PlayerIntentContract, TurnOutcomeDecision
from app.models.turn import ChatMessage, TurnCreate
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.turn_intent_pipeline import TurnIntentPlanningPipeline
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from tests.test_action_plan_compiler import _success
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced
STUDIO = dict(name="Мастерская", resident_role="гончар",
              profile="На полках у глухой стены выстроились расписные кувшины. У окна стоит гончарный круг, рядом сохнут миски.")
HALLWAY = dict(name="Галерея", resident_role=None,
               profile="Узкое помещение со скрипучими полами тянется вдоль стены. Слева тускло блестят три высоких окна.")


class Router:
    def __init__(self, draft):
        self.draft = draft
        self.calls = 0

    async def generate_json(self, *args, response_model, **kwargs):
        self.calls += 1
        args[0].last_telemetry = {"duration_ms": 25 * self.calls}
        data = self.draft if self.calls == 1 else {"patches": [{"action_index": 0, **HALLWAY}]}
        return response_model.model_validate(data).model_dump(mode="json")


def _move(parent, name):
    return dict(action_type="movement", intent=f"Иду в {name}.", destination_location=name,
                destination_parent_location_id=parent)


@pytest.mark.asyncio
@pytest.mark.product_contract
@pytest.mark.parametrize("ordinary", [True, False])
async def test_new_place_is_compiled_and_executed_without_a_separate_profile_request(file_db, ordinary):
    async with file_db() as session:
        cid, scene, _, hall, _ = await _world(session)
        move = _move(hall, "мастерскую")
        contract = PlayerIntentContract(summary=move["intent"], actions=[move],
                                        addressed_response_requested=not ordinary)
        data = ({"obstacles": [dict(action_index=0, blocking_reason=None, evidence_quote=None)]}
                if ordinary else {"action_outcomes": [_success(0).model_dump(exclude_none=True)],
                                  "observable_consequences": ["Вход свободен."]})
        router = Router({**data, "destination_profiles": {"step_0": STUDIO}})
        pipeline = TurnIntentPlanningPipeline(session, router)

        async def interpret(*args, **kwargs):
            return contract

        pipeline._intent.interpret = interpret
        plan, telemetry = await pipeline.plan(campaign_id=cid, user_input=contract.summary,
            selection=SimpleNamespace(), context_messages=[ChatMessage(role="system", content="Зал.")])
        [step] = plan.action_sequence.steps
        assert step.transition.destination_location == STUDIO["name"]
        assert step.transition.destination_resident_role == STUDIO["resident_role"]
        assert router.calls == 1
        assert len(telemetry["outcome_audit"]) == 1
        assert telemetry["outcome_audit"][0]["telemetry"]["duration_ms"] == 25
        user = await TurnRepository(session).create(cid, TurnCreate(role="user", content=contract.summary, scene_id=scene))
        report = await ActionSequenceExecutor(session).execute(cid, scene, user.id, plan.action_sequence)
        assert report.steps[0].status == "completed"
        await session.commit()
    async with file_db() as session:
        places = await LocationRepository(session).list_by_campaign(cid)
        [studio] = [p for p in places if p.canonical_name == STUDIO["name"]]
        assert studio.parent_location_id == hall


@pytest.mark.asyncio
async def test_only_the_malformed_profile_is_retried_and_index_binding_survives_reordering(db_session):
    cid, _, _, hall, _ = await _world(db_session)
    contract = PlayerIntentContract(summary="Иду через галерею в мастерскую.",
        actions=[_move(hall, "галерею"), _move(hall, "мастерскую")], addressed_response_requested=True)
    router = Router({"action_outcomes": [_success(i).model_dump(exclude_none=True) for i in (1, 0)],
                     "observable_consequences": ["Проход открыт."],
                     "destination_profiles": {"step_0": {**HALLWAY, "profile": "Мало."}, "step_1": STUDIO}})
    resolver = TurnOutcomeResolver(router)
    decision = await resolver.resolve(SimpleNamespace(), [], contract.summary, contract)
    missing = await ActionPlanCompiler(db_session).missing_destination_profiles(cid, contract, decision)
    assert [m.action_index for m in missing] == [0]
    repaired = await resolver.enrich_destination_profiles(SimpleNamespace(), contract.summary, decision, missing)
    assert {o.action_index: o.destination.name for o in repaired.action_outcomes} == {0: "Галерея", 1: "Мастерская"}
    assert router.calls == 2
    assert [a["telemetry"]["duration_ms"] for a in resolver.audit] == [25, 50]


@pytest.mark.asyncio
async def test_return_and_known_destination_do_not_request_profiles_or_reload_the_world(db_session):
    cid, _, _, hall, pier = await _world(db_session)
    contract = PlayerIntentContract(summary="Выхожу на пристань и возвращаюсь.", actions=[
        dict(action_type="movement", intent="Выхожу.", destination_location="Пристань", destination_location_id=pier),
        dict(action_type="movement", intent="Возвращаюсь.", return_to_action_index=0)])
    statements = []
    def capture(*args):
        statements.append(args[2])
    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        missing = await ActionPlanCompiler(db_session).missing_destination_profiles(
            cid, contract, TurnOutcomeDecision(action_outcomes=[_success(0), _success(1)]))
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert missing == []
    assert statements == []


@pytest.mark.asyncio
async def test_profile_cannot_unlock_a_blocked_trip_or_override_a_known_place(db_session):
    from app.providers.llm_provider import LLMProvider
    from app.services.turn_outcome_resolver import _travel_wire_model, _with_profiles

    cid, _, _, hall, pier = await _world(db_session)
    actions = [dict(action_type="movement", intent="Выхожу.", destination_location="Пристань",
                    destination_location_id=pier), _move(hall, "мастерскую")]
    contract = PlayerIntentContract(summary="Выхожу.", actions=actions)
    wire = _with_profiles(_travel_wire_model(2), contract.new_destination_indices)
    strict = LLMProvider._strict_schema(LLMProvider._compact_schema(wire.model_json_schema()))
    assert strict["$defs"]["NewDestinations"]["required"] == ["step_1"]
    router = Router({"obstacles": [dict(action_index=0, blocking_reason=None, evidence_quote=None),
        dict(action_index=1, blocking_reason="Двери заперты.", evidence_quote="Двери заперты.")],
        "destination_profiles": {"step_1": STUDIO}})
    decision = await TurnOutcomeResolver(router).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content="Двери заперты.")], contract.summary, contract)
    assert [(o.resolution, o.destination) for o in decision.action_outcomes] == [
        ("auto_success", None), ("blocked", None)]
    assert not await ActionPlanCompiler(db_session).missing_destination_profiles(cid, contract, decision)
