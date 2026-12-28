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
