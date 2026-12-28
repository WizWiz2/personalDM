"""QA-415 P9. Seeing a person does not put them beside the observer."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Character, Entity
from app.models.turn import TurnCreate
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.scene_transition_executor import SceneTransitionExecutor
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from tests.test_qa415_geography import _contract, _step
from tests.test_qa415_meetings import Router
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced
SIGHT = "В дальнем проёме видна фигура с фонарём."
NAME = "Смотрительница"


def _look(target, start="L0"):
    return _step("observation", spatial_effect="local", expected_effect="presence_check",
                 required_location_id=start, observed_location_id=target)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
async def test_distant_observation_owns_the_newcomer_location_and_late_compensation(file_db, blocked):
    async with file_db() as session:
        cid, scene, local, hall, pier = await _world(session)
        scenes = SceneRepository(session)
        await scenes.add_participant(scene, local)
        places = {str(hall): "Зал", str(pier): "Пристань"}
        contract = _contract([_look("L1", "L1" if blocked else "L0")], places)
        assert contract.actions[0].observed_location_id == pier
        router = Router(answers={"Q0": dict(status="answered", detail=SIGHT)}, action_outcomes=[dict(action_index=0, resolution="auto_success",
                                               safe_mundane=True, observable_outcome=SIGHT)],
            npc_introductions=[dict(canonical_name=NAME, cast_id="newcomer", role="смотрительница",
                reason=SIGHT, after_action_index=0,
                description="Женщина наблюдает за входом в пристань.",
                appearance="Тёмная фигура с медным фонарём в руке.")])
        decision = await TurnOutcomeResolver(router).resolve(
            SimpleNamespace(), [], contract.summary, contract, known_places=places,
            known_cast={str(local): "Йонас"})
        plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
        [intro] = plan.npc_introductions
        assert intro.observed_location_id == pier and not intro.arrives and not intro.resident_slot
        user = await TurnRepository(session).create(cid, TurnCreate(
            role="user", content=contract.summary, scene_id=scene))
        executor = ActionSequenceExecutor(session)
        report = await executor.execute(cid, scene, user.id, plan.action_sequence)
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        auth = await TurnAuthorityService(session).build(
            campaign_id=cid, trigger_turn_id=user.id, player_input=contract.summary,
            source_scene_id=scene, target_scene_id=scene, plan=plan, acting_character_id=None)
        delta = await TurnOutcomeMaterializer(session).materialize(auth, source_turn_id=user.id)
        assert NAME not in auth.present_character_names and NAME not in auth.allowed_new_npc_names
        assert not auth.beat_owner_id and not auth.addressed_response
        if blocked:
            assert report.steps[0].status == "blocked" and not delta.introduced_character_ids
            assert SIGHT not in auth.outcome_preview()
        else:
            [remote] = delta.introduced_character_ids
            assert auth.outcome_preview()[0] == SIGHT
            assert NAME in auth.known_absent_character_names
            assert auth.validator_payload()["observed_elsewhere"] == [
                {"canonical_name": NAME, "location_id": str(pier), "action_index": 0}]
        hero = auth.player_character_id
        await session.commit()
    async with file_db() as check:
        for actor in (hero, local):
            assert (await check.get(Character, str(actor))).current_location_id == str(hall)
        if blocked:
            return
        assert (await check.get(Character, str(remote))).current_location_id == str(pier)
        assert remote not in await SceneRepository(check).get_participants(scene)
        assert remote in await SceneTransitionExecutor(check)._known_residents_at_location(cid, pier)
        await TurnOutcomeMaterializer(check).rollback(user.id)
        await check.commit()
    async with file_db() as check:
        assert await check.get(Entity, str(remote)) is None
        assert remote not in await SceneTransitionExecutor(check)._known_residents_at_location(cid, pier)


def test_observation_target_is_a_closed_location_choice_not_a_move():
    hall, pier = uuid4(), uuid4()
    refs = {str(hall): "Левый берег", str(pier): "Правый берег"}
    with pytest.raises(ValidationError):
        _contract([_look(str(uuid4()))], refs)
    [act] = _contract([_look("L1")], refs).actions
    assert (act.required_location_id, act.observed_location_id, act.destination_location_id) == (hall, pier, None)


def test_travel_then_distant_sighting_keeps_the_observation_index():
    from app.services.turn_outcome_resolver import _outcome_wire_model

    model = _outcome_wire_model(2, movement_indices={0}, observation_indices={1},
                                remote_indices={1}, resident_slots=["pier"])
    person = dict(canonical_name=NAME, cast_id="newcomer", role="смотрительница",
                  reason=SIGHT, after_action_index=1,
                  description="Женщина наблюдает за входом в пристань.",
                  appearance="Тёмная фигура с медным фонарём в руке.")
    decision = model.model_validate(dict(action_outcomes=[
        dict(action_index=i, resolution="auto_success", observable_outcome=text, safe_mundane=True)
        for i, text in enumerate(("Ирма вышла к воде.", SIGHT))], npc_introductions=[person]))
    [intro] = decision.npc_introductions
    assert intro.after_action_index == 1 and intro.resident_slot is None
