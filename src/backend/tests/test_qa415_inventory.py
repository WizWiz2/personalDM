"""QA-415: executable inventory, failed references and independent receipts."""

import pytest

from app.db.repositories.turn_repo import TurnRepository
from app.models.turn import TurnCreate
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.turn_authority_planner import CoordinatedTurnPlan
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_planner import ActionSequencePlan, ActionStepPlan
from tests.test_qa219_regressions import _world

pytestmark = pytest.mark.interagent_contract_enforced


@pytest.mark.asyncio
async def test_completed_step_after_failed_custody_survives_in_preview_and_memory(file_db):
    async with file_db() as session:
        cid, _, _, _, _, letter, scene = await _world(session)
        text = "Беру письмо, кладу его на стол. Отдельно осматриваю дверь."
        user = await TurnRepository(session).create(cid, TurnCreate(role="user", content=text, scene_id=scene))
        sequence = ActionSequencePlan(steps=[
            ActionStepPlan(source_action_index=i, action_type="inventory", intent=verb, item_id=letter,
                           inventory_operation=verb, resolution="auto_success", observable_outcome="Ложный успех.")
            for i, verb in enumerate(("take", "drop"))
        ] + [ActionStepPlan(source_action_index=2, action_type="observation", intent="Осмотреть дверь.",
                            resolution="auto_success", observable_outcome="На двери три петли.")])
        report = await ActionSequenceExecutor(session).execute(cid, scene, user.id, sequence)
        await session.commit()
        trigger = user.id
    async with file_db() as check:
        report = await ActionSequenceExecutor(check).get(report.sequence_id)
        assert [s.status for s in report.steps] == ["blocked", "skipped", "completed"]
        plan = CoordinatedTurnPlan(player_intent=text, resolution="sequence", action_sequence=sequence)
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        auth = await TurnAuthorityService(check).build(
            campaign_id=cid, trigger_turn_id=trigger, player_input=text,
            source_scene_id=scene, target_scene_id=scene, plan=plan, acting_character_id=None)
        expected = [report.steps[0].public_blocking_reason, report.steps[2].observable_outcome]
        assert auth.observable_consequences == expected
        assert auth.outcome_preview() == expected
        assert auth.narrator_payload()["observable_consequences"] == expected
        assert [s["outcome"] for s in auth.validator_payload()["executed_steps"]] == expected
