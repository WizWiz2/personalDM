"""A successful inspection can cite its own finding instead of generating the same text twice."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db.repositories.turn_repo import TurnRepository
from app.db.truth_engine_table import FluentAssertion
from app.providers.llm_provider import LLMProvider
from app.models.turn import ChatMessage, TurnCreate
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.outcome_fact_ledger import OutcomeFactLedger
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_outcome_resolver import TurnOutcomeResolver, _outcome_wire_model
from app.services.turn_planner import TurnPlanningError
from tests.test_qa415_information import ANSWERS, TEXT, _intent
from tests.test_qa415_meetings import Router
from tests.test_turn_saga_world_move import _world

pytestmark = [pytest.mark.asyncio, pytest.mark.interagent_contract_enforced]


async def resolve(contract, ref, *, answers=None, resolution="auto_success"):
    step = dict(action_index=0, resolution=resolution, observable_outcome={"finding": ref})
    if resolution == "blocked":
        step["blocking_reason"] = "Дверь заперта."
    router = Router(answers=ANSWERS if answers is None else answers, action_outcomes=[step])
    npc = contract.addressed_character_id
    return await TurnOutcomeResolver(router).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content=f"Physically present characters: Йонас [id={npc}]")],
        TEXT, contract, known_cast={str(npc): "Йонас"})


async def test_one_finding_survives_execution_and_history_without_promoting_it_to_a_fact(file_db):
    async with file_db() as session:
        cid, scene, npc, _, _ = await _world(session)
        contract = _intent(npc)
        decision = await resolve(contract, "Q2")
        expected = ANSWERS["Q2"]["detail"]
        assert decision.action_outcomes[0].observable_outcome == expected
        assert decision.information_results[2].detail == expected
        assert decision.information_results[2].source == "inspection"
        assert decision.information_results[0].speaker_id == npc
        plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
        turns = TurnRepository(session)
        user = await turns.create(cid, TurnCreate(role="user", content=TEXT, scene_id=scene))
        executor = ActionSequenceExecutor(session)
        report = await executor.execute(cid, scene, user.id, plan.action_sequence)
        await executor.mark_applied(report.sequence_id)
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        authority = await TurnAuthorityService(session).build(
            campaign_id=cid, trigger_turn_id=user.id, player_input=TEXT, source_scene_id=scene,
            target_scene_id=scene, plan=plan, acting_character_id=None)
        await TurnOutcomeMaterializer(session).materialize(authority, source_turn_id=user.id)
        assistant = await turns.create(cid, TurnCreate(
            role="assistant", content="Засов погнут.", scene_id=scene, parent_turn_id=user.id,
            context_snapshot={"turn_authority": authority.model_dump(mode="json")}))
        assert await OutcomeFactLedger(session).record(authority, assistant.id) == 0
        await session.commit()
    async with file_db() as check:
        history = (await TurnRepository(check).get_history(cid))[-1].model_dump(mode="json")
        assert any(expected in line for line in history["information"])
        assert not (await check.scalars(select(FluentAssertion).where(
            FluentAssertion.campaign_id == str(cid)))).all()


@pytest.mark.parametrize("case", ["witness", "document", "unknown", "unavailable", "duplicate", "blocked"])
async def test_no_cross_source_or_failed_finding_can_supply_an_action_result(case):
    contract = _intent(uuid4())
    answers = dict(ANSWERS)
    ref = {"witness": "Q0", "unknown": "Q9"}.get(case, "Q2")
    if case == "document":
        contract.inquiries[2].source = "document"
        contract.actions[0].expected_effect = "item_read"
        contract.actions[0].subject_item_id = uuid4()
    if case == "unavailable":
        answers["Q2"] = {"status": "unavailable", "detail": "Темно."}
    if case == "duplicate":
        contract.inquiries.append(contract.inquiries[-1].model_copy(update={"question": "А ручка?"}))
        answers["Q3"] = answers["Q2"]
    with pytest.raises(TurnPlanningError):
        await resolve(contract, ref, answers=answers, resolution="blocked" if case == "blocked" else "auto_success")


async def test_even_another_successful_inspection_cannot_borrow_its_neighbours_finding():
    from pydantic import ValidationError
    from tests.test_qa416_strict_outcome import _check_refs

    contract = _intent(uuid4())
    questions = [contract.inquiries[2], contract.inquiries[2].model_copy(update={"action_index": 1}),
                 contract.inquiries[0]]
    model = _outcome_wire_model(2, inquiries=tuple(questions), allow_choice=False,
                                movement_indices=set(), observation_indices={0, 1})
    strict = LLMProvider._strict_schema(LLMProvider._compact_schema(model.model_json_schema()))
    _check_refs(strict)
    assert set(strict["$defs"]["OwnFinding"]["properties"]["finding"]["enum"]) == {"Q0", "Q1"}
    answers = dict(Q0=ANSWERS["Q2"], Q1={"status": "answered", "detail": "Пломба цела."}, Q2=ANSWERS["Q0"])
    steps = [dict(action_index=i, resolution="auto_success", observable_outcome={"finding": f"Q{i}"})
             for i in range(2)]
    draft = model.model_validate(dict(action_outcomes=list(reversed(steps)), answers=answers))
    assert [s.observable_outcome for s in draft.action_outcomes] == ["Пломба цела.", ANSWERS["Q2"]["detail"]]
    with pytest.raises(ValidationError):
        model.model_validate(dict(action_outcomes=[steps[0], {**steps[1], "observable_outcome": {"finding": "Q0"}}],
                                  answers=answers))
