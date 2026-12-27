"""The planner's location catalogs don't need inventory, a full scene or a clock write."""

import pytest
from sqlalchemy import event

from app.db.repositories.location_repo import LocationRepository
from app.models.location import LocationUpdate
from app.models.player_intent import PlayerIntentContract
from app.services.turn_intent_pipeline import TurnIntentPlanningPipeline
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced


@pytest.mark.asyncio
async def test_location_inputs_read_only_place_state(file_db):
    async with file_db() as s:
        cid, _, _, hall, pier = await _world(s)
        await LocationRepository(s).update(
            hall, LocationUpdate(custom_fields={"resident_role": "куратор"})
        )
        await s.commit()
    async with file_db() as s:
        queries = []

        def count(conn, cursor, statement, parameters, context, many):
            queries.append(statement.split()[0])

        pipeline = TurnIntentPlanningPipeline(s, None)
        engine = s.bind.sync_engine
        event.listen(engine, "before_cursor_execute", count)
        try:
            names, locations = await pipeline._location_catalog(cid)
            slots = await pipeline._compiler.resident_slots(
                cid, PlayerIntentContract(summary="Осмотреться.")
            )
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert set(names) == {str(hall), str(pier)}
        assert {key for key, value in locations.items() if value["current"]} == {str(hall)}
        assert locations[str(pier)]["exit_labels_from_current"] == ["Пристань"]
        assert slots == [(str(hall), "куратор", False)]
        assert set(queries) == {"SELECT"}
        assert len(queries) <= 8
