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
            cid, contract)
        assert cast == {str(pier): {str(npc): "Йонас"}}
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


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["before", "after", "not_present", "stale"])
@pytest.mark.parametrize("typed", [False, True])
async def test_witness_answer_belongs_to_departure_without_bringing_the_speaker(file_db, timing, typed):
    from types import SimpleNamespace
    from app.models.turn import ChatMessage
    from app.services.player_intent_interpreter import (
        PlayerIntentContractDraft, PlayerIntentInterpreter, normalize_intent_draft,
    )
    from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
    from app.services.turn_outcome_resolver import TurnOutcomeResolver
    from tests.test_qa415_meetings import Router

    async with file_db() as session:
        cid, scene, npc, hall, pier = await _world(session)
        if timing != "not_present":
            await SceneRepository(session).add_participant(scene, npc)
        if timing == "stale":
            from app.db.repositories.location_repo import LocationRepository
            from app.models.location import LocationCreate
            away = await LocationRepository(session).create(cid, LocationCreate(canonical_name="Склад"))
            await PresenceService(session).move_to_location(cid, npc, away.id, expected_origin=hall)
            hall = away.id
        quote, trip = "Йонас, который час?", "Иду к пристани."
        text = f"{trip} {quote}" if timing == "after" else f"{quote} {trip}"
        speech = dict(contribution_kind="speech", evidence_quote=quote, intent=quote)
        move = dict(contribution_kind="world_action", action_type="movement", intent=trip,
                    destination_location="Пристань", place=str(pier), movement_method="ordinary")
        draft = PlayerIntentContractDraft(summary=text, addressed_response_requested=True,
            addressed_character_name="Йонас", inquiries=[dict(source="witness", question="Время?",
                **({"witness_actor": npc} if typed else {}))],
            actions=[move, speech] if timing == "after" else [speech, move])
        syntax = SimpleNamespace(action_roles=[], uniform_action_role=None, information_request_only=False)
        PlayerIntentInterpreter(None, SimpleNamespace(analyze=lambda *args: syntax))._apply_ownership(
            draft, text, None)
        contract = normalize_intent_draft(draft, text)
        contract.addressed_character_id = npc
        clock = "Без четверти девять."
        router = Router(answers={"Q0": dict(status="answered", detail=clock)},
            action_outcomes=[_success(0, "Ирма вышла к воде.")])
        msg = ChatMessage(role="system", content=f"Physically present characters: Йонас [id={npc}]")
        decision = await TurnOutcomeResolver(router).resolve(SimpleNamespace(), [msg], text, contract,
            known_cast={str(npc): "Йонас"}, known_places={str(pier): "Пристань"})
        auth = await _execute(session, cid, scene, contract, decision)
        await TurnOutcomeMaterializer(session).materialize(auth, source_turn_id=auth.trigger_turn_id)
        [answer] = auth.information_results
        if timing == "before":
            assert (answer.status, answer.detail, answer.speaker_id) == ("answered", clock, npc)
            assert answer.before_departure and answer.speaker_name == "Йонас"
            assert answer.line() in auth.outcome_preview()
        else:
            assert answer.status == "unavailable" and answer.speaker_id is None and answer.detail != clock
        if timing == "stale":
            assert "Йонас" not in auth.present_before_departure
        assert auth.beat_owner_id is None and auth.addressed_response is None
        assert "Йонас" not in auth.present_character_names
        await session.commit()
    async with file_db() as check:
        assert npc not in await SceneRepository(check).get_participants(auth.target_scene_id)
        assert (await check.get(Character, str(npc))).current_location_id == str(hall)
        assert (await check.get(Character, str(auth.player_character_id))).current_location_id == str(pier)


@pytest.mark.asyncio
async def test_same_label_rooms_keep_independent_destination_rosters(file_db):
    from app.db.repositories.location_repo import LocationRepository
    from app.models.location import LocationCreate

    async with file_db() as session:
        cid, scene, npc, hall, pier = await _world(session)
        locations = LocationRepository(session)
        left, right = [await locations.create(cid, LocationCreate(
            canonical_name="Приёмная", parent_location_id=parent)) for parent in (hall, pier)]
        other = await EntityRepository(session).create_character(cid, CharacterCreate(
            canonical_name="Ева", current_location_id=hall))
        for person, room in [(npc, left), (other.id, right)]:
            await SceneRepository(session).add_participant(scene, person)
            await PresenceService(session).move_to_location(cid, person, room.id, expected_origin=hall)
        await session.commit()
    async with file_db() as session:
        contract = PlayerIntentContract(summary="Сначала в одну приёмную, затем в другую.",
            actions=[{**_trip(room.id), "destination_location": room.canonical_name} for room in (left, right)])
        cast = await TurnIntentPlanningPipeline(session, None)._destination_cast(
            cid, contract)
        assert cast == {str(left.id): {str(npc): "Йонас"}, str(right.id): {str(other.id): "Ева"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("designation", ["Гость", "Гостю"])
async def test_a_homonym_at_the_destination_cannot_answer_for_an_absent_id(designation):
    from types import SimpleNamespace
    from uuid import uuid4

    from app.models.turn import ChatMessage
    from app.services.turn_outcome_resolver import TurnOutcomeResolver
    from tests.test_qa415_meetings import Router

    pier, absent, local = uuid4(), uuid4(), uuid4()
    contract = PlayerIntentContract(summary="Иду на пристань, спрашиваю гостя.", actions=[_trip(pier)],
        addressed_character_id=absent, addressed_character_name=designation, addressed_response_requested=True)
    decision = await TurnOutcomeResolver(Router(
        action_outcomes=[_success(0, "Ирма пришла на пристань.")], response_speaker_name="Гость"
    )).resolve(SimpleNamespace(), [ChatMessage(role="system", content="Пустой зал.")],
        contract.summary, contract, known_cast={str(absent): "Иван", str(local): "Гость"},
        known_places={str(pier): "Пристань"}, destination_cast={str(pier): {str(local): "Гость"}})
    assert decision.addressed_response is None
