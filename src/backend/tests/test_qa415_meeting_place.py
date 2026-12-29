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
        places = [] if case == "missing" else [dict(
            place=f"new_in:{hall}", canonical_name="Комната ожидания",
            profile="За дверью зала стоят узкие скамьи, над ними тикают часы.")]
        router = Router(request_outcome={"decision": "refused" if case == "refused" else "accepted"},
            opened_threads=[dict(summary=AGREEMENT, meeting=dict(actor_id=str(actor), location_id="new_place"))],
            place_introductions=places)
        decision = await TurnOutcomeResolver(router).resolve(
            SimpleNamespace(), [ChatMessage(role="system", content=f"Physically present characters: Йонас [id={actor}]")],
            REQUEST, contract, request_speaker_id=actor, known_cast={str(actor): "Йонас"},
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
        assert (thread.meeting_actor_id, thread.meeting_location_id) == (str(actor), str(address))
        assert (await LocationRepository(session).get_by_id(address)).parent_location_id == hall
        assert await TurnUndoService(session).undo_last_pair(cid)
        await session.commit()
    async with file_db() as session:
        assert (await session.get(Entity, str(old.id))).status == "active"
        assert (await session.get(Entity, str(address))).status == "inactive"
        assert not await session.scalar(select(WorldThread).where(
            WorldThread.campaign_id == str(cid), WorldThread.status == "open"))
