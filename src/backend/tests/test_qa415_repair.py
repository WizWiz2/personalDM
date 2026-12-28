"""D41: preserve evidence boundaries between executed actions, positions and identities."""
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Character
from app.models.player_intent import ActionOutcomeDecision, PlayerActionIntent, PlayerIntentContract, TurnOutcomeDecision
from app.models.turn import TurnCreate
from app.models.turn_authority import TurnAuthority
from app.providers.llm_provider import LLMProvider
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_authority_validator import TurnAuthorityValidator, findings_model
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced


def _judge(auth, candidate, **claims):
    wire = findings_model(auth, candidate)
    LLMProvider._strict_schema(LLMProvider._compact_schema(wire.model_json_schema()))
    data = wire.model_validate(claims).model_dump()
    return TurnAuthorityValidator._interpret(auth, candidate, data)


@pytest.mark.asyncio
async def test_local_motion_keeps_its_receipt_but_cannot_authorize_a_journey(file_db):
    async with file_db() as session:
        cid, scene, npc, hall, pier = await _world(session)
        text = "Перехожу от окна к стойке и смотрю на часы."
        contract = PlayerIntentContract(summary=text, actions=[
            PlayerActionIntent(action_type="movement", intent="Подойти к стойке.",
                               destination_location_id=hall, destination_location="Зал"),
            PlayerActionIntent(action_type="observation", intent="Посмотреть на часы."),
        ])
        decision = TurnOutcomeDecision(resolution="sequence", action_outcomes=[
            ActionOutcomeDecision(action_index=i, resolution="auto_success", safe_mundane=True,
                                  observable_outcome=outcome)
            for i, outcome in enumerate(("Ирма отошла от окна к стойке.", "Часы показывают полдень."))
        ])
        plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
        user = await TurnRepository(session).create(cid, TurnCreate(role="user", content=text, scene_id=scene))
        executor = ActionSequenceExecutor(session)
        report = await executor.execute(cid, scene, user.id, plan.action_sequence)
        await executor.mark_applied(report.sequence_id)
        await session.commit()

    async with file_db() as check:
        report = await ActionSequenceExecutor(check).get(report.sequence_id)
        move, look = report.steps
        assert move.action_type == "local_movement" and move.transition_id is None
        assert move.source_location_id == move.target_location_id == look.source_location_id == hall
        assert look.status == "completed" and report.final_scene_id == scene
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        auth = await TurnAuthorityService(check).build(
            campaign_id=cid, trigger_turn_id=user.id, player_input=text, source_scene_id=scene,
            target_scene_id=scene, plan=plan, acting_character_id=None)
        hero = auth.player_character_id
        for who in (hero, npc):
            assert (await check.get(Character, str(who))).current_location_id == str(hall)
        assert not auth.has_location_change_authority()
        step = auth.validator_payload()["executed_steps"][0]
        assert step["within_location_id"] == str(hall)
        assert auth.repair_payload()["executed_steps"][0] == step
        claim = {"sentence": "S0", "within_step": "A0", "actor_id": str(hero)}
        assert _judge(auth, move.observable_outcome, location_change_claims=[claim]).verdict == "pass"
        for bad in (dict(claim, within_step="A1"), dict(claim, actor_id=str(npc))):
            with pytest.raises(ValidationError):
                _judge(auth, move.observable_outcome, location_change_claims=[bad])
        trip = "Из зала Ирма направилась на пристань."
        rejection = _judge(auth, trip, location_change_claims=["S0"])
        assert [v.violation_type for v in rejection.violations] == ["invalid_movement"]
        from app.services.narration_publication_guard import NarrationPublicationGuard
        frame = NarrationPublicationGuard.stationary_retry(auth, rejection)
        assert frame["executed_steps"][0] == step
        assert _judge(auth, trip, location_change_claims=[claim], violations=[
            {"violation_type": "invalid_movement", "sentence": "S0"}]).verdict == "repair_required"


@pytest.mark.parametrize("status,origin", [("blocked", True), ("completed", False)])
def test_a_failed_or_unlocated_step_is_no_local_movement_authority(status, origin):
    place, hero = str(uuid4()), uuid4()
    auth = TurnAuthority(campaign_id=uuid4(), trigger_turn_id=uuid4(), player_character_id=hero,
        player_input="Подхожу к стойке.", action_sequence={"steps": [{
            "status": status, "action_type": "local_movement", "source_location_id": place if origin else None,
            "target_location_id": place if origin else None,
        }]})
    assert "within_location_id" not in auth.executed_steps()[0]
    with pytest.raises(ValidationError):
        _judge(auth, "Ирма вышла.", location_change_claims=[
            {"sentence": "S0", "within_step": "A0", "actor_id": str(hero)}])
