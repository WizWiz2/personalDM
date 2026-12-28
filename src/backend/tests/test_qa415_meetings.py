"""D-35: agreement, autonomous movement and fulfillment are different events."""
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.db.truth_engine_table import WorldThread
from app.models.game_master import InitiativePolicy
from app.models.player_intent import PlayerIntentContract
from app.models.turn import ChatMessage
from app.models.turn_authority import OpenedThread, WorldThreadClosure
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from app.services.world_momentum_service import WorldMomentumService
from tests.test_k13_world_threads_by_id import _publish
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced
SUMMARY = "Йонас согласился ждать у дальнего причала."
NEWS = "Йонас передал, что успевает к условленному часу."


class Router:
    def __init__(self, **draft):
        self.draft = draft

    async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
        return response_model.model_validate({
            "action_outcomes": [], "npc_introductions": [], "observable_consequences": ["Наступила тишина."], **self.draft
        }).model_dump(mode="json")


async def _plan(session, cid, scene, npc, pier, selection=None, **draft):
    snapshot = await WorldMomentumService(session).snapshot(cid, scene)
    if snapshot["sources"]:
        draft["thread_reviews"] = {
            s["thread_id"]: {"status": "active", "evidence": "E0"} for s in snapshot["sources"]
        }
    if selection is not None:
        draft["world_move"]["thread_id"] = next(
            s["thread_id"] for s in snapshot["sources"] if s.get("te2_thread_id") == str(selection))
    contract = PlayerIntentContract(summary="Жду известий.")
    decision = await TurnOutcomeResolver(Router(**draft)).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content=f"Physically present characters: Йонас [id={npc}]")],
        contract.summary, contract, initiative=(InitiativePolicy(), snapshot),
        known_cast={str(npc): "Йонас"}, known_places={str(pier): "Пристань"},
    )
    return await ActionPlanCompiler(session).compile(cid, contract, decision)


async def _authority(session, cid, scene, plan):
    return await TurnAuthorityService(session).build(
        campaign_id=cid, trigger_turn_id=uuid4(), player_input="Жду известий.",
        source_scene_id=scene, target_scene_id=scene, plan=plan, acting_character_id=None,
    )


@pytest.mark.asyncio
async def test_closed_thread_cannot_borrow_a_namesakes_authority(db_session):
    cid, scene, npc, _, pier = await _world(db_session)
    for _ in range(2):
        await _publish(db_session, cid, scene, "Договорились.", opened_threads=[OpenedThread(summary=SUMMARY)])
    selected = UUID(await db_session.scalar(select(WorldThread.id)))
    plan = await _plan(db_session, cid, scene, npc, pier, selected,
                       world_move={"kind": "information", "outcome": NEWS})
    assert (await _authority(db_session, cid, scene, plan)).world_move is not None
    await _publish(db_session, cid, scene, "Отменяем первую встречу.", world_thread_closures=[
        WorldThreadClosure(thread_id=selected, source=SUMMARY, status="superseded", evidence="Отмена.")])
    authority = await _authority(db_session, cid, scene, plan)
    assert authority.world_move is None
    assert NEWS not in authority.outcome_preview()
    assert plan.world_move.thread_id == selected
