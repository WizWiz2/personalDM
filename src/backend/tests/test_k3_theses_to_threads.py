"""K3.5: scene agendas are TE2 threads; momentum and the plot source read them by id."""
from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.db.repositories.scene_repo import SceneRepository
from app.db.tables import SceneThesis
from app.db.truth_engine_table import WorldThread
from app.models.scene import SceneCreate
from app.models.scene_thesis import SceneThesisCreate, ThesisType
from app.services.legacy_thesis_migration import migrate_legacy_theses
from app.services.thesis_curator import DesiredThesis
from app.services.world_momentum_service import WorldMomentumService
from tests.test_qa219_regressions import _world

AGENDA = "Стража ищет того, кто поджёг склад."


@pytest.mark.asyncio
async def test_scene_agendas_move_into_threads_of_their_scene_once(db_session):
    cid, _, _, _, npc, _, scene = await _world(db_session)
    scenes = SceneRepository(db_session)
    other = (await scenes.create(cid, SceneCreate(title="Пристань"))).id
    await scenes.create_thesis(scene, SceneThesisCreate(thesis_type=ThesisType.TENSION, text=AGENDA,
                                                        related_entity_ids=[npc]))
    await scenes.create_thesis(scene, SceneThesisCreate(thesis_type=ThesisType.VISUAL_STATE,
                                                        text="Дым стелется над крышами."))

    assert await migrate_legacy_theses(db_session, cid) == 1
    assert await migrate_legacy_theses(db_session, cid) is None
    [thread] = list((await db_session.execute(select(WorldThread))).scalars())
    assert (thread.summary, thread.scene_id, thread.status) == (AGENDA, str(scene), "open")
    statuses = {row.thesis_type: row.status for row in (await db_session.execute(select(SceneThesis))).scalars()}
    assert statuses == {"tension": "migrated", "visual_state": "active"}

    momentum = WorldMomentumService(db_session)
    assert [item.get("te2_thread_id") for item in await momentum.threads(cid, scene)
            if item["source"] == AGENDA] == [thread.id]
    # A migrated scene note stays an agenda of its own scene.
    assert AGENDA not in [item["source"] for item in await momentum.threads(cid, other)]


def test_the_curator_can_no_longer_write_facts_or_agendas():
    for thesis_type in ("canon", "tension", "unresolved_beat"):
        with pytest.raises(ValidationError):
            DesiredThesis(thesis_type=thesis_type, text="Что-то важное.")
    assert DesiredThesis(thesis_type="visual_state", text="Дым над крышами.").thesis_type == "visual_state"


@pytest.mark.asyncio
async def test_a_migrated_agenda_carries_on_after_its_scene_ends(db_session):
    """QA-411 K-2: a thread bound to a finished scene hung 'open' forever, offered nowhere."""
    from app.db.tables import Scene

    cid, _, _, _, npc, _, scene = await _world(db_session)
    scenes = SceneRepository(db_session)
    other = (await scenes.create(cid, SceneCreate(title="Пристань"))).id
    await scenes.create_thesis(scene, SceneThesisCreate(thesis_type=ThesisType.UNRESOLVED_BEAT, text=AGENDA,
                                                        related_entity_ids=[npc]))
    await migrate_legacy_theses(db_session, cid)
    (await db_session.get(Scene, str(scene))).status = "completed"
    await db_session.flush()

    assert AGENDA in [item["source"] for item in await WorldMomentumService(db_session).threads(cid, other)]
