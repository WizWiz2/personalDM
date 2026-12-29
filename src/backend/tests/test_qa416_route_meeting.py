"""An agreement can target the actual arrival of one selected step in the same turn."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Campaign, Character
from app.db.truth_engine_table import WorldThread
from app.models.player_intent import PlayerIntentContract
from app.models.session_zero import SessionZeroUpdate
from app.models.turn import ChatMessage, TurnCreate
from app.providers.llm_provider import LLMProvider
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.session_zero_service import SessionZeroService
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_intent_pipeline import TurnIntentPlanningPipeline
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_outcome_resolver import _outcome_wire_model
from app.services.turn_undo_service import TurnUndoService
from app.services.world_initiative_ledger import WorldInitiativeLedger
from app.services.world_momentum_service import WorldMomentumService
from tests.test_qa415_event_deadlines import DUE
from tests.test_qa415_inline_profiles import HALLWAY, _move
from tests.test_qa415_meetings import Router
from tests.test_qa416_strict_outcome import _check_refs
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.product_contract
PROMISE = "Йонас придёт в галерею после прибытия парома."


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, arrived", [
    ("accepted", True), ("refused", True), (None, True), ("accepted", False),
])
async def test_wait_request_then_travel_binds_only_accepted_meeting_to_receipt(file_db, answer, arrived):
    async with file_db() as session:
        cid, scene, actor, hall, _ = await _world(session)
        await SceneRepository(session).add_participant(scene, actor)
        hero = (await session.get(Campaign, str(cid))).player_character_id
        await SessionZeroService(session).update(
            cid, SessionZeroUpdate(custom_fields={"scheduled_deadlines": [DUE]}))
        [event] = (await WorldMomentumService(session).snapshot(cid, scene))["sources"]
        text = "Жду смены. Йонас, встретимся в галерее после прибытия парома? Иду туда."
        intent = PlayerIntentContract(
            summary=text, addressed_response_requested=True, addressed_character_id=actor,
            npc_request_addressee_id=actor, addressed_character_name="Йонас",
            actions=[dict(action_type="wait", intent="Жду смены."), _move(hall, "галерею")])
        router = Router(
            destination_profiles={"step_1": HALLWAY} if arrived else {},
            request_outcome={"decision": answer} if answer else None,
            response_speaker_name="Йонас", response_after_action_index=0,
            action_outcomes=[
                dict(action_index=0, resolution="auto_success", safe_mundane=True,
                     npc_response="accepted", observable_outcome="Смена закончилась."),
                dict(action_index=1, resolution="auto_success", safe_mundane=True,
                     observable_outcome="Вхожу в галерею.")],
            thread_reviews={event["thread_id"]: "uncertain"},
            opened_threads=[dict(summary=PROMISE, meeting=dict(
                actor_id=str(actor), destination_action_index=1, after_deadline_id=event["deadline_id"]))])
        pipeline = TurnIntentPlanningPipeline(session, router)

        async def interpret(*args, **kwargs):
            return intent

        pipeline._intent.interpret = interpret
        plan, _ = await pipeline.plan(campaign_id=cid, user_input=text, selection=SimpleNamespace(),
            context_messages=[ChatMessage(role="system", content=(
                f"Controlled character: {hero}\nPhysically present characters: Ирма [id={hero}], Йонас [id={actor}]"))])
        reply = plan.addressed_response.request_outcome
        assert (reply.decision if reply else None) == answer
        assert len(plan.opened_threads) == int(answer == "accepted")
        turns = TurnRepository(session)
        user = await turns.create(cid, TurnCreate(role="user", content=text, scene_id=scene))
        executor = ActionSequenceExecutor(session)
        report = await executor.execute(cid, scene, user.id, plan.action_sequence)
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        await executor.mark_applied(report.sequence_id)
        address = report.steps[1].target_location_id
        assert (report.steps[1].status == "completed") == arrived
        assert (str(address) != str(hall)) == arrived
        auth = await TurnAuthorityService(session).build(
            campaign_id=cid, trigger_turn_id=user.id, player_input=text,
            source_scene_id=scene, target_scene_id=report.final_scene_id, plan=plan, acting_character_id=None)
        materializer = TurnOutcomeMaterializer(session)
        await materializer.materialize(auth, source_turn_id=user.id)
        assistant = await turns.create(cid, TurnCreate(role="assistant", content="Ответ.",
            scene_id=report.final_scene_id, parent_turn_id=user.id,
            context_snapshot={"scene_transition": {"status": "applied", "source_scene_id": str(scene),
                "target_scene_id": str(report.final_scene_id)}}))
        await materializer.bind_to_assistant(user.id, assistant.id)
        await WorldInitiativeLedger(session).record(auth, assistant.id)
        await session.commit()

    async with file_db() as session:
        thread = await session.scalar(select(WorldThread).where(WorldThread.campaign_id == str(cid)))
        assert (await session.get(Character, str(actor))).current_location_id == str(hall)
        if answer != "accepted" or not arrived:
            assert thread is None
            return
        assert thread.meeting_actor_id == str(actor)
        assert thread.meeting_location_id == str(address)
        assert thread.meeting_deadline_id == event["deadline_id"]
        assert await TurnUndoService(session).undo_last_pair(cid)
        await session.commit()
    async with file_db() as session:
        assert not await session.scalar(select(WorldThread).where(
            WorldThread.campaign_id == str(cid), WorldThread.status == "open"))


def test_route_meeting_cannot_select_an_unrelated_action():
    actor, place = str(uuid4()), str(uuid4())
    wire = _outcome_wire_model(2, movement_indices={1}, known_cast={actor: "Йонас"},
                               present_ids={actor}, known_places=(place,))
    schema = LLMProvider._strict_schema(LLMProvider._compact_schema(wire.model_json_schema()))
    _check_refs(schema)

    def parse(index):
        return wire.model_validate(dict(
            action_outcomes=[dict(action_index=i, resolution="auto_success", observable_outcome="Готово.")
                             for i in range(2)],
            opened_threads=[dict(summary=PROMISE, meeting=dict(actor_id=actor, destination_action_index=index))]))
    assert parse(1).opened_threads[0].meeting.destination_action_index == 1
    with pytest.raises(ValidationError):
        parse(0)
