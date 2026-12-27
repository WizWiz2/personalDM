"""A name question must not turn an earlier bystander into the last contact."""
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.turn_repo import TurnRepository
from app.models.character import CharacterCreate
from app.models.turn import ChatMessage, TurnCreate
from app.services.turn_intent_pipeline import TurnIntentPlanningPipeline
from tests.test_qa219_regressions import _world


@pytest.mark.asyncio
@pytest.mark.product_contract
@pytest.mark.parametrize("choice", ["continue", "switch", "speaker_only"])
async def test_dialogue_id_follows_the_selected_contact_and_never_a_stale_label(db_session, choice):
    cid, room, _, hero, first, _, scene = await _world(db_session)
    other = await EntityRepository(db_session).create_character(
        cid, CharacterCreate(canonical_name="Путник", current_location_id=room),
    )
    turns = TurnRepository(db_session)
    for snapshot in [
        {"turn_authority": {"addressed_response": {"speaker_id": str(first)}}},
        {"turn_materialization": {"introduced_character_ids": [str(other.id)]}},
    ]:
        user = await turns.create(cid, TurnCreate(role="user", content="Вопрос", scene_id=scene))
        await turns.create(cid, TurnCreate(
            role="assistant", content="Ответ", parent_turn_id=user.id,
            scene_id=scene, context_snapshot=snapshot,
        ))
    await db_session.flush()
    target = first if choice == "switch" else other.id
    text = "Скажите, вы давно здесь?"
    context = [ChatMessage(role="system", content=(
        f"Controlled character: {hero}\nPhysically present characters: Вера [id={hero}], "
        f"Алиса [id={first}], Путник [id={other.id}]"
    ))]

    async def generate_json(provider, selection, messages, *, response_model, **kwargs):
        if response_model.__name__ != "PlayerIntentContractDraft":
            raise AssertionError("A typed speech-only beat needs no second decision")
        return response_model.model_validate({
            "summary": text, "actions": [], "addressed_response_requested": True,
            "addressed_character_name": None if choice == "speaker_only" else "Алиса" if choice == "continue" else "Путник",
            "dialogue_target": None if choice == "speaker_only" else "continue" if choice == "continue" else str(first),
            "dialogue_beat": {"speaker_id": str(target), "reaction": "cooperate"},
        }).model_dump(mode="json")

    pipeline = TurnIntentPlanningPipeline(db_session, SimpleNamespace(generate_json=generate_json))
    plan, metadata = await pipeline.plan(
        campaign_id=cid, user_input=text, context_messages=context, selection=SimpleNamespace(),
    )
    assert metadata["outcome_owner"] == "combined_dialogue"
    assert metadata["intent_contract"]["addressed_character_id"] == str(target)
    assert plan.addressed_response.speaker_id == target
    assert plan.addressed_response.speaker_name == ("Алиса" if choice == "switch" else "Путник")


@pytest.mark.asyncio
async def test_focus_excludes_undone_absent_and_ambiguous_contacts(db_session):
    cid, _, _, hero, first, _, scene = await _world(db_session)
    pipeline = TurnIntentPlanningPipeline(db_session, SimpleNamespace())
    turns = TurnRepository(db_session)
    other = uuid4()

    async def encounter(ids):
        user = await turns.create(cid, TurnCreate(role="user", content="Вопрос", scene_id=scene))
        return await turns.create(cid, TurnCreate(
            role="assistant", content="Ответ", parent_turn_id=user.id, scene_id=scene,
            context_snapshot={"turn_materialization": {"introduced_character_ids": list(map(str, ids))}},
        ))

    await encounter([first])
    both = {str(first), str(other)}
    assert await pipeline._dialogue_focus(cid, scene, both) == str(first)
    assert await pipeline._dialogue_focus(cid, scene, {str(other)}) is None
    latest = await encounter([first, other])
    assert await pipeline._dialogue_focus(cid, scene, both) is None
    await turns.mark_undone(latest.id)
    assert await pipeline._dialogue_focus(cid, scene, both) == str(first)


@pytest.mark.asyncio
@pytest.mark.parametrize("present", [True, False])
async def test_grant_tracks_speaker_id_even_if_the_display_name_is_stale(db_session, present):
    from app.db.repositories.scene_repo import SceneRepository
    from app.models.addressed_response import AddressedResponse
    from app.services.turn_authority_planner import CoordinatedTurnPlan
    from app.services.turn_authority_service import TurnAuthorityService

    cid, room, elsewhere, _, npc, _, scene = await _world(db_session)
    other = await EntityRepository(db_session).create_character(
        cid, CharacterCreate(canonical_name="Другой", current_location_id=room if present else elsewhere),
    )
    if present:
        await SceneRepository(db_session).add_participant(scene, other.id)
    user = await TurnRepository(db_session).create(cid, TurnCreate(role="user", content="Ваше имя?", scene_id=scene))
    plan = CoordinatedTurnPlan(
        player_intent=user.content, resolution="conversation", addressed_response_requested=True,
        addressed_response=AddressedResponse(speaker_name="Алиса", speaker_id=other.id),
    )
    authority = await TurnAuthorityService(db_session).build(
        campaign_id=cid, trigger_turn_id=user.id, source_scene_id=scene, target_scene_id=scene,
        player_input=user.content, plan=plan, acting_character_id=None,
    )
    assert authority.beat_owner_id == (other.id if present else None)
    if present:
        assert authority.addressed_response.speaker_id == other.id
        assert authority.beat_owner_name == "Другой"
    else:
        assert authority.addressed_response is None
