"""K1.3: directorial threads are written by the typed outcome and identified by TE2 id, not text."""
from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.db.repositories.turn_repo import TurnRepository
from app.db.truth_engine_table import WorldThread
from app.models.game_master import InitiativePolicy
from app.models.player_intent import PlayerIntentContract
from app.models.turn import ChatMessage, TurnCreate
from app.models.turn_authority import OpenedThread, TurnAuthority, WorldThreadClosure
from app.services.turn_outcome_resolver import TurnOutcomeResolver, _outcome_wire_model
from app.services.turn_undo_service import TurnUndoService
from app.services.world_initiative_ledger import WorldInitiativeLedger
from app.services.world_momentum_service import WorldMomentumService
from tests.test_qa219_regressions import _world

SUMMARY = "Алиса обещала до вечера найти пропавшего курьера."


async def _publish(db_session, cid, scene, text, **authority_fields):
    turns = TurnRepository(db_session)
    user = await turns.create(cid, TurnCreate(role="user", content=text, scene_id=scene))
    assistant = await turns.create(cid, TurnCreate(
        role="assistant", content="Ответ мастера.", scene_id=scene, parent_turn_id=user.id))
    authority = TurnAuthority(campaign_id=cid, trigger_turn_id=user.id, player_input=text,
                              target_scene_id=scene, **authority_fields)
    await WorldInitiativeLedger(db_session).record(authority, assistant.id)
    await db_session.commit()
    return assistant


async def _threads(db_session, cid) -> list[WorldThread]:
    return list((await db_session.execute(
        select(WorldThread).where(WorldThread.campaign_id == str(cid)))).scalars())


async def _sources(db_session, cid, scene) -> dict[str, str | None]:
    return {item["source"]: item.get("te2_thread_id")
            for item in await WorldMomentumService(db_session).threads(cid, scene)}


@pytest.mark.asyncio
async def test_an_opened_thread_becomes_a_world_source_by_id_and_is_undone_with_its_pair(db_session):
    cid, _, _, _, npc, _, scene = await _world(db_session)

    await _publish(db_session, cid, scene, "Алиса, найдёшь курьера?",
                   opened_threads=[OpenedThread(summary=SUMMARY, related_entity_ids=[npc])])

    [thread] = await _threads(db_session, cid)
    assert (thread.status, thread.summary, thread.scene_id) == ("open", SUMMARY, str(scene))
    assert json.loads(thread.related_entity_ids_json) == [str(npc)]
    assert (await _sources(db_session, cid, scene))[SUMMARY] == thread.id

    assert await TurnUndoService(db_session).undo_last_pair(cid)
    assert await _threads(db_session, cid) == []
    assert SUMMARY not in await _sources(db_session, cid, scene)


@pytest.mark.asyncio
async def test_a_thread_closes_by_its_id_and_undo_reopens_it(db_session):
    cid, _, _, _, npc, _, scene = await _world(db_session)
    await _publish(db_session, cid, scene, "Алиса, найдёшь курьера?",
                   opened_threads=[OpenedThread(summary=SUMMARY, related_entity_ids=[npc])])
    [thread] = await _threads(db_session, cid)

    # Same text without the id is not this thread: identity is never the summary.
    await _publish(db_session, cid, scene, "Курьер нашёлся?", world_thread_closures=[
        WorldThreadClosure(source=SUMMARY, status="resolved", evidence="Курьер вернулся.")])
    assert (await _sources(db_session, cid, scene))[SUMMARY] == thread.id

    # Different text with the id closes it; a repeated review of the same thread closes it once.
    closure = WorldThreadClosure(source="другая формулировка", thread_id=UUID(thread.id),
                                 status="superseded", evidence="Курьера больше никто не ищет.")
    await _publish(db_session, cid, scene, "Где курьер?", world_thread_closures=[closure, closure])
    await db_session.refresh(thread)
    assert thread.status == "abandoned"
    assert SUMMARY not in await _sources(db_session, cid, scene)

    assert await TurnUndoService(db_session).undo_last_pair(cid)
    [thread] = await _threads(db_session, cid)
    assert thread.status == "open"
    assert (await _sources(db_session, cid, scene))[SUMMARY] == thread.id


def test_opened_thread_relates_only_cast_ids_and_at_most_one_per_turn():
    cast = str(uuid4())
    wire = _outcome_wire_model(0, known_cast={cast: "Алиса"})
    base = {"action_outcomes": [], "npc_introductions": [], "observable_consequences": ["Алиса кивает."]}

    draft = wire.model_validate({**base, "opened_threads": [{"summary": SUMMARY, "related": [cast]}]})
    assert [(item.summary, item.related) for item in draft.opened_threads] == [(SUMMARY, [cast])]
    with pytest.raises(ValidationError):
        wire.model_validate({**base, "opened_threads": [{"summary": SUMMARY, "related": [str(uuid4())]}]})
    with pytest.raises(ValidationError):
        wire.model_validate({**base, "opened_threads": [{"summary": SUMMARY, "related": []}] * 2})


@pytest.mark.asyncio
async def test_resolver_binds_opened_threads_and_closures_to_engine_ids():
    cast, te2 = uuid4(), uuid4()

    class Router:
        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate({
                "npc_introductions": [], "action_outcomes": [],
                "observable_consequences": ["Алиса кивает."],
                "thread_reviews": {"thread_0": {"status": "resolved", "evidence": "E0"}},
                "opened_threads": [{"summary": SUMMARY, "related": [str(cast)]}],
            }).model_dump(mode="json")

    decision = await TurnOutcomeResolver(Router()).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content="Пропуск уже доставлен.")],
        "Алиса, найдёшь курьера?", PlayerIntentContract(summary="Прошу Алису."),
        initiative=(InitiativePolicy(), {"sources": [
            {"thread_id": "thread_0", "source": "Доставить пропуск.", "te2_thread_id": str(te2)}]}),
        known_cast={str(cast): "Алиса"},
    )
    [closure] = decision.world_thread_closures
    assert closure.thread_id == te2
    assert [(item.summary, item.related_entity_ids) for item in decision.opened_threads] == [
        (SUMMARY, [cast])]
