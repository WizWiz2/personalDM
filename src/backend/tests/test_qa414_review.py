"""personalDM integration/perf-canon a6f13da4. Offline review of the QA-413 fixes.

Place in src/backend/tests. From src/backend run
    PDM_TEXT_PROVIDER=local PDM_TE2_SEMANTIC_MODE=writer python -m pytest -q tests/test_qa414_review.py

Exercises the real services with deterministic model responses. The legacy control
checks synchronous writes only. None of these tests measures provider or UI latency.
"""

import pytest
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Item
from app.models.turn import TurnCreate
from app.models.turn_authority import (
    TurnAuthority,
)
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_planner import ActionSequencePlan, ActionStepPlan
from tests.test_qa219_regressions import _world

pytestmark = [pytest.mark.interagent_contract_enforced, pytest.mark.asyncio]


async def test_cast_id_survives_compilation(db_session):
    from app.models.player_intent import PlayerIntentContract
    from app.services.action_plan_compiler import ActionPlanCompiler
    from app.services.turn_outcome_resolver import (
        _outcome_wire_model,
        normalize_outcome_draft,
    )

    cid, room, _, hero, npc, _, scene = await _world(db_session)
    contract = PlayerIntentContract(summary="Спрашиваю об Алисе.")
    wire = _outcome_wire_model(0, known_cast={str(hero): "Вера", str(npc): "Алиса"})
    intro = {
        "cast_id": str(npc),
        "canonical_name": "Алиса",
        "role": "архивариус",
        "reason": "Игрок спрашивает об Алисе.",
        "description": "Служащая архива в аккуратном тёмном костюме.",
        "appearance": "Женщина средних лет в очках и сером костюме без украшений.",
        "temporary_name": False,
        "personal_name_evidence": "Алиса",
    }
    draft = wire.model_validate(
        {
            "action_outcomes": [],
            "npc_introductions": [intro],
            "observable_consequences": ["Алиса кивает."],
        }
    )
    decision = normalize_outcome_draft(draft, contract)
    assert decision.npc_introductions[0].existing_entity_id == npc
    plan = await ActionPlanCompiler(db_session).compile(
        cid, contract, decision, player_input=contract.summary
    )
    assert plan.npc_introductions[0].existing_entity_id == npc


async def test_local_recipient_and_lender_are_distinct_even_when_labels_change(db_session):
    from app.models.turn_authority import PlannedNpcIntroduction, NewcomerItemHandoff
    from app.services.turn_outcome_resolver import _bound_relationship_changes, RelationshipChangeDraft
    cid, _, _, hero, _, letter, scene = await _world(db_session)
    item = await db_session.get(Item, str(letter))
    item.current_owner_id = str(hero)
    user = await TurnRepository(db_session).create(cid, TurnCreate(
        role="user", content="Зову гонца и хозяйку.", scene_id=scene))
    seq = await ActionSequenceExecutor(db_session).execute(cid, scene, user.id, ActionSequencePlan(
        steps=[ActionStepPlan(action_type="interaction", intent=user.content,
                              resolution="auto_success", observable_outcome="Оба подходят.")]))
    lender = RelationshipChangeDraft(op="new", subject=str(hero), object="npc:1",
                                     relation_type="долг", description="Долг хозяйке")
    authority = TurnAuthority(
        campaign_id=cid, trigger_turn_id=user.id, player_input=user.content, target_scene_id=scene,
        action_sequence=seq.model_dump(mode="json"),
        allowed_new_npcs=[
            PlannedNpcIntroduction(canonical_name="Гонец", local_ref="npc:2", reason="Подошёл на зов."),
            PlannedNpcIntroduction(canonical_name="Хозяйка", local_ref="npc:1", reason="Подошла на зов.")],
        newcomer_item_handoffs=[NewcomerItemHandoff(
            item_id=letter, newcomer_ref="npc:2", evidence="Гонец берёт письмо.")],
        relationship_changes=_bound_relationship_changes([lender], {}, {str(hero)}, {"npc:1", "npc:2"}),
    )
    outcome = await TurnOutcomeMaterializer(db_session).materialize(authority, source_turn_id=user.id)
    courier, hostess = outcome.introduced_character_ids
    assert item.current_owner_id == str(courier)
    assert [change.object_id for change in authority.relationship_changes] == [hostess]
