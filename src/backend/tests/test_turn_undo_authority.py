from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.belief_repo import BeliefRepository
from app.db.repositories.campaign_repo import CampaignRepository
from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.fact_repo import FactRepository
from app.db.repositories.location_repo import LocationRepository
from app.db.repositories.proposed_change_repo import ProposedChangeRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Entity, PostTurnJob
from app.models.campaign import CampaignCreate, CampaignUpdate
from app.models.character import CharacterCreate
from app.models.location import LocationCreate
from app.models.proposed_change import ChangeType, ProposalAction, ProposedChangeCreate
from app.models.scene import SceneCreate
from app.models.turn import TurnCreate
from app.models.turn_authority import PlannedNpcIntroduction, TurnAuthority
from app.services.canon_applier import CanonApplier
from app.services.post_turn_processor import PostTurnProcessor
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_undo_service import TurnUndoService


async def _base_turn(db_session: AsyncSession):
    campaign_id = uuid4()
    campaigns = CampaignRepository(db_session)
    entities = EntityRepository(db_session)
    locations = LocationRepository(db_session)
    scenes = SceneRepository(db_session)
    turns = TurnRepository(db_session)

    await campaigns.create(campaign_id, CampaignCreate(name="Undo authority"))
    location = await locations.create(
        campaign_id,
        LocationCreate(canonical_name="Переулок"),
    )
    player = await entities.create_character(
        campaign_id,
        CharacterCreate(canonical_name="Рэт", current_location_id=location.id),
    )
    await campaigns.update(
        campaign_id,
        CampaignUpdate(player_character_id=player.id),
    )
    scene = await scenes.create(
        campaign_id,
        SceneCreate(title="Переулок", location_id=location.id),
    )
    await scenes.add_participant(scene.id, player.id, allow_movement=True)
    user = await turns.create(
        campaign_id,
        TurnCreate(
            role="user",
            content="Стучу в дверь.",
            scene_id=scene.id,
        ),
    )
    assistant = await turns.create(
        campaign_id,
        TurnCreate(
            role="assistant",
            content="Дежурный открывает дверь и сообщает о синем свечении.",
            parent_turn_id=user.id,
            scene_id=scene.id,
        ),
    )
    await db_session.commit()
    return campaign_id, player, scene, user, assistant


@pytest.mark.asyncio
async def test_undo_replays_only_active_canon_and_removes_turn_introduced_npc(
    db_session: AsyncSession,
):
    campaign_id, player, scene, user, assistant = await _base_turn(db_session)
    proposals = ProposedChangeRepository(db_session)
    applier = CanonApplier(db_session)

    changes = [
        ProposedChangeCreate(
            change_type=ChangeType.FACT,
            payload={
                "subject": "фабрика",
                "predicate": "светится",
                "object_value": "синим",
                "confidence": 1.0,
                "visibility": "public",
                "scope": "campaign",
            },
        ),
        ProposedChangeCreate(
            change_type=ChangeType.KNOWLEDGE,
            payload={
                "recipient_id": str(player.id),
                "proposition": "Внутри фабрики видели синее свечение.",
                "confidence": 0.9,
            },
        ),
    ]
    created = await proposals.create_batch(assistant.id, changes)
    for row, change in zip(created, changes, strict=True):
        await applier.apply(
            campaign_id,
            change.change_type,
            change.payload,
            assistant.id,
        )
        await proposals.resolve(row.id, ProposalAction(status="accepted"))

    authority = TurnAuthority(
        campaign_id=campaign_id,
        trigger_turn_id=user.id,
        player_character_id=player.id,
        player_character_name="Рэт",
        player_input="Стучу в дверь.",
        source_scene_id=scene.id,
        target_scene_id=scene.id,
        present_character_names=["Рэт"],
        allowed_new_npcs=[
            PlannedNpcIntroduction(
                canonical_name="Дежурный фабрики",
                role="дежурный",
                reason="Ответил на прямой стук игрока.",
                temporary_name=True,
            )
        ],
        observable_consequences=["Дежурный фабрики открывает дверь."],
    )
    outcome = await TurnOutcomeMaterializer(db_session).materialize(
        authority,
        source_turn_id=assistant.id,
    )
    assert len(outcome.introduced_character_ids) == 1
    await db_session.commit()

    assert len(await FactRepository(db_session).list_active(campaign_id)) == 1
    assert len(await BeliefRepository(db_session).get_for_character(player.id)) == 1
    assert await db_session.get(Entity, str(outcome.introduced_character_ids[0])) is not None

    assert await TurnUndoService(db_session).undo_last_pair(campaign_id) is True
    await db_session.commit()

    assert await FactRepository(db_session).list_active(campaign_id) == []
    assert await BeliefRepository(db_session).get_for_character(player.id) == []
    assert await db_session.get(Entity, str(outcome.introduced_character_ids[0])) is None

    history = await TurnRepository(db_session).get_history(
        campaign_id,
        active_only=False,
    )
    pair = {str(turn.id): turn.status for turn in history}
    assert pair[str(user.id)] == "undone"
    assert pair[str(assistant.id)] == "undone"


@pytest.mark.asyncio
async def test_background_memory_job_becomes_noop_if_turn_was_undone_first(
    db_session: AsyncSession,
):
    campaign_id, _player, _scene, _user, assistant = await _base_turn(db_session)
    processor = PostTurnProcessor(db_session)
    await processor.enqueue(campaign_id, assistant.id)
    await db_session.commit()

    assert await TurnRepository(db_session).undo_last_pair(campaign_id) is True
    await db_session.commit()

    await processor.process_turn(assistant.id)

    proposal_rows = await ProposedChangeRepository(db_session).get_for_turn(assistant.id)
    assert proposal_rows == []
    jobs = (
        await db_session.execute(
            select(PostTurnJob).where(PostTurnJob.assistant_turn_id == str(assistant.id))
        )
    ).scalars().all()
    assert jobs
    assert all(job.status == "completed" for job in jobs)
    assert all("skipped" in (job.error or "") for job in jobs)


@pytest.mark.asyncio
async def test_undo_resolves_latest_pair_by_parent_when_rows_are_not_adjacent(
    db_session: AsyncSession,
):
    campaign_id, _player, scene, first_user, _first_assistant = await _base_turn(
        db_session
    )
    turns = TurnRepository(db_session)

    latest_user = await turns.create(
        campaign_id,
        TurnCreate(
            role="user",
            content="Стучу в двери ратуши.",
            scene_id=scene.id,
        ),
    )
    delayed_old_assistant = await turns.create(
        campaign_id,
        TurnCreate(
            role="assistant",
            content="Запоздалое описание предыдущего действия.",
            parent_turn_id=first_user.id,
            scene_id=scene.id,
        ),
    )
    latest_assistant = await turns.create(
        campaign_id,
        TurnCreate(
            role="assistant",
            content="Из-за дверей ратуши отвечают.",
            parent_turn_id=latest_user.id,
            scene_id=scene.id,
        ),
    )
    await db_session.commit()

    # The two newest rows are both assistants. The old adjacency-based implementation
    # returned False here even though the newest assistant has an explicit active parent.
    history = await turns.get_history(campaign_id, limit=2, channel="narrative")
    assert [turn.role for turn in history] == ["assistant", "assistant"]

    assert await TurnUndoService(db_session).undo_last_pair(campaign_id) is True
    await db_session.commit()

    all_history = await turns.get_history(campaign_id, active_only=False, channel="narrative")
    statuses = {turn.id: turn.status for turn in all_history}
    assert statuses[latest_user.id] == "undone"
    assert statuses[latest_assistant.id] == "undone"
    assert statuses[first_user.id] == "active"
    assert statuses[delayed_old_assistant.id] == "active"


@pytest.mark.asyncio
async def test_undo_retires_a_place_the_undone_turn_catalogued(db_session: AsyncSession):
    """Live B4 T7: the redo bound to the ghost «Стойка трактира» left by the undone turn."""
    campaign_id, _player, _scene, _user, _assistant = await _base_turn(db_session)
    locations = LocationRepository(db_session)
    await locations.create(campaign_id, LocationCreate(canonical_name="Стойка"))
    await db_session.commit()

    assert await TurnUndoService(db_session).undo_last_pair(campaign_id) is True

    statuses = {place.canonical_name: place.status
                for place in await locations.list_by_campaign(campaign_id)}
    assert statuses == {"Переулок": "active", "Стойка": "inactive"}


@pytest.mark.asyncio
async def test_undo_reverses_structured_offscreen_npc_movement(db_session: AsyncSession):
    """An undone world initiative must not leave an NPC at an unearned location."""
    import json

    from app.db.tables import Character, Event, Turn
    from app.models.turn_authority import PlannedWorldMove
    from app.services.world_initiative_ledger import WorldInitiativeLedger

    cid, _player, scene, user, assistant = await _base_turn(db_session)
    source = await SceneRepository(db_session).get_location_id(scene.id)
    destination = await LocationRepository(db_session).create(
        cid, LocationCreate(canonical_name="Мост"),
    )
    npc = await EntityRepository(db_session).create_character(
        cid, CharacterCreate(canonical_name="Лана", current_location_id=source),
    )
    await SceneRepository(db_session).add_participant(
        scene.id, npc.id, allow_movement=True,
    )
    original = await db_session.get(Character, str(npc.id))
    assert original.current_location_id == str(source)

    move = PlannedWorldMove(
        kind="npc_move", source="Лана ищет следы на мосту",
        outcome="Лана уходит на мост по известной дороге.",
        actor_id=npc.id, destination_location_id=destination.id,
    )
    authority = TurnAuthority(
        campaign_id=cid, trigger_turn_id=user.id, player_input=user.content,
        source_scene_id=scene.id, target_scene_id=scene.id,
        world_move=move,
    )
    await WorldInitiativeLedger(db_session).record(authority, assistant.id)
    await db_session.refresh(original)
    assert original.current_location_id == str(destination.id)

    saved = await db_session.get(Turn, str(assistant.id))
    saved.context_snapshot = json.dumps({
        "world_move_before": {
            "actor_id": str(npc.id),
            "origin_location_id": str(source),
            "destination_location_id": str(destination.id),
        },
        "approved_world_move": move.model_dump(mode="json"),
    }, ensure_ascii=False)
    await db_session.commit()

    assert await TurnUndoService(db_session).undo_last_pair(cid)
    await db_session.commit()
    await db_session.refresh(original)
    assert original.current_location_id == str(source)
    matching = (
        await db_session.execute(
            select(Event).where(
                Event.campaign_id == str(cid),
                Event.event_type == "world_initiative:npc_move",
            )
        )
    ).scalars().all()
    assert not matching


@pytest.mark.asyncio
async def test_undo_of_a_later_turn_keeps_earlier_world_initiative(db_session: AsyncSession):
    """QA-411 K-1: replay must not erase world events an earlier, still active turn published."""
    import json

    from app.db.tables import Character, Event
    from app.models.turn_authority import PlannedWorldMove, WorldThreadClosure
    from app.services.world_initiative_ledger import WorldInitiativeLedger

    cid, _player, scene, user, assistant = await _base_turn(db_session)
    source = await SceneRepository(db_session).get_location_id(scene.id)
    destination = await LocationRepository(db_session).create(
        cid, LocationCreate(canonical_name="Мост"),
    )
    npc = await EntityRepository(db_session).create_character(
        cid, CharacterCreate(canonical_name="Лана", current_location_id=source),
    )
    await SceneRepository(db_session).add_participant(scene.id, npc.id, allow_movement=True)
    move = PlannedWorldMove(
        kind="npc_move", source="Лана ищет следы на мосту",
        outcome="Лана уходит на мост по известной дороге.",
        actor_id=npc.id, destination_location_id=destination.id,
    )
    await WorldInitiativeLedger(db_session).record(TurnAuthority(
        campaign_id=cid, trigger_turn_id=user.id, player_input=user.content,
        source_scene_id=scene.id, target_scene_id=scene.id, world_move=move,
        world_thread_closures=[WorldThreadClosure(
            source="дотянуть до утра", status="resolved", evidence="Утро наступило.",
        )],
    ), assistant.id)
    await db_session.commit()

    turns = TurnRepository(db_session)
    later_user = await turns.create(cid, TurnCreate(role="user", content="Жду.", scene_id=scene.id))
    await turns.create(cid, TurnCreate(
        role="assistant", content="Тихо.", parent_turn_id=later_user.id, scene_id=scene.id,
    ))
    await db_session.commit()

    assert await TurnUndoService(db_session).undo_last_pair(cid)
    await db_session.commit()

    kept = {
        row.event_type: row.source_turns
        for row in (await db_session.execute(
            select(Event).where(Event.campaign_id == str(cid))
        )).scalars()
    }
    assert kept.get("world_initiative:npc_move") == json.dumps([str(assistant.id)])
    assert kept.get("world_thread:closed") == json.dumps([str(assistant.id)])
    lana = await db_session.get(Character, str(npc.id))
    await db_session.refresh(lana)
    assert lana.current_location_id == str(destination.id)


@pytest.mark.asyncio
async def test_undo_keeps_the_thread_change_row_only_as_inactive_audit(db_session: AsyncSession):
    """QA-412 N-3: the 'world_thread_changes' row stays after undo, but only as non-active audit."""
    from app.db.repositories.event_repo import EventRepository
    from app.db.tables import Event
    from app.models.turn_authority import OpenedThread
    from app.services.world_initiative_ledger import WorldInitiativeLedger

    cid, _player, scene, user, assistant = await _base_turn(db_session)
    await WorldInitiativeLedger(db_session).record(TurnAuthority(
        campaign_id=cid, trigger_turn_id=user.id, player_input=user.content,
        source_scene_id=scene.id, target_scene_id=scene.id,
        opened_threads=[OpenedThread(summary="Дежурный обещал позвать мастера.")],
    ), assistant.id)
    await db_session.commit()
    event_id = await db_session.scalar(select(Event.id).where(Event.event_type == "world_thread_changes"))

    assert await TurnUndoService(db_session).undo_last_pair(cid)
    await db_session.commit()
    events = EventRepository(db_session)
    assert event_id not in {str(event.id) for event in await events.list_by_campaign(cid)}
    assert (await events.get_by_id(event_id)).status != "active"
