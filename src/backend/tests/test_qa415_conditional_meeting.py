"""D-35. Only the agreed event can release a meeting. Undo must relock it."""
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.db.repositories.scene_repo import SceneRepository
from app.db.truth_engine_table import WorldThread
from app.models.session_zero import SessionZeroUpdate
from app.models.turn_authority import PlannedWorldMove, WorldThreadClosure
from app.services.session_zero_service import SessionZeroService
from app.services.truth_engine import WorldReducer
from app.services.turn_outcome_resolver import _outcome_wire_model
from app.services.turn_undo_service import TurnUndoService
from app.services.world_momentum_service import WorldMomentumService
from tests.test_k13_world_threads_by_id import _publish
from tests.test_qa415_event_deadlines import DUE
from tests.test_qa415_meetings import SUMMARY, _authority, _plan
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced


async def _promise(session, *, here=False):
    cid, scene, npc, hall, pier = await _world(session)
    await SceneRepository(session).add_participant(scene, npc)
    await SessionZeroService(session).update(
        cid, SessionZeroUpdate(custom_fields={"scheduled_deadlines": [DUE, DUE]}))
    await session.commit()
    other, agreed = await WorldMomentumService(session).scheduled_deadlines(cid)
    target = hall if here else pier
    plan = await _plan(session, cid, scene, npc, target, opened_threads=[{
        "summary": SUMMARY, "meeting": {"actor_id": str(npc), "location_id": str(target),
                                        "after_deadline_id": agreed["deadline_id"]}}])
    auth = await _authority(session, cid, scene, plan)
    await _publish(session, cid, scene, "Договорились.", opened_threads=auth.opened_threads)
    tid = await session.scalar(select(WorldThread.id).where(WorldThread.campaign_id == str(cid)))
    return cid, scene, npc, target, tid, other, agreed


@pytest.mark.asyncio
async def test_meeting_step_tracks_active_canonical_occurrence_across_rebuild_and_undo(file_db):
    async with file_db() as session:
        cid, scene, npc, pier, tid, other, agreed = await _promise(session)

    async def route(session):
        sources = await WorldMomentumService(session).threads(cid, scene)
        meeting = next(s for s in sources if s.get("te2_thread_id") == tid)
        return [r["destination_location_id"] for r in meeting.get("available_destinations", [])]

    async with file_db() as session:
        assert await route(session) == []
        assert (await session.get(WorldThread, tid)).meeting_deadline_id == agreed["deadline_id"]
        await _publish(session, cid, scene, "Первое событие.", world_move=PlannedWorldMove(**other))
    async with file_db() as session:
        assert await route(session) == []
        await _publish(session, cid, scene, "Второе событие.", world_move=PlannedWorldMove(**agreed))
    async with file_db() as session:
        await WorldReducer(session).rebuild(cid)
        await session.commit()
        assert await route(session) == [str(pier)]
        plan = await _plan(session, cid, scene, npc, pier, tid, world_move={
            "kind": "npc_move", "outcome": "Йонас выходит на пристань.", "destination_location_id": str(pier)})
        assert (await _authority(session, cid, scene, plan)).world_move is not None
        assert await TurnUndoService(session).undo_last_pair(cid)
        await session.commit()
    async with file_db() as session:
        assert await route(session) == []
        assert (await _authority(session, cid, scene, plan)).world_move is None
        assert (await session.get(WorldThread, tid)).status == "open"


@pytest.mark.asyncio
async def test_being_together_before_the_event_allows_cancellation_but_not_fulfillment(file_db):
    async with file_db() as session:
        cid, scene, npc, _, tid, _, agreed = await _promise(session, here=True)
        review = WorldThreadClosure(source=SUMMARY, thread_id=tid, actor_id=npc,
                                    status="resolved", evidence="Оба уже здесь.")
        cancel = review.model_copy(update={"status": "superseded"})
        assert await WorldMomentumService(session).grounded_closures(cid, scene, [cancel]) == [cancel]
        await _publish(session, cid, scene, "Ещё ждём.", world_thread_closures=[review])
    async with file_db() as session:
        assert (await session.get(WorldThread, tid)).status == "open"
        await _publish(session, cid, scene, "Паром прибыл.", world_move=PlannedWorldMove(**agreed))
        await _publish(session, cid, scene, "Встретились.", world_thread_closures=[review])
    async with file_db() as session:
        assert (await session.get(WorldThread, tid)).status == "resolved"


def test_meeting_condition_catalog_excludes_clock_and_foreign_ids():
    npc, place, event, clock = (str(uuid4()) for _ in range(4))
    wire = _outcome_wire_model(0, known_cast={npc: "Йонас"}, present_ids={npc}, known_places=(place,),
        world_threads={"t": False, "p": False}, thread_sources={
            "t": {**DUE, "deadline_id": event},
            "p": {"source": "Рассвет", "deadline_id": clock, "due_phase": "dawn"}})

    def bind(key):
        return wire.model_validate({"action_outcomes": [], "observable_consequences": [SUMMARY], "thread_reviews": {"t": "uncertain", "p": "uncertain"},
            "opened_threads": [{"summary": SUMMARY, "meeting": {
                "actor_id": npc, "location_id": "new_place", "after_deadline_id": key}}]})

    assert str(bind(event).opened_threads[0].meeting.after_deadline_id) == event
    for invalid in (clock, str(uuid4())):
        with pytest.raises(ValidationError):
            bind(invalid)
