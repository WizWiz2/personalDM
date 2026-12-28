"""D-32/33: a scheduled world occurrence has identity independent of the scene clock."""

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.db.tables import Event, Turn
from app.db.truth_engine_table import TruthEventRecord
from app.models.game_master import InitiativePolicy
from app.models.player_intent import PlayerIntentContract, TurnOutcomeDecision
from app.models.session_zero import SessionZeroUpdate
from app.models.session_zero_interview import SessionZeroDeadline, SessionZeroInterviewDraft
from app.models.turn import ChatMessage
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.session_zero_agent import SessionZeroInterviewService
from app.services.session_zero_service import SessionZeroService
from app.services.turn_intent_pipeline import apply_due_deadline
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from app.services.world_momentum_service import WorldMomentumService
from tests.test_turn_saga_world_move import _play, _world

pytestmark = pytest.mark.interagent_contract_enforced

SOURCE = "Срок действия билета"
TRIGGER = {"kind": "arrival", "outcome": "Паром пришёл в восточную гавань."}
EFFECT = "Билет на переправу погашен."
DUE = {"source": SOURCE, "due_event": TRIGGER, "consequence": EFFECT}


def test_setup_requires_one_trigger_and_shows_the_agreed_world_event():
    deadline = SessionZeroDeadline.model_validate(DUE)
    draft = SessionZeroInterviewDraft()
    draft.world.scheduled_deadlines = [deadline]
    summary = SessionZeroInterviewService.summary(draft)
    assert deadline.due_phase is None
    assert TRIGGER["outcome"] in summary and EFFECT in summary
    for raw in ({**DUE, "due_phase": "morning"}, {**DUE, "due_event": None}):
        with pytest.raises(ValidationError):
            SessionZeroDeadline.model_validate(raw)


async def _setup(session, deadlines=None):
    cid, scene, npc, hall, pier = await _world(session)
    await SessionZeroService(session).update(
        cid, SessionZeroUpdate(custom_fields={"scheduled_deadlines": deadlines or [DUE]}),
    )
    await session.commit()
    return cid, scene, hall, pier


@pytest.mark.asyncio
async def test_phase_and_player_destination_do_not_select_an_event_deadline(db_session):
    cid, scene, _, pier = await _setup(db_session)
    snapshot = await WorldMomentumService(db_session).snapshot(cid, scene)
    assert snapshot["automatic_deadline"] is None
    [source] = snapshot["sources"]
    assert source["due_event"] == TRIGGER
    assert source["deadline_id"] == snapshot["scheduled_deadlines"][0]["deadline_id"]
    contract = PlayerIntentContract(
        summary="Иду на пристань на рассвете.", time_advance="dawn",
        actions=[{"action_type": "movement", "intent": "Иду на пристань.",
                  "destination_location": "Пристань", "destination_location_id": pier}],
    )
    assert apply_due_deadline(TurnOutcomeDecision(resolution="sequence"), contract, snapshot).world_move is None


async def _plan(session, cid, scene, choice=0, kind="occurrence"):
    from tests.test_qa415_meetings import Router
    snapshot = await WorldMomentumService(session).snapshot(cid, scene)
    sources = snapshot["sources"]
    contract = PlayerIntentContract(summary="Жду известий.")
    move = {"kind": kind, "thread_id": sources[choice]["thread_id"]} if choice is not None else None
    router = Router(world_move=move, thread_reviews={
        item["thread_id"]: {"status": "active", "evidence": "E0"} for item in sources
    })
    decision = await TurnOutcomeResolver(router).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content="С пристани видна гавань.")],
        contract.summary, contract, initiative=(InitiativePolicy(), snapshot),
    )
    decision = apply_due_deadline(decision, contract, snapshot)
    return await ActionPlanCompiler(session).compile(cid, contract, decision)


@pytest.mark.asyncio
async def test_bound_occurrence_uses_frozen_effect_and_rejects_a_cross_wired_plan(db_session):
    from tests.test_qa415_meetings import _authority
    later = {**DUE, "due_event": {"kind": "departure", "outcome": "Паром покинул гавань."},
             "consequence": "Касса закрылась до утра."}
    cid, scene, *_ = await _setup(db_session, [DUE, later])
    d1, d2 = await WorldMomentumService(db_session).scheduled_deadlines(cid)
    assert d1["deadline_id"] != d2["deadline_id"]
    assert (await _plan(db_session, cid, scene, None)).world_move is None
    plan = await _plan(db_session, cid, scene, 1)
    assert plan.world_move is not None
    authority = await _authority(db_session, cid, scene, plan)
    assert authority.world_move.deadline_id == UUID(d2["deadline_id"])
    assert authority.world_move.due_event.kind == "departure"
    assert later["consequence"] in authority.world_move.outcome
    assert authority.world_move.outcome in authority.outcome_preview()
    plan.world_move.deadline_id = UUID(d1["deadline_id"])
    rejected = await _authority(db_session, cid, scene, plan)
    assert rejected.world_move is None
    assert plan.world_move.outcome not in rejected.outcome_preview()


@pytest.mark.asyncio
async def test_published_event_and_deadline_retract_together_and_can_recur(file_db, monkeypatch):
    from app.services.authority_narration_pipeline import AuthorityNarrationPipeline, AuthorityNarrationResult
    from app.services.turn_saga import TurnSaga
    from app.services.turn_undo_service import TurnUndoService

    async with file_db() as session:
        cid, scene, hall, _ = await _setup(session)
        [deadline] = await WorldMomentumService(session).scheduled_deadlines(cid)
        key = deadline["deadline_id"]

    async def plan(self, **kw):
        return await _plan(self._session, cid, scene), {}

    async def generate(self, **kw):
        return AuthorityNarrationResult(text="За окном тихо.", telemetry={})

    monkeypatch.setattr(TurnSaga, "_plan", plan)
    monkeypatch.setattr(AuthorityNarrationPipeline, "generate", generate)
    for repeat in (False, True):
        result = await _play(file_db, cid, scene)
        assert "Generation failed" not in result, result
        async with file_db() as session:
            turn = await session.scalar(select(Turn).where(Turn.role == "assistant", Turn.status == "active"))
            move = json.loads(turn.context_snapshot)["turn_authority"]["world_move"]
            assert move and move["deadline_id"] == key
            assert move["due_event"] == TRIGGER
            assert (await session.get(Event, key)).event_type == "world_initiative:deadline"
            records = (await session.scalars(select(TruthEventRecord).where(
                TruthEventRecord.source_kind == "scheduled_world_event"))).all()
            [active] = [r for r in records if r.status == "active"]
            assert len(records) == 1 + int(repeat)
            assert active.source_turn_id == turn.id
            assert json.loads(active.payload_json)["deadline_id"] == key
            assert (await session.get(Event, active.event_id)).description == TRIGGER["outcome"]
            assert not await WorldMomentumService(session).scheduled_deadlines(cid)
            assert await TurnUndoService(session).undo_last_pair(cid)
            await session.commit()
        async with file_db() as session:
            assert await session.get(Event, key) is None
            assert (await session.get(TruthEventRecord, active.event_id)).status == "reverted"
            assert await WorldMomentumService(session).scheduled_deadlines(cid) == [deadline]
