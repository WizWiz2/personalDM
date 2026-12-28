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


@pytest.mark.asyncio
@pytest.mark.parametrize("phases", [["morning"], ["dawn", "morning"], ["morning", "night"]])
async def test_crossed_and_simultaneous_phase_deadlines_publish_in_order_and_undo(file_db, monkeypatch, phases):
    from app.models.player_intent import ActionOutcomeDecision
    from app.services.authority_narration_pipeline import AuthorityNarrationPipeline, AuthorityNarrationResult
    from app.services.narration_publication_guard import NarrationPublicationGuard
    from app.services.scene_state_service import SceneStateService
    from app.services.turn_saga import TurnSaga
    from app.services.turn_undo_service import TurnUndoService

    effects = ["Касса прекратила продажу.", "Закончился приём писем.", "Началась посадка на паром."]
    schedule = [{"due_phase": phase, "consequence": effect, "source": SOURCE}
                for phase, effect in zip(["morning", "dawn", "dawn"], effects)]
    async with file_db() as session:
        cid, scene, *_ = await _setup(session, schedule)
        clock = await SceneStateService(session).ensure_runtime_state(scene)
        clock.world_time_label = "night"
        await session.commit()
        keys = [d["deadline_id"] for d in await WorldMomentumService(session).scheduled_deadlines(cid)]

    async def plan(self, **kw):
        contract = PlayerIntentContract(summary="Ожидаю открытия.", actions=[
            {"action_type": "wait", "intent": "Ожидаю.", "time_after": phase} for phase in phases
        ])
        snapshot = await WorldMomentumService(self._session).snapshot(cid, scene)
        decision = apply_due_deadline(TurnOutcomeDecision(
            resolution="sequence",
            action_outcomes=[ActionOutcomeDecision(action_index=i, resolution="auto_success",
                observable_outcome="Время прошло.", safe_mundane=True) for i in range(len(phases))]
        ), contract, snapshot)
        return await ActionPlanCompiler(self._session).compile(cid, contract, decision), {}

    async def generate(self, **kw):
        return AuthorityNarrationResult(text="За окном тихо.", telemetry={})

    monkeypatch.setattr(TurnSaga, "_plan", plan)
    monkeypatch.setattr(AuthorityNarrationPipeline, "generate", generate)
    result = await _play(file_db, cid, scene)
    assert "Generation failed" not in result, result
    async with file_db() as session:
        from app.models.turn_authority import TurnAuthority
        turn = await session.scalar(select(Turn).where(Turn.role == "assistant"))
        authority = TurnAuthority.model_validate(json.loads(turn.context_snapshot)["turn_authority"])
        assert authority.scene_time == phases[-1]
        assert authority.outcome_preview()[-3:] == [effects[1], effects[2], effects[0]]
        text = NarrationPublicationGuard.include_critical_world_outcome(authority, "Утро.")
        assert all(text.count(effect) == 1 for effect in effects)
        events = (await session.scalars(select(Event).where(Event.id.in_(keys)).order_by(Event.created_at))).all()
        assert [e.id for e in events] == [keys[1], keys[2], keys[0]]
        assert [e.world_time for e in events] == ["dawn", "dawn", "morning"]
        assert len(events) == 3 and all(json.loads(e.source_turns) == [turn.id] for e in events)
        assert not await WorldMomentumService(session).scheduled_deadlines(cid)
        assert await TurnUndoService(session).undo_last_pair(cid)
        await session.commit()
    async with file_db() as check:
        assert (await SceneStateService(check).get(cid, scene)).world_time_label == "night"
        assert [d["deadline_id"] for d in await WorldMomentumService(check).scheduled_deadlines(cid)] == keys


@pytest.mark.asyncio
async def test_confirmed_occurrence_does_not_disappear_when_clock_is_due(db_session):
    from app.services.scene_state_service import SceneStateService
    from tests.test_qa415_meetings import _authority
    phase = {"due_phase": "night", "source": SOURCE, "consequence": "Смена смотрителя закончилась."}
    cid, scene, *_ = await _setup(db_session, [DUE, phase])
    clock = await SceneStateService(db_session).ensure_runtime_state(scene)
    clock.world_time_label = "night"
    await db_session.commit()
    plan = await _plan(db_session, cid, scene)
    authority = await _authority(db_session, cid, scene, plan)
    assert authority.world_move.due_event is not None
    assert phase["consequence"] in authority.observable_consequences
    for payload in (authority.validator_payload(), authority.narrator_payload()):
        assert [d["outcome"] for d in payload["additional_deadlines"]] == [phase["consequence"]]
    assert authority.world_move.outcome in authority.observable_consequences


def test_deadline_receipt_is_visible_even_after_six_independent_steps():
    from app.models.turn_authority import PlannedWorldMove, TurnAuthority
    from app.services import provisional_narration
    move = PlannedWorldMove(kind="deadline", source=SOURCE, outcome=EFFECT, due_phase="night", deadline_id=uuid4())
    turn = uuid4()
    authority = TurnAuthority(
        campaign_id=uuid4(), trigger_turn_id=turn, player_input="Дожидаюсь ночи.",
        action_sequence={"steps": [
            {"step_index": i, "action_type": "wait", "status": "completed",
             "observable_outcome": f"Прошёл час {i}."} for i in range(6)
        ]}, world_move=move,
    )
    try:
        provisional_narration.publish_outcome(turn, authority.outcome_preview())
        assert provisional_narration.read_outcome(turn) == [
            *[f"Прошёл час {i}." for i in range(6)], EFFECT
        ]
    finally:
        provisional_narration.clear(turn)


def test_occurrence_choice_cannot_use_a_different_kind_of_thread_or_override_the_effect():
    from app.services.turn_outcome_resolver import _outcome_wire_model
    threads = {
        "a": {"source": SOURCE, "deadline_id": str(uuid4()), "due_event": TRIGGER},
        "b": {"source": SOURCE, "deadline_id": str(uuid4()), "due_phase": "night"},
        "c": {"source": "Пассажир ищет пропавший багаж."},
    }
    wire = _outcome_wire_model(
        0, world_threads=dict.fromkeys(threads, False), thread_sources=threads,
        world_kinds=("information", "deadline"), review_evidence="С пристани видна гавань.",
    )

    def choose(**move):
        return wire.model_validate({
            "action_outcomes": [], "npc_introductions": [], "observable_consequences": ["Ветер стих."],
            "thread_reviews": {k: {"status": "active", "evidence": "E0"} for k in threads},
            "world_move": move,
        }).world_move

    assert choose(kind="occurrence", thread_id="a").thread_id == "a"
    assert choose(kind="information", thread_id="c", outcome=EFFECT).thread_id == "c"
    assert choose(kind="occurrence", thread_id="b") is None
    assert choose(kind="occurrence", thread_id="c") is None
    assert choose(kind="occurrence", thread_id="a", outcome=EFFECT) is None
    assert choose(kind="information", thread_id="a", outcome=EFFECT) is None


async def _reviewed_plan(session, cid, scene, *, pressure=False, status="resolved", evidence="A0", requires=None):
    """QA-415 D43/D45: the milestone is confirmed in the review of a wait result."""
    from tests.test_qa415_meetings import Router

    snapshot = await WorldMomentumService(session).snapshot(cid, scene)
    reviews = {}
    move = None
    for source in snapshot["sources"]:
        key = source["thread_id"]
        if source.get("due_event"):
            reviews[key] = {"status": status, "evidence": evidence, "requires": requires}
        else:
            reviews[key] = {"status": "active", "evidence": "E0"}
            if pressure:
                move = {"kind": "pressure", "thread_id": key, "outcome": "Проверка багажа задерживает высадку."}
    contract = PlayerIntentContract(summary="Ожидаю и осматриваю причал.", actions=[
        {"action_type": "wait", "intent": "Жду."},
        {"action_type": "observation", "intent": "Осматриваю причал."},
    ])
    router = Router(world_move=move, thread_reviews=reviews, action_outcomes=[
        {"action_index": i, "resolution": "auto_success", "safe_mundane": True, "observable_outcome": text}
        for i, text in enumerate(("Канаты закреплены.", "Виден причал."))
    ])
    decision = await TurnOutcomeResolver(router).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content="Пассажиры проходят проверку.")],
        contract.summary, contract, initiative=(InitiativePolicy(), snapshot),
    )
    return await ActionPlanCompiler(session).compile(cid, contract, apply_due_deadline(decision, contract, snapshot))


@pytest.mark.asyncio
@pytest.mark.parametrize("pressure", [True, False])
async def test_reviewed_event_publishes_once_alongside_independent_move_and_replays(file_db, monkeypatch, pressure):
    from app.models.turn_authority import TurnAuthority
    from app.services.authority_narration_pipeline import AuthorityNarrationPipeline, AuthorityNarrationResult
    from app.services.scene_state_service import SceneStateService
    from app.services.turn_saga import TurnSaga
    from app.services.turn_undo_service import TurnUndoService

    async with file_db() as session:
        cid, scene, *_ = await _setup(session)
        runtime = await SceneStateService(session).ensure_runtime_state(scene)
        runtime.active_conflict = "Проверка документов всех пассажиров"
        await session.commit()
        [due] = await WorldMomentumService(session).scheduled_deadlines(cid)
        key = due["deadline_id"]

    async def plan(self, **kw):
        return await _reviewed_plan(self._session, cid, scene, pressure=pressure, requires=[0]), {}

    async def generate(self, **kw):
        from app.services.narration_publication_guard import NarrationPublicationGuard
        text = NarrationPublicationGuard.include_critical_world_outcome(kw["authority"], "У кнехтов скрипят канаты.")
        return AuthorityNarrationResult(text=text, telemetry={})

    monkeypatch.setattr(TurnSaga, "_plan", plan)
    monkeypatch.setattr(AuthorityNarrationPipeline, "generate", generate)
    for repeat in (False, True):
        result = await _play(file_db, cid, scene)
        assert "Generation failed" not in result, result
        async with file_db() as check:
            turn = await check.scalar(select(Turn).where(Turn.role == "assistant", Turn.status == "active"))
            auth = TurnAuthority.model_validate(json.loads(turn.context_snapshot)["turn_authority"])
            assert [str(m.deadline_id) for m in auth.deadline_moves()] == [key]
            assert auth.outcome_preview().count(due["outcome"]) == 1
            assert auth.world_move.kind == ("pressure" if pressure else "deadline")
            assert turn.content.count(EFFECT) == 1
            receipt = await check.get(Event, key)
            assert json.loads(receipt.source_turns) == [turn.id]
            effects = (await check.scalars(select(TruthEventRecord).where(
                TruthEventRecord.source_kind == "scheduled_world_event", TruthEventRecord.status == "active"))).all()
            [effect] = effects
            assert effect.source_turn_id == turn.id
            assert json.loads(effect.payload_json) == {"deadline_id": key, "trigger": TRIGGER, "trigger_actions": [0]}
            assert not await WorldMomentumService(check).scheduled_deadlines(cid)
            if pressure:
                event = await check.scalar(select(Event).where(Event.event_type == "world_initiative:pressure"))
                assert json.loads(event.source_turns) == [turn.id]
            if repeat:
                break
            assert await TurnUndoService(check).undo_last_pair(cid)
            await check.commit()
        async with file_db() as after:
            assert (await after.get(TruthEventRecord, effect.event_id)).status == "reverted"
            assert not await after.scalar(select(Event).where(Event.event_type.like("world_initiative:%")))
            assert await WorldMomentumService(after).scheduled_deadlines(cid) == [due]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,evidence,requires,failed,expected", [
    ("resolved", "A0", None, 1, True),
    ("resolved", "A0", [], 0, False),
    ("resolved", "A0", [1], 1, False),
    ("active", "A0", [0], None, False),
    ("resolved", "E0", [0], None, False),
    ("superseded", "A0", [0], None, False),
])
async def test_only_current_completed_action_evidence_can_trigger_schedule(
    db_session, status, evidence, requires, failed, expected,
):
    from tests.test_qa415_meetings import _authority
    cid, scene, *_ = await _setup(db_session)
    plan = await _reviewed_plan(db_session, cid, scene, status=status, evidence=evidence, requires=requires)
    assert not (await _authority(db_session, cid, scene, plan)).deadline_moves()
    plan.scene_transition.execution_report = {"steps": [
        {"source_action_index": i, "step_index": i, "action_type": "wait",
         "status": "completed" if i != failed else "blocked", "observable_outcome": TRIGGER["outcome"]}
        for i in range(2)
    ]}
    authority = await _authority(db_session, cid, scene, plan)
    assert bool(authority.deadline_moves()) is expected
    assert not authority.world_thread_closures


@pytest.mark.asyncio
async def test_review_cannot_survive_a_changed_agreement_or_a_late_failed_receipt(db_session):
    from tests.test_qa415_meetings import _authority

    cid, scene, *_ = await _setup(db_session)
    plan = await _reviewed_plan(db_session, cid, scene)
    plan.scene_transition.execution_report = {"steps": [
        {"step_index": 0, "source_action_index": 0, "status": "completed", "observable_outcome": "Судно у берега."},
    ]}
    auth = await _authority(db_session, cid, scene, plan)
    [move] = auth.deadline_moves()
    auth.action_sequence["steps"].append({"step_index": 1, "source_action_index": 0, "status": "blocked"})
    auth.retain_executed_effects()
    assert not auth.deadline_moves()
    assert move.outcome not in auth.outcome_preview()

    plan.scene_transition.execution_report["steps"] = plan.scene_transition.execution_report["steps"][:1]
    await SessionZeroService(db_session).update(cid, SessionZeroUpdate(custom_fields={
        "scheduled_deadlines": [{**DUE, "consequence": "Рейс продлён до вечера."}],
    }))
    [changed] = await WorldMomentumService(db_session).scheduled_deadlines(cid)
    assert str(move.deadline_id) == changed["deadline_id"] and move.outcome != changed["outcome"]
    assert not (await _authority(db_session, cid, scene, plan)).deadline_moves()


@pytest.mark.asyncio
async def test_rejected_independent_arrival_cannot_leave_a_confirmed_event_without_a_primary_move(db_session):
    from app.models.turn_authority import PlannedWorldMove
    from app.services.scene_state_service import SceneStateService
    from tests.test_qa415_meetings import _authority

    cid, scene, *_ = await _setup(db_session)
    runtime = await SceneStateService(db_session).ensure_runtime_state(scene)
    runtime.active_conflict = "Ожидание портового инспектора"
    await db_session.commit()
    plan = await _reviewed_plan(db_session, cid, scene)
    plan.scene_transition.execution_report = {"steps": [
        {"step_index": 0, "source_action_index": 0, "status": "completed", "observable_outcome": "Канаты натянуты."},
    ]}
    plan.world_move = PlannedWorldMove(kind="arrival", source=runtime.active_conflict,
                                       outcome="На борт поднялся инспектор.")
    plan.observable_consequences = [plan.world_move.outcome]
    auth = await _authority(db_session, cid, scene, plan)
    assert auth.world_move is not None and auth.world_move.due_event is not None
    assert not auth.additional_deadlines
    assert plan.world_move.outcome not in auth.outcome_preview()
