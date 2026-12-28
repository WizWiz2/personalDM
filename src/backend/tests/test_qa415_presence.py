"""D42 — scene membership is historical, current location belongs to the character."""
import pytest

from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Character
from app.models.character import CharacterCreate
from app.models.player_intent import PlayerIntentContract, TurnOutcomeDecision
from app.models.turn import TurnCreate
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.presence_service import PresenceService
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_intent_pipeline import TurnIntentPlanningPipeline
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced


def _trip(pier):
    return dict(action_type="movement", intent="Выхожу к пристани.", movement_method="ordinary",
                destination_location_id=pier, destination_location="Пристань")


def _success(index, text):
    return dict(action_index=index, resolution="auto_success", safe_mundane=True, observable_outcome=text)


async def _execute(session, cid, scene, contract, decision):
    plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
    user = await TurnRepository(session).create(cid, TurnCreate(
        role="user", content=contract.summary, scene_id=scene))
    executor = ActionSequenceExecutor(session)
    report = await executor.execute(cid, scene, user.id, plan.action_sequence)
    assert report.final_scene_id != scene and report.steps[0].status == "completed"
    plan.scene_transition.execution_report = report.model_dump(mode="json")
    await executor.mark_applied(report.sequence_id)
    return await TurnAuthorityService(session).build(
        campaign_id=cid, trigger_turn_id=user.id, player_input=contract.summary, source_scene_id=scene,
        target_scene_id=report.final_scene_id, plan=plan, acting_character_id=None)


@pytest.mark.asyncio
async def test_first_visit_after_world_move_agrees_with_presence_check_and_hides_unknown_people(file_db):
    async with file_db() as session:
        cid, scene, npc, hall, pier = await _world(session)
        await SceneRepository(session).add_participant(scene, npc)
        await PresenceService(session).move_to_location(cid, npc, pier, expected_origin=hall)
        hidden = await EntityRepository(session).create_character(cid, CharacterCreate(
            canonical_name="Незнакомец", current_location_id=pier))
        contract = PlayerIntentContract(summary="Иду к причалу и оглядываюсь.", actions=[
            _trip(pier), dict(action_type="observation", intent="Кто здесь?", expected_effect="presence_check")])
        cast = await TurnIntentPlanningPipeline(session, None)._destination_cast(
            cid, contract, {str(pier): "Пристань"})
        assert cast == {"Пристань": ["Йонас"]}
        auth = await _execute(session, cid, scene, contract, TurnOutcomeDecision(action_outcomes=[
            _success(0, "Ирма вышла на пристань."), _success(1, "Виден причал.")]))
        await session.commit()

    async with file_db() as check:
        arrived = await SceneRepository(check).get_participants(auth.target_scene_id)
        assert npc in arrived and hidden.id not in arrived
        assert "Йонас" in auth.present_character_names and "Йонас" not in auth.known_absent_character_names
        assert "Йонас" in auth.executed_steps()[1]["outcome"]
        assert hidden.canonical_name not in auth.executed_steps()[1]["outcome"]
        assert (await check.get(Character, str(npc))).current_location_id == str(pier)
