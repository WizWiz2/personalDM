"""P6. The curator needs the newest active events, even after a long undo streak."""
import json
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event

from app.db.repositories.event_repo import EventRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Event, EventParticipant, Turn
from app.db.truth_engine_table import TruthEventRecord
from app.models.turn import TurnCreate
from tests.test_turn_saga_world_move import _world


@pytest.mark.asyncio
async def test_recent_events_filter_all_sources_before_limit_without_per_row_queries(file_db):
    async with file_db() as session:
        cid, scene, npc, _, _ = await _world(session)
        turn_ids = []
        for status in ("active", "undone", "failed"):
            turn = await TurnRepository(session).create(cid, TurnCreate(role="user", scene_id=scene, content="Ход."))
            (await session.get(Turn, str(turn.id))).status = status
            turn_ids.append(str(turn.id))
        active, undone, failed = turn_ids
        keys = []
        for index in range(72):
            key = str(uuid4())
            keys.append(key)
            sources = [active] if index < 32 else [active, undone if index % 2 else failed]
            session.add(Event(id=key, campaign_id=str(cid), event_type="gm_movement",
                              source_turns=json.dumps(sources), description=str(index),
                              created_at=datetime(2026, 1, 1) + timedelta(seconds=index),
                              importance="high" if index % 2 else "normal"))
        await session.flush()
        session.add(TruthEventRecord(event_id=keys[31], campaign_id=str(cid), event_key="inactive",
                                     status="reverted", source_kind="test", sequence=1))
        session.add(EventParticipant(event_id=keys[30], entity_id=str(npc)))
        await session.commit()

    async with file_db() as reader:
        repo = EventRepository(reader)
        queries = []
        engine = reader.bind.sync_engine
        def count(*args):
            queries.append(args[2])
        event.listen(engine, "before_cursor_execute", count)
        try:
            active_events = await repo.list_by_campaign(cid)
            assert [e.id for e in active_events] == [UUID(k) for k in reversed(keys[:31])]
            assert len(queries) <= 6
            queries.clear()
            recent = await repo.list_by_campaign(cid, limit=12)
            assert len(queries) <= 8
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert recent == active_events[:12]
        assert recent[0] == await repo.get_by_id(UUID(keys[30]))
        assert recent[0].event_type == "movement" and recent[0].participant_ids == [npc]
        assert [e.id for e in await repo.list_by_campaign(cid, "high", limit=2)] == [
            UUID(keys[29]), UUID(keys[27])]
