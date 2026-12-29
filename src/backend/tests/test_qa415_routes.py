"""Bound the SQL cost of offering several independent routes in one turn."""
import pytest
from sqlalchemy import event

from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.location_repo import LocationRepository
from app.models.character import CharacterCreate
from app.models.location import LocationCreate
from app.models.scene_state import LocationExitCreate
from app.models.turn_authority import MeetingCommitment, OpenedThread
from app.services.presence_service import PresenceService
from app.services.scene_state_service import SceneStateService
from app.services.world_momentum_service import WorldMomentumService
from tests.test_k13_world_threads_by_id import _publish
from tests.test_qa415_meetings import _agree, SUMMARY

pytestmark = pytest.mark.interagent_contract_enforced


@pytest.mark.asyncio
async def test_route_query_cost_is_independent_of_origin_count(file_db):
    async def measure():
        async with file_db() as session:
            queries = []

            def count(conn, cursor, statement, parameters, context, many):
                queries.append(statement.split()[0])

            engine = session.bind.sync_engine
            event.listen(engine, "before_cursor_execute", count)
            try:
                sources = await WorldMomentumService(session).threads(cid, scene)
            finally:
                event.remove(engine, "before_cursor_execute", count)
            assert set(queries) == {"SELECT"}
            assert {s["actor_id"] for s in sources} == actors
            assert all([d["destination_location_id"] for d in s["available_destinations"]]
                       == [str(pier)] for s in sources)
            return len(queries)

    async with file_db() as session:
        cid, scene, npc, hall, pier, _ = await _agree(session)
        actors = {str(npc)}
    baseline = await measure()
    async with file_db() as session:
        for n in range(5):
            place = await LocationRepository(session).create(cid, LocationCreate(canonical_name=f"Зал {n}"))
            other = await EntityRepository(session).create_character(cid, CharacterCreate(
                canonical_name=f"Связной {n}", current_location_id=hall))
            await SceneStateService(session).create_exit(cid, place.id, LocationExitCreate(
                to_location_id=pier, label="Пристань"))
            actors.add(str(other.id))
            await _publish(session, cid, scene, "Договорились.", opened_threads=[OpenedThread(
                summary=SUMMARY, meeting=MeetingCommitment(actor_id=other.id, location_id=pier))])
            await PresenceService(session).move_to_location(cid, other.id, place.id, expected_origin=hall)
            await session.commit()
    assert await measure() == baseline <= 11


@pytest.mark.asyncio
async def test_meeting_offers_only_next_hop_and_rechecks_the_remaining_route(file_db):
    from app.db.tables import Character
    from app.db.truth_engine_table import WorldThread
    from tests.test_qa415_meetings import _authority, _plan, _visit

    async with file_db() as session:
        cid, scene, npc, hall, pier, tid = await _agree(session)
        locations = LocationRepository(session)
        passage = (await locations.create(cid, LocationCreate(canonical_name="Переход"))).id
        dead_end = (await locations.create(cid, LocationCreate(canonical_name="Склад"))).id

        async def edge(session, origin, target, label, rule=None, *, both=False):
            await SceneStateService(session).create_exit(cid, origin, LocationExitCreate(
                to_location_id=target, label=label, access_rule=rule, bidirectional=both))

        await edge(session, hall, pier, "Пристань", "Закрыто")
        await edge(session, hall, passage, "Переход", both=True)
        await edge(session, passage, pier, "Трап")
        await edge(session, hall, dead_end, "Склад", both=True)
        await edge(session, pier, dead_end, "Склад")
        await session.commit()

    async def choices(session):
        threads = await WorldMomentumService(session).threads(cid, scene)
        source = next(item for item in threads if item.get("te2_thread_id") == tid)
        assert source["meeting_location_id"] == str(pier)
        return [d["destination_location_id"] for d in source["available_destinations"]]

    async with file_db() as session:
        assert await choices(session) == [str(passage)]
        plan = await _plan(session, cid, scene, npc, pier, tid, world_move=dict(
            kind="npc_move", destination_location_id=str(passage), outcome="Йонас выходит в переход."))
        await edge(session, passage, pier, "Трап", "Перекрыт")
        assert await choices(session) == []
        assert (await _authority(session, cid, scene, plan)).world_move is None
        await edge(session, passage, pier, "Трап")
        scene = await _visit(session, cid, passage)
        shortcut = await _plan(session, cid, scene, npc, pier, tid, world_move=dict(
            kind="arrival", outcome="Йонас пришёл на место встречи."))
        assert (await _authority(session, cid, scene, shortcut)).world_move is None
        auth = await _authority(session, cid, scene, plan)
        assert auth.world_move.destination_location_id == passage
        await _publish(session, cid, scene, "Жду.", world_move=auth.world_move)

    async with file_db() as session:
        assert (await session.get(Character, str(npc))).current_location_id == str(passage)
        assert (await session.get(WorldThread, tid)).status == "open"
        assert await choices(session) == [str(pier)]
        plan = await _plan(session, cid, scene, npc, pier, tid, world_move=dict(
            kind="npc_move", destination_location_id=str(pier), outcome="Йонас спускается на пристань."))
        auth = await _authority(session, cid, scene, plan)
        assert plan.world_move and auth.world_move and auth.world_move.destination_location_id == pier
        await _publish(session, cid, scene, "Иду следом.", world_move=auth.world_move)

    async with file_db() as session:
        assert (await session.get(Character, str(npc))).current_location_id == str(pier)
        assert (await session.get(WorldThread, tid)).status == "open"
        assert await choices(session) == []
