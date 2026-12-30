"""R5 att1: testimony is sourced by the typed speaker, never a witnessed paraphrase."""
import pytest

from app.db.repositories.belief_repo import BeliefRepository
from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.models.character import CharacterCreate
from app.models.turn import TurnCreate
from app.models.turn_authority import TurnAuthority, CastPerson
from app.models.turn_information import InformationResult
from app.services.published_speech_memory import remember_published_speech
from app.services.turn_undo_service import TurnUndoService
from tests.test_qa219_regressions import _world


@pytest.mark.asyncio
async def test_witness_memory_uses_typed_individual_speakers_instead_of_unsourced_paraphrases(db_session):
    cid, room, elsewhere, hero, mechanic, _, scene = await _world(db_session)
    ents = EntityRepository(db_session)
    sailor = (await ents.create_character(cid, CharacterCreate(canonical_name="Алиса", current_location_id=room))).id
    absent = (await ents.create_character(cid, CharacterCreate(canonical_name="Алиса", current_location_id=elsewhere))).id
    await SceneRepository(db_session).add_participant(scene, sailor)
    turns = TurnRepository(db_session)
    text = "Механик, где ключ? Матрос, что ты видел?"
    user = await turns.create(cid, TurnCreate(role="user", content=text, scene_id=scene))
    assistant = await turns.create(cid, TurnCreate(role="assistant", content="Механик и матрос отвечают.", scene_id=scene,
        parent_turn_id=user.id))
    authority = TurnAuthority(campaign_id=cid, trigger_turn_id=user.id, player_input=text,
        player_character_id=hero, physical_cast=[
            CastPerson(id=hero, name="Вера"), CastPerson(id=mechanic, name="Алиса", role="механик"),
            CastPerson(id=sailor, name="Алиса", role="матрос")],
        observable_consequences=["Ключ в кармане механика.", "Матрос заметил масло.", "Кто-то придумал свидетеля."],
        information_results=[
            InformationResult(source="witness", question="Где ключ?", status="answered", detail="Ключ у меня.",
                speaker_id=mechanic, speaker_name="Алиса"),
            InformationResult(source="witness", question="Что ты видел?", status="answered", detail="Видел масло.",
                speaker_id=sailor, speaker_name="Алиса"),
            InformationResult(source="witness", question="Кто был там?", status="unavailable", detail="Ответа нет."),
            InformationResult(source="witness", question="Знаешь ли ты?", status="answered", detail="Неприсутствующий ответ.",
                speaker_id=absent, speaker_name="Алиса"),
        ])
    await remember_published_speech(db_session, authority, assistant, {}, None, [hero, mechanic, sailor])
    repo = BeliefRepository(db_session)
    for listener, expected in [(hero, {(mechanic, "Ключ у меня."), (sailor, "Видел масло.")}),
                               (mechanic, {(sailor, "Видел масло.")}),
                               (sailor, {(mechanic, "Ключ у меня.")}),
                               (absent, set())]:
        rows = await repo.get_for_character(listener)
        assert {(r.source_character_id, r.proposition) for r in rows} == expected
        assert all(r.source_turn_id == assistant.id and r.fact_id is None for r in rows)
    # A published claim is a listener belief, not objective fact, and replays/undo with its turn.
    await db_session.commit()
    assert await TurnUndoService(db_session).undo_last_pair(cid)
    for listener in (hero, mechanic, sailor):
        assert not await repo.get_for_character(listener)


@pytest.mark.asyncio
async def test_unavailable_answers_cannot_be_reintroduced_as_witnessed_memory(db_session):
    cid, _, _, hero, npc, _, scene = await _world(db_session)
    turns = TurnRepository(db_session)
    user = await turns.create(cid, TurnCreate(role="user", content="Где ключ?", scene_id=scene))
    assistant = await turns.create(cid, TurnCreate(role="assistant", content="Ответа нет.", scene_id=scene,
        parent_turn_id=user.id))
    authority = TurnAuthority(campaign_id=cid, trigger_turn_id=user.id, player_input=user.content,
        player_character_id=hero, physical_cast=[CastPerson(id=hero, name="Вера"), CastPerson(id=npc, name="Алиса")],
        observable_consequences=["Ключ у Алисы."],
        information_results=[InformationResult(source="witness", question=user.content,
            status="unavailable", detail="Ответа нет.")])
    await remember_published_speech(db_session, authority, assistant, {}, None, [hero, npc])
    repo = BeliefRepository(db_session)
    assert not await repo.get_for_character(hero)
    assert not await repo.get_for_character(npc)


@pytest.mark.asyncio
async def test_departure_testimony_does_not_leak_to_new_scene_listeners(db_session):
    cid, _, elsewhere, hero, origin, _, scene = await _world(db_session)
    newcomer = (await EntityRepository(db_session).create_character(cid,
        CharacterCreate(canonical_name="Алиса", current_location_id=elsewhere))).id
    turns = TurnRepository(db_session)
    user = await turns.create(cid, TurnCreate(role="user", content="Спрашиваю и ухожу.", scene_id=scene))
    assistant = await turns.create(cid, TurnCreate(role="assistant", content="Ответ получен до ухода.", scene_id=scene,
        parent_turn_id=user.id))
    authority = TurnAuthority(campaign_id=cid, trigger_turn_id=user.id, player_input=user.content,
        player_character_id=hero, physical_cast=[CastPerson(id=hero, name="Вера"),
            CastPerson(id=origin, name="Алиса", before_departure=True), CastPerson(id=newcomer, name="Алиса")],
        information_results=[InformationResult(source="witness", question="Где ключ?", status="answered",
            detail="Ключ у меня.", speaker_id=origin, speaker_name="Алиса", before_departure=True)])
    await remember_published_speech(db_session, authority, assistant, {}, None, [hero, newcomer])
    repo = BeliefRepository(db_session)
    [claim] = await repo.get_for_character(hero)
    assert claim.source_character_id == origin
    assert not await repo.get_for_character(newcomer)
    assert not await repo.get_for_character(origin)
