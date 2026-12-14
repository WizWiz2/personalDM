"""K3.6: a managed turn's memory comes from typed outcomes, never from a Scribe read."""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from app.db.repositories.campaign_repo import CampaignRepository
from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.job_repo import PostTurnJobRepository
from app.db.repositories.turn_repo import TurnRepository
from app.models.campaign import CampaignCreate, CampaignUpdate
from app.models.character import CharacterCreate
from app.models.turn import TurnCreate
from app.runtime import install_runtime
from app.services.memory_scribe import MemoryScribe
from app.services.post_turn_processor import PostTurnProcessor


@pytest.mark.asyncio
async def test_managed_turn_memory_job_never_calls_scribe(db_session):
    install_runtime()
    campaign_id = uuid4()
    await CampaignRepository(db_session).create(campaign_id, CampaignCreate(name="No Scribe"))
    player = await EntityRepository(db_session).create_character(
        campaign_id, CharacterCreate(canonical_name="Алексей"),
    )
    await CampaignRepository(db_session).update(
        campaign_id, CampaignUpdate(player_character_id=player.id),
    )
    turns = TurnRepository(db_session)
    user = await turns.create(campaign_id, TurnCreate(role="user", content="Осматриваю комнату."))
    assistant = await turns.create(
        campaign_id,
        TurnCreate(
            role="assistant",
            content="Пыльная комната, на столе лежит письмо.",
            parent_turn_id=user.id,
            context_snapshot={
                "turn_authority": {"scene_disposition": "narrator_turn"},
                "interagent_protocol": {"version": 2},
            },
        ),
    )
    processor = PostTurnProcessor(db_session)
    await processor.enqueue(campaign_id, assistant.id)
    await db_session.commit()
    jobs = await PostTurnJobRepository(db_session).list_for_turn(assistant.id)
    memory_job = next(job for job in jobs if job.job_type == "memory_scribe")

    scribe = AsyncMock(return_value=[])
    with patch.object(MemoryScribe, "extract_proposals", scribe):
        await processor.process_job(memory_job.id)

    assert scribe.await_count == 0
    jobs = await PostTurnJobRepository(db_session).list_for_turn(assistant.id)
    assert next(job for job in jobs if job.id == memory_job.id).status == "completed"
