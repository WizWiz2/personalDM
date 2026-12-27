"""The confirmed clock, scheduled consequence and undo share a publication."""

import json
from uuid import UUID

import pytest
from sqlalchemy import select

from app.db.tables import Event, Turn
from app.models.player_intent import (
    ActionOutcomeDecision,
    PlayerActionIntent,
    PlayerIntentContract,
    TurnOutcomeDecision,
)
from app.models.session_zero import SessionZeroUpdate
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.authority_narration_pipeline import (
    AuthorityNarrationPipeline,
    AuthorityNarrationResult,
)
from app.services.scene_state_service import SceneStateService
from app.services.session_zero_service import SessionZeroService
from app.services.turn_intent_pipeline import apply_due_deadline
from app.services.turn_saga import TurnSaga
from app.services.turn_undo_service import TurnUndoService
from app.services.world_momentum_service import WorldMomentumService
from tests.test_turn_saga_world_move import _play, _world

pytestmark = pytest.mark.interagent_contract_enforced
SOURCE = "Договор аренды с архивом"
EFFECT = "Право доступа в архив истекло."
LATER = "Архив передал ключи следующему хранителю."


async def _setup(session):
    cid, scene, *_ = await _world(session)
    await SessionZeroService(session).update(
        cid,
        SessionZeroUpdate(
            custom_fields={
                "scheduled_deadlines": [
                    {"source": SOURCE, "due_phase": phase, "consequence": consequence}
                    for phase, consequence in [("dawn", EFFECT), ("morning", LATER)]
                ]
            }
        ),
    )
    runtime = await SceneStateService(session).ensure_runtime_state(scene)
    runtime.world_time_label = "night"
    runtime.world_time_order = 17
    await session.commit()
    return cid, scene


def _wait(monkeypatch, scene, *, blocked=False):
    async def plan(self, **kw):
        campaign = kw["campaign_id"]
        contract = PlayerIntentContract(
            summary="Дождаться рассвета.",
            time_advance="dawn",
            actions=[PlayerActionIntent(action_type="wait", intent="Жду рассвета.")],
        )
        momentum = await WorldMomentumService(self._session).snapshot(campaign, scene)
        result = (
            ActionOutcomeDecision(
                action_index=0, resolution="blocked", blocking_reason="Ждать невозможно."
            )
            if blocked
            else ActionOutcomeDecision(
                action_index=0,
                resolution="auto_success",
                observable_outcome="Ожидание завершилось.",
                safe_mundane=True,
            )
        )
        decision = apply_due_deadline(
            TurnOutcomeDecision(resolution="sequence", action_outcomes=[result]), contract, momentum
        )
        compiled = await ActionPlanCompiler(self._session).compile(campaign, contract, decision)
        return compiled, {"status": "completed"}

    async def generate(self, **kw):
        return AuthorityNarrationResult(text="За окном тихо.", telemetry={})

    monkeypatch.setattr(TurnSaga, "_plan", plan)
    monkeypatch.setattr(AuthorityNarrationPipeline, "generate", generate)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
async def test_deadline_follows_executed_clock_and_rolls_back(file_db, monkeypatch, blocked):
    async with file_db() as session:
        cid, scene = await _setup(session)
    _wait(monkeypatch, scene, blocked=blocked)
    result = await _play(file_db, cid, scene)
    assert "Generation failed" not in result, result
    async with file_db() as check:
        assistant = await check.scalar(select(Turn).where(Turn.role == "assistant"))
        authority = json.loads(assistant.context_snapshot)["turn_authority"]
        events = (
            await check.scalars(
                select(Event).where(Event.event_type == "world_initiative:deadline")
            )
        ).all()
        if blocked:
            assert authority["scene_time"] == "night"
            assert not events and authority["world_move"] is None
            assert EFFECT not in authority["observable_consequences"]
            return
        assert authority["scene_time"] == "dawn"
        assert authority["world_move"] and authority["world_move"]["outcome"] == EFFECT
        assert authority["observable_consequences"] == ["Ожидание завершилось.", EFFECT]
        assert len(events) == 1 and json.loads(events[0].source_turns) == [assistant.id]
        monitor = WorldMomentumService(check)
        assert (await monitor.snapshot(cid, UUID(assistant.scene_id)))["automatic_deadline"] is None
        assert [
            s["due_phase"]
            for s in await monitor.threads(cid, UUID(assistant.scene_id))
            if s.get("due_phase")
        ] == ["morning"]
        assert await TurnUndoService(check).undo_last_pair(cid)
        await check.commit()
    async with file_db() as check:
        state = await SceneStateService(check).get(cid, scene)
        assert state.world_time_label == "night"
        assert state.world_time_order == 17
        assert not await check.scalar(
            select(Event.id).where(Event.event_type == "world_initiative:deadline")
        )
        assert [
            s["due_phase"]
            for s in await WorldMomentumService(check).threads(cid, scene)
            if s.get("due_phase")
        ] == ["dawn", "morning"]


@pytest.mark.asyncio
async def test_action_clock_selects_the_frozen_consequence_by_id(db_session):
    cid, scene = await _setup(db_session)
    snapshot = await WorldMomentumService(db_session).snapshot(cid, scene)
    contract = PlayerIntentContract(
        summary="Жду утра.",
        actions=[PlayerActionIntent(action_type="wait", intent="Жду утра.", time_after="morning")],
    )
    decision = apply_due_deadline(TurnOutcomeDecision(resolution="sequence"), contract, snapshot)
    assert decision.world_move and decision.world_move.outcome == LATER
    assert str(decision.world_move.deadline_id) == snapshot["scheduled_deadlines"][1]["deadline_id"]
