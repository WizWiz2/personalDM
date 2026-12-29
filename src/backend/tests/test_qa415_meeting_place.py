"""A meeting may reference the one place introduced by the very same decision."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.db.repositories.location_repo import LocationRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Character, Entity
from app.db.truth_engine_table import WorldThread
from app.models.location import LocationCreate
from app.models.player_intent import PlayerIntentContract
from app.models.turn import ChatMessage, TurnCreate
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from app.services.turn_undo_service import TurnUndoService
from app.services.world_initiative_ledger import WorldInitiativeLedger
from tests.test_qa415_meetings import Router, _authority
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced
REQUEST = "При подходе парома встретимся в комнате ожидания при зале?"
AGREEMENT = "Йонас придёт в комнату ожидания при зале к приходу парома."


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["new", "missing", "collision", "refused"])
async def test_meeting_binds_only_a_materialized_place_and_undo_retracts_both(file_db, case):
    async with file_db() as session:
        cid, scene, actor, hall, pier = await _world(session)
        await SceneRepository(session).add_participant(scene, actor)
        old = await LocationRepository(session).create(cid, LocationCreate(
            canonical_name="Комната ожидания", parent_location_id=hall if case == "collision" else pier))
        contract = PlayerIntentContract(
            summary=REQUEST, addressed_response_requested=True, addressed_character_name="Йонас",
            addressed_character_id=actor, npc_request_addressee_id=actor)
        from app.models.game_master import InitiativePolicy
        from app.models.session_zero import SessionZeroUpdate
        from app.services.session_zero_service import SessionZeroService
        from app.services.world_momentum_service import WorldMomentumService
        from tests.test_qa415_event_deadlines import DUE
        await SessionZeroService(session).update(
            cid, SessionZeroUpdate(custom_fields={"scheduled_deadlines": [DUE]}))
        snapshot = await WorldMomentumService(session).snapshot(cid, scene)
        [event] = snapshot["sources"]
        places = [] if case == "missing" else [dict(
            place=f"new_in:{hall}", canonical_name="Комната ожидания",
            profile="За дверью зала стоят узкие скамьи, над ними тикают часы.")]
        router = Router(request_outcome={"decision": "refused" if case == "refused" else "accepted"},
            thread_reviews={event["thread_id"]: "uncertain"},
            opened_threads=[dict(summary=AGREEMENT, meeting=dict(
                actor_id=str(actor), location_id="new_place", after_deadline_id=event["deadline_id"]))],
            place_introductions=places)
        decision = await TurnOutcomeResolver(router).resolve(
            SimpleNamespace(), [ChatMessage(role="system", content=f"Physically present characters: Йонас [id={actor}]")],
            REQUEST, contract, initiative=(InitiativePolicy(), snapshot), request_speaker_id=actor, known_cast={str(actor): "Йонас"},
            known_places={str(hall): "Зал", str(pier): "Пристань", str(old.id): old.canonical_name})
        auth = await _authority(session, cid, scene, await ActionPlanCompiler(session).compile(cid, contract, decision))
        turns = TurnRepository(session)
        user = await turns.create(cid, TurnCreate(role="user", content=REQUEST, scene_id=scene))
        auth.trigger_turn_id = user.id
        materializer = TurnOutcomeMaterializer(session)
        delta = await materializer.materialize(auth, source_turn_id=user.id)
        if case == "new":
            [address] = delta.introduced_place_ids
            [thread] = auth.opened_threads
            assert thread.meeting.location_id == address != old.id
            assert thread.meeting.actor_id == actor
        else:
            assert auth.opened_threads == []
            assert AGREEMENT not in auth.outcome_preview()
        assistant = await turns.create(cid, TurnCreate(role="assistant", content="Ответ.",
            scene_id=scene, parent_turn_id=user.id))
        await materializer.bind_to_assistant(user.id, assistant.id)
        await WorldInitiativeLedger(session).record(auth, assistant.id)
        await session.commit()
    async with file_db() as session:
        thread = await session.scalar(select(WorldThread).where(WorldThread.campaign_id == str(cid)))
        assert (await session.get(Character, str(actor))).current_location_id == str(hall)
        assert (await session.get(Entity, str(old.id))).status == "active"
        if case != "new":
            assert thread is None
            return
        assert thread.meeting_deadline_id == event["deadline_id"]
        assert (thread.meeting_actor_id, thread.meeting_location_id) == (str(actor), str(address))
        assert (await LocationRepository(session).get_by_id(address)).parent_location_id == hall
        assert await TurnUndoService(session).undo_last_pair(cid)
        await session.commit()
    async with file_db() as session:
        assert (await session.get(Entity, str(old.id))).status == "active"
        assert (await session.get(Entity, str(address))).status == "inactive"
        assert not await session.scalar(select(WorldThread).where(
            WorldThread.campaign_id == str(cid), WorldThread.status == "open"))


@pytest.mark.asyncio
@pytest.mark.product_contract
@pytest.mark.parametrize("answer", ["accepted", "refused"])
async def test_mixed_inspection_preserves_the_addressed_npc_decision(file_db, answer):
    """D7. A separate observation does not consume the speech addressee's request."""
    from app.db.tables import Campaign
    from app.services.turn_intent_pipeline import TurnIntentPlanningPipeline

    async with file_db() as session:
        cid, scene, npc, hall, pier = await _world(session)
        await SceneRepository(session).add_participant(scene, npc)
        hero = (await session.get(Campaign, str(cid))).player_character_id
        text = f"Осматриваю засов и дверь. Йонас, {REQUEST}"
        contract = PlayerIntentContract(
            summary=text, npc_request_addressee_id=npc, addressed_character_id=npc,
            addressed_response_requested=True, addressed_character_name="Йонас",
            actions=[dict(action_type="observation", intent=item)
                     for item in ("Осматриваю засов.", "Осматриваю дверь.")])
        router = Router(request_outcome={"decision": answer}, response_speaker_name="Йонас",
            action_outcomes=[dict(action_index=i, resolution="auto_success", safe_mundane=True,
                                  observable_outcome=result) for i, result in enumerate(("Засов цел.", "Дверь открыта."))],
            opened_threads=[dict(summary=AGREEMENT, meeting=dict(actor_id=str(npc), location_id="new_place"))],
            place_introductions=[dict(place=f"new_in:{hall}", canonical_name="Комната ожидания",
                                      profile="В зале за дверью есть комната со скамьями.")])
        pipeline = TurnIntentPlanningPipeline(session, router)

        async def interpret(*args, **kwargs):
            return contract

        pipeline._intent.interpret = interpret
        plan, _ = await pipeline.plan(campaign_id=cid, user_input=text, selection=SimpleNamespace(),
            context_messages=[ChatMessage(role="system", content=(
                f"Controlled character: {hero}\nPhysically present characters: Ирма [id={hero}], Йонас [id={npc}]"))])
        assert len(plan.action_sequence.steps) == 2
        assert plan.addressed_response.speaker_id == npc
        assert plan.addressed_response.request_outcome.decision == answer
        assert len(plan.opened_threads) == int(answer == "accepted")
