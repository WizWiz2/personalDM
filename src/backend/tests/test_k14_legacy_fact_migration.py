"""K1.4: anchored legacy facts move into TE2 once, keyed by entity and catalog type ID."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.db.repositories.fact_repo import FactRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.truth_engine_table import FluentAssertion
from app.models.fact import FactCreate
from app.models.turn import TurnCreate
from app.services.legacy_fact_migration import migrate_legacy_facts
from app.services.outcome_fact_ledger import ensure_fact_types
from app.services.turn_undo_service import TurnUndoService
from tests.test_qa219_regressions import _world


async def _current(db_session, cid) -> set[tuple[str, str, object]]:
    rows = (await db_session.execute(select(FluentAssertion).where(
        FluentAssertion.campaign_id == str(cid), FluentAssertion.is_current.is_(True)))).scalars()
    return {(row.subject_entity_id, row.semantic_type_id, json.loads(row.value_json)) for row in rows}


@pytest.mark.asyncio
async def test_anchored_facts_migrate_once_and_a_turn_fact_is_undone_with_its_pair(db_session):
    cid, room, _, _, npc, _, scene = await _world(db_session)
    facts = FactRepository(db_session)
    turns = TurnRepository(db_session)
    user = await turns.create(cid, TurnCreate(role="user", content="Бью Алису.", scene_id=scene))
    assistant = await turns.create(cid, TurnCreate(
        role="assistant", content="Алиса ранена.", scene_id=scene, parent_turn_id=user.id))

    await facts.create(cid, FactCreate(subject="Алиса", predicate="condition", object_value="ранена",
                                       subject_entity_id=npc, source_turn_id=assistant.id))
    await facts.create(cid, FactCreate(subject="комната", predicate="access_state", object_value="заперта",
                                       subject_entity_id=room, scope="scene", scene_id=scene))
    # Not migrated: no anchor, a physical slot executors own, a fact that is not true.
    await facts.create(cid, FactCreate(subject="кто-то", predicate="trait", object_value="хромает"))
    await facts.create(cid, FactCreate(subject="Алиса", predicate="location", object_value="кухня",
                                       subject_entity_id=npc))
    await facts.create(cid, FactCreate(subject="Алиса", predicate="role", object_value="стража",
                                       subject_entity_id=npc, truth_status="false"))

    assert await migrate_legacy_facts(db_session, cid) == 2
    types = await ensure_fact_types(db_session, cid)
    assert await _current(db_session, cid) == {
        (str(npc), types["condition"], "ранена"), (str(room), types["access_state"], "заперта")}
    assert await migrate_legacy_facts(db_session, cid) is None
    await db_session.commit()

    assert await TurnUndoService(db_session).undo_last_pair(cid)
    assert await _current(db_session, cid) == {(str(room), types["access_state"], "заперта")}
