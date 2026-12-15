"""K3.1: scene progress and the Progress Watchdog read typed authority, not scribe proposals."""
from __future__ import annotations

import pytest

from app.db.repositories.turn_repo import TurnRepository
from app.models.turn import TurnCreate
from app.models.turn_authority import FactClaim, OpenedThread, TurnAuthority
from app.services.base_context_compiler import ContextCompiler
from app.services.outcome_fact_ledger import OutcomeFactLedger, ensure_fact_types
from app.services.world_initiative_ledger import WorldInitiativeLedger
from tests.test_qa219_regressions import _world


async def _pair(db_session, cid, scene, text):
    turns = TurnRepository(db_session)
    user = await turns.create(cid, TurnCreate(role="user", content=text, scene_id=scene))
    assistant = await turns.create(cid, TurnCreate(
        role="assistant", content="Ответ.", scene_id=scene, parent_turn_id=user.id))
    return user, assistant


@pytest.mark.asyncio
async def test_typed_facts_and_threads_are_progress_without_any_proposal(db_session):
    cid, room, _, _, npc, _, scene = await _world(db_session)
    compiler = ContextCompiler(db_session)
    for text in ("Жду.", "Смотрю в окно."):
        await _pair(db_session, cid, scene, text)
    receipt, stagnant, _ = await compiler._scene_progress_receipt(cid, scene)
    assert stagnant and receipt == []

    types = await ensure_fact_types(db_session, cid)
    user, assistant = await _pair(db_session, cid, scene, "Бью Алису.")
    authority = TurnAuthority(campaign_id=cid, trigger_turn_id=user.id, player_input="Бью Алису.",
                              target_scene_id=scene, established_facts=[FactClaim(
                                  subject_entity_id=npc, subject_name="Алиса", semantic_type_id=types["condition"],
                                  slot_label="состояние", value="ранена")],
                              opened_threads=[OpenedThread(summary="Алиса затаила обиду на героя.",
                                                           related_entity_ids=[npc])])
    await OutcomeFactLedger(db_session).record(authority, assistant.id)
    await WorldInitiativeLedger(db_session).record(authority, assistant.id)

    receipt, stagnant, _ = await compiler._scene_progress_receipt(cid, scene)
    assert not stagnant
    assert receipt == ["Алиса: ранена", "Новая нить: Алиса затаила обиду на героя."]


@pytest.mark.asyncio
async def test_present_npcs_remember_what_the_typed_outcome_showed_them(db_session):
    from app.db.repositories.belief_repo import BeliefRepository
    from app.services.published_speech_memory import remember_published_speech

    cid, _, _, hero, npc, _, scene = await _world(db_session)
    types = await ensure_fact_types(db_session, cid)
    user, assistant = await _pair(db_session, cid, scene, "Разбиваю окно.")
    authority = TurnAuthority(
        campaign_id=cid, trigger_turn_id=user.id, player_input="Разбиваю окно.", player_character_id=hero,
        observable_consequences=["Окно разлетается на осколки."],
        established_facts=[FactClaim(subject_entity_id=npc, subject_name="Алиса", slot_label="состояние",
                                     semantic_type_id=types["condition"], value="напугана")])
    await remember_published_speech(db_session, authority, assistant, {}, None, [hero, npc])

    known = {belief.proposition for belief in await BeliefRepository(db_session).get_for_character(npc)}
    assert known == {"Окно разлетается на осколки.", "Алиса: напугана"}
    # QA-411 K-3: whose memory and from which turn must survive in the row itself.
    assert {str(belief.source_turn_id) for belief in await BeliefRepository(db_session).get_for_character(npc)} \
        == {str(assistant.id)}
    assert not await BeliefRepository(db_session).get_for_character(hero)
