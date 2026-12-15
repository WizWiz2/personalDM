"""generation/latest carries the verified narration prefix only while its run is running."""

from __future__ import annotations

import pytest

from app.models.campaign import CampaignCreate
from app.models.turn import TurnCreate
from app.services import provisional_narration
from app.services.campaign_service import CampaignService
from app.services.detached_turn_dispatcher import DetachedTurnDispatcher


@pytest.mark.asyncio
async def test_latest_generation_shows_the_verified_prefix_of_a_running_turn(db_session, monkeypatch):
    from app.db.repositories.job_repo import GenerationRunRepository
    from app.db.repositories.turn_repo import TurnRepository

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Latest"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Стучу в дверь."),
    )
    run = await GenerationRunRepository(db_session).create(campaign.id, user_turn.id)
    await db_session.commit()
    monkeypatch.setattr(DetachedTurnDispatcher, "_has_live_task", classmethod(lambda cls, _id: True))
    provisional_narration.publish(user_turn.id, "Дежурный приоткрывает дверь.")
    try:
        latest = await DetachedTurnDispatcher.latest_generation(campaign.id, db_session)
        assert latest.id == run.id
        assert latest.provisional_text == "Дежурный приоткрывает дверь."
        await GenerationRunRepository(db_session).set_status(run.id, "completed")
        await db_session.commit()
        latest = await DetachedTurnDispatcher.latest_generation(campaign.id, db_session)
        assert latest.provisional_text is None
    finally:
        provisional_narration.clear(user_turn.id)


@pytest.mark.asyncio
async def test_prefix_is_readable_while_the_worker_holds_the_campaign_lease(db_session, monkeypatch):
    """QA-411 A-0: the worker owns the campaign lease for the whole turn; reading must not need it."""
    import asyncio

    from app.db.repositories.job_repo import GenerationRunRepository
    from app.db.repositories.turn_repo import TurnRepository
    from app.services.campaign_process_lease import campaign_process_lease

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Leased"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Стучу в дверь."),
    )
    await GenerationRunRepository(db_session).create(campaign.id, user_turn.id)
    await db_session.commit()
    monkeypatch.setattr(DetachedTurnDispatcher, "_has_live_task", classmethod(lambda cls, _id: True))
    provisional_narration.publish(user_turn.id, "Дежурный приоткрывает дверь.")
    release = asyncio.Event()

    async def worker():
        await release.wait()

    with campaign_process_lease(db_session.bind, campaign.id) as lease:
        task = asyncio.create_task(worker())
        lease.transfer_to(task)

    async def read_from_request():  # a request runs in its own context, not the worker's
        return await DetachedTurnDispatcher.latest_generation(campaign.id, db_session)

    try:
        latest = await asyncio.create_task(read_from_request(), context=__import__("contextvars").Context())
        assert latest.provisional_text == "Дежурный приоткрывает дверь."
    finally:
        release.set()
        await task
        provisional_narration.clear(user_turn.id)
