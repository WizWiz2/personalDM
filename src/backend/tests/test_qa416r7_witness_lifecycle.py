"""R6-O2: a projected memory and its frozen witness links must replay as one object."""
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db.memory_witness import MemoryWitness
from app.db.repositories.belief_repo import BeliefRepository
from app.db.repositories.fact_repo import FactRepository
from app.db.repositories.turn_repo import TurnRepository
from app.models.fact import FactCreate, FactUpdate
from app.models.turn import TurnCreate
from app.models.turn_authority import TurnAuthority
from app.models.turn_information import InformationResult
from app.services.active_canon_replay import ActiveCanonReplayService
from app.services.campaign_archive import CampaignArchiveService
from app.services.published_speech_memory import remember_published_speech
from app.services.turn_undo_service import TurnUndoService
from tests.test_qa219_regressions import _world


async def publish(session, world, quote):
    cid, _, _, hero, npc, _, scene = world
    repo = TurnRepository(session)
    user = await repo.create(cid, TurnCreate(role="user", content="Что слышно?", scene_id=scene))
    assistant = await repo.create(cid, TurnCreate(role="assistant", content=quote, scene_id=scene,
                                                  parent_turn_id=user.id))
    authority = TurnAuthority(campaign_id=cid, trigger_turn_id=user.id,
        player_input=user.content, player_character_id=hero,
        information_results=[InformationResult(source="witness", question=user.content,
            status="answered", detail=quote, speaker_id=npc, speaker_name="Алиса")])
    await remember_published_speech(session, authority, assistant, {}, None, [hero, npc])
    return next(b for b in await BeliefRepository(session).get_for_character(hero)
                if b.source_turn_id == assistant.id)


async def witness_ids(session):
    return set((await session.execute(select(MemoryWitness.memory_id,
                                             MemoryWitness.entity_id))).tuples())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["undo", "replay", "verified_rebuild", "undo_rebuild"])
async def test_witness_projection_keeps_surviving_ids_and_repairs_real_orphans(
    file_db, mode, monkeypatch, tmp_path,
):
    monkeypatch.setattr("app.services.campaign_archive.settings.DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/campaign.db")
    monkeypatch.setattr("app.services.campaign_archive.settings.DATA_DIR", str(tmp_path))
    async with file_db() as db_session:
        world = await _world(db_session)
        cid, _, _, hero, npc, _, _ = world
        first = await publish(db_session, world, "У меня ключ.")
        later = await publish(db_session, world, "На палубе дождь.")
        await db_session.commit()
        # The join also references FACTS. Unrelated and superseded records are valid parents.
        other = await _world(db_session)
        other_belief = await publish(db_session, other, "Это другой корабль.")
        facts = FactRepository(db_session)
        archived = await facts.create(other[0], FactCreate(subject="Судно", predicate="место", object_value="порт"))
        await facts.update(archived.id, FactUpdate(is_current=False))
        good = (str(archived.id), str(other[3]))
        stale = (str(uuid4()), str(other[3]))
        for mid, actor in (good, stale):
            db_session.add(MemoryWitness(memory_id=mid, entity_id=actor))
        await db_session.commit()
        before = await witness_ids(db_session)
        assert {(str(first.id), str(hero)), (str(first.id), str(npc)), good, stale} <= before
        if mode in {"undo", "undo_rebuild"}:
            assert await TurnUndoService(db_session).undo_last_pair(cid)
        if mode in {"verified_rebuild", "undo_rebuild"}:
            report = await CampaignArchiveService(db_session).rebuild_canon(cid, apply=True)
            assert report["verified"] and report["applied"], report["verification_differences"]
        elif mode == "replay":
            await ActiveCanonReplayService(db_session).replay(cid)
        await db_session.commit()
    async with file_db() as db_session:
        expected = {row for row in before if row != stale and not (mode.startswith("undo") and row[0] == str(later.id))}
        assert await witness_ids(db_session) == expected
        survivors = await BeliefRepository(db_session).get_for_character(hero)
        assert {b.id for b in survivors} == ({first.id} if mode.startswith("undo") else {first.id, later.id})
        assert (await BeliefRepository(db_session).get_by_id(other_belief.id)).id == other_belief.id


@pytest.mark.asyncio
async def test_redelivered_proposal_does_not_resurrect_a_superseded_claim(db_session):
    from app.models.belief import BeliefCreate
    from app.models.proposed_change import ChangeType
    from app.services.canon_applier import CanonApplier

    world = await _world(db_session)
    first = await publish(db_session, world, "Я взял ключ.")
    repo = BeliefRepository(db_session)
    replacement = await repo.supersede(first.id, BeliefCreate(character_id=first.character_id,
        source_character_id=first.source_character_id, proposition="Я вернул ключ."))
    await CanonApplier(db_session).apply(world[0], ChangeType.KNOWLEDGE, {
        "recipient_id": str(first.character_id), "source_character_id": str(first.source_character_id),
        "proposition": first.proposition,
    }, first.source_turn_id, proposal_id=first.id)
    assert {b.id for b in await repo.get_for_character(first.character_id)} == {replacement.id}
    assert (await repo.get_by_id(first.id)).superseded_by == replacement.id
