from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.db.tables import Turn
from app.db.truth_engine_table import WorldThread
from app.models.truth_engine import CanonicalEventCreate, TruthEffectType, TruthEventEffectCreate
from app.services.truth_engine import CanonicalEventStore, WorldReducer
from tests.test_truth_engine_foundation import _world


def _thread_event(event_key, effect_type, payload, *, source_turn_id=None):
    return CanonicalEventCreate(
        event_key=event_key,
        event_type="test_thread_change",
        description="A directorial thread changed.",
        source_kind="test_outcome",
        source_turn_id=source_turn_id,
        effects=[TruthEventEffectCreate(effect_type=effect_type, payload=payload)],
    )


def _open(event_key, thread_id, related, *, source_turn_id=None):
    return _thread_event(
        event_key,
        TruthEffectType.OPEN_THREAD,
        {
            "thread_id": str(thread_id),
            "summary": "s1",
            "related_entity_ids": [str(entity_id) for entity_id in related],
        },
        source_turn_id=source_turn_id,
    )


def _status(event_key, thread_id, status, *, summary=None, source_turn_id=None):
    payload = {"thread_id": str(thread_id), "status": status}
    if summary is not None:
        payload["summary"] = summary
    return _thread_event(
        event_key, TruthEffectType.SET_THREAD_STATUS, payload, source_turn_id=source_turn_id
    )


async def _thread(db_session, thread_id) -> WorldThread:
    return (
        await db_session.execute(select(WorldThread).where(WorldThread.id == str(thread_id)))
    ).scalar_one()


@pytest.mark.asyncio
async def test_thread_lifecycle_is_projected_from_events_by_id(db_session):
    campaign_id, entities = await _world(db_session)
    thread_id = uuid4()
    reducer = WorldReducer(db_session)

    opened = await reducer.append_and_reduce(campaign_id, _open("t-open", thread_id, entities[:2]))
    await reducer.append_and_reduce(
        campaign_id, _status("t-adv", thread_id, "advanced", summary="s2")
    )
    resolved = await reducer.append_and_reduce(
        campaign_id, _status("t-res", thread_id, "resolved")
    )

    thread = await _thread(db_session, thread_id)
    assert thread.status == "resolved"
    assert thread.summary == "s2"
    assert json.loads(thread.related_entity_ids_json) == [str(e) for e in entities[:2]]
    assert thread.opened_by_event_id == str(opened.event_id)
    assert thread.last_event_id == str(resolved.event_id)


@pytest.mark.asyncio
async def test_undoing_a_turn_restores_the_thread_state_it_replaced(db_session):
    campaign_id, entities = await _world(db_session)
    first = Turn(campaign_id=str(campaign_id), role="user", content="first")
    second = Turn(campaign_id=str(campaign_id), role="user", content="second")
    db_session.add_all([first, second])
    await db_session.flush()
    thread_id = uuid4()
    reducer = WorldReducer(db_session)
    await reducer.append_and_reduce(
        campaign_id, _open("t-open", thread_id, entities[:1], source_turn_id=UUID(first.id))
    )
    await reducer.append_and_reduce(
        campaign_id,
        _status("t-adv", thread_id, "advanced", summary="s2", source_turn_id=UUID(first.id)),
    )
    await reducer.append_and_reduce(
        campaign_id,
        _status("t-res", thread_id, "abandoned", summary="s3", source_turn_id=UUID(second.id)),
    )

    await CanonicalEventStore(db_session).set_turn_status(
        campaign_id, UUID(second.id), active=False
    )
    await reducer.rebuild(campaign_id)

    thread = await _thread(db_session, thread_id)
    assert (thread.status, thread.summary) == ("advanced", "s2")

    await CanonicalEventStore(db_session).set_turn_status(
        campaign_id, UUID(first.id), active=False
    )
    await reducer.rebuild(campaign_id)
    assert (
        await db_session.execute(select(WorldThread).where(WorldThread.id == str(thread_id)))
    ).scalar_one_or_none() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["resolved", "abandoned"])
async def test_closed_thread_cannot_change_status(db_session, terminal):
    campaign_id, entities = await _world(db_session)
    thread_id = uuid4()
    reducer = WorldReducer(db_session)
    await reducer.append_and_reduce(campaign_id, _open("t-open", thread_id, entities[:1]))
    await reducer.append_and_reduce(campaign_id, _status("t-close", thread_id, terminal))

    with pytest.raises(ValueError):
        await reducer.append_and_reduce(campaign_id, _status("t-again", thread_id, "advanced"))


@pytest.mark.asyncio
async def test_thread_identity_is_the_issued_id(db_session):
    campaign_id, entities = await _world(db_session)
    thread_id = uuid4()
    reducer = WorldReducer(db_session)
    await reducer.append_and_reduce(campaign_id, _open("t-open", thread_id, entities[:1]))

    with pytest.raises(ValueError):
        await reducer.append_and_reduce(campaign_id, _open("t-dup", thread_id, entities[:1]))
    with pytest.raises(ValueError):
        await reducer.append_and_reduce(campaign_id, _status("t-ghost", uuid4(), "advanced"))
    with pytest.raises(ValueError):
        await reducer.append_and_reduce(
            campaign_id, _open("t-bad-ref", uuid4(), [uuid4()])
        )
