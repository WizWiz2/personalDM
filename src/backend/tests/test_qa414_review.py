"""personalDM integration/perf-canon a6f13da4. Offline review of the QA-413 fixes.

Place in src/backend/tests. From src/backend run
    PDM_TEXT_PROVIDER=local PDM_TE2_SEMANTIC_MODE=writer python -m pytest -q tests/test_qa414_review.py

Exercises the real services with deterministic model responses. The legacy control
checks synchronous writes only. None of these tests measures provider or UI latency.
"""

import pytest
from app.config import settings
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Item, RelationshipAssertion
from app.db.truth_engine_table import WorldThread
from app.models.turn import TurnCreate
from app.models.turn_authority import (
    OpenedThread,
    RelationshipChange,
    TurnAuthority,
)
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.relationship_ledger import record_relationship_changes
from app.services.turn_authority_planner import CoordinatedTurnPlan
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_planner import ActionSequencePlan, ActionStepPlan
from app.services.world_initiative_ledger import WorldInitiativeLedger
from sqlalchemy import func, select
from tests.test_qa219_regressions import _world
from tests.test_qa413_newcomer_handoff import BOY
from tests.test_qa413_shown_prefix import _run

pytestmark = [pytest.mark.interagent_contract_enforced, pytest.mark.asyncio]


async def test_repaired_first_sentence_is_also_shown(db_session):
    final, shown, _ = await _run(
        db_session,
        ["Рэт говорит: «Я вхожу». Рэт выбирает стул.", "Дежурный ждёт у двери. Он хмурится."],
    )
    assert final.text
    assert shown, "A successful repair published prose without a verified preview"
    assert all(final.text.startswith(prefix) for prefix in shown)


async def test_newcomer_receipt_and_both_payloads_agree(file_db):
    async with file_db() as session:
        await _check_custody(session, file_db)


async def _check_custody(db_session, file_db):
    cid, _, _, hero, npc, letter, scene = await _world(db_session)
    item = await db_session.get(Item, str(letter))
    item.current_owner_id = str(hero)
    await db_session.flush()
    from types import SimpleNamespace

    from app.models.item_state import ItemStateSnapshot
    from app.models.player_intent import PlayerActionIntent, PlayerIntentContract
    from app.models.turn import ChatMessage
    from app.services.turn_outcome_resolver import TurnOutcomeResolver

    offer = "Покличу мальчонку и вложу письмо ему в ладонь."

    class Router:
        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate(
                {
                    "action_outcomes": [
                        {
                            "action_index": 0,
                            "resolution": "auto_success",
                            "safe_mundane": True,
                            "npc_response": "accepted",
                            "observable_outcome": "Мальчонка подходит.",
                        }
                    ],
                    "npc_introductions": [
                        {
                            "cast_id": "newcomer",
                            "canonical_name": BOY,
                            "role": "продавец сухарей",
                            "reason": "Подошёл на оклик.",
                            "description": "Худой мальчонка с корзинкой сухарей на сгибе локтя.",
                            "appearance": "Вихрастый, в латаной рубахе, босой, с цепким взглядом.",
                        }
                    ],
                    "player_item_handoffs": [
                        {
                            "item_id": str(letter),
                            "recipient_id": "newcomer",
                            "offer_evidence": "вложу письмо ему в ладонь",
                            "evidence": "Мальчонка сжимает письмо.",
                            "after_action_index": 0,
                        }
                    ],
                    "observable_consequences": ["Мальчонка сжимает письмо."],
                }
            ).model_dump(mode="json")

    from app.services.planning_context import ITEM_POSITIONS_HEADER

    letter_state = ItemStateSnapshot(
        item_id=letter, name="письмо Оста Эндлина", owner_id=hero, owner_name="Вера"
    )
    context = "\n".join(
        [
            "Архив.",
            f"Controlled character: {hero}",
            f"Physically present characters: Вера [id={hero}], Алиса [id={npc}]",
            ITEM_POSITIONS_HEADER,
            letter_state.model_dump_json(),
        ]
    )
    contract = PlayerIntentContract(
        summary=offer, actions=[PlayerActionIntent(action_type="interaction", intent=offer)]
    )
    decision = await TurnOutcomeResolver(Router()).resolve(
        SimpleNamespace(),
        [ChatMessage(role="system", content=context)],
        offer,
        contract,
        known_cast={str(hero): "Вера", str(npc): "Алиса"},
    )
    from app.services.action_plan_compiler import ActionPlanCompiler

    plan = await ActionPlanCompiler(db_session).compile(cid, contract, decision, player_input=offer)
    user = await TurnRepository(db_session).create(
        cid, TurnCreate(role="user", content=offer, scene_id=scene)
    )
    seq = plan.action_sequence
    execution = await ActionSequenceExecutor(db_session).execute(cid, scene, user.id, seq)
    plan.scene_transition.execution_report = execution.model_dump(mode="json")
    auth = await TurnAuthorityService(db_session).build(
        campaign_id=cid,
        trigger_turn_id=user.id,
        player_input=offer,
        source_scene_id=scene,
        target_scene_id=scene,
        plan=plan,
        acting_character_id=None,
    )
    outcome = await TurnOutcomeMaterializer(db_session).materialize(auth, source_turn_id=user.id)
    await db_session.commit()
    (boy,) = outcome.introduced_character_ids
    async with file_db() as reader:
        item = await reader.get(Item, str(letter))
    assert (
        item.current_owner_id == str(boy) == auth.inventory_receipts()[-1]["item_result_owner_id"]
    )
    owners = {
        name: next(
            row["owner_id"] for row in payload["item_states"] if row["item_id"] == str(letter)
        )
        for name, payload in [
            ("validator", auth.validator_payload()),
            ("narrator", auth.narrator_payload()),
        ]
    }
    assert owners == {"validator": str(boy), "narrator": str(boy)}


async def test_legacy_allows_synchronous_typed_writes(file_db, monkeypatch):
    monkeypatch.setattr(settings, "TE2_SEMANTIC_MODE", "legacy")
    async with file_db() as db_session:
        await _write_typed_outcome(db_session)
    async with file_db() as reader:
        counts = [
            await reader.scalar(select(func.count()).select_from(t))
            for t in (WorldThread, RelationshipAssertion)
        ]
        assert counts == [1, 1]


async def _write_typed_outcome(db_session):
    cid, _, _, hero, npc, letter, scene = await _world(db_session)
    turns = TurnRepository(db_session)
    user = await turns.create(
        cid, TurnCreate(role="user", content="В долг до завтра.", scene_id=scene)
    )
    assistant = await turns.create(
        cid, TurnCreate(role="assistant", content="Ответ.", scene_id=scene, parent_turn_id=user.id)
    )
    auth = TurnAuthority(
        campaign_id=cid,
        trigger_turn_id=user.id,
        player_input=user.content,
        target_scene_id=scene,
        relationship_changes=[
            RelationshipChange(
                op="new",
                subject_id=hero,
                object_id=npc,
                relation_type="долг",
                description="Вернуть монету.",
            )
        ],
        opened_threads=[
            OpenedThread(summary="Вернуть монету до завтра.", related_entity_ids=[hero, npc])
        ],
    )
    await WorldInitiativeLedger(db_session).record(auth, assistant.id)
    await record_relationship_changes(db_session, auth, assistant.id)
    await db_session.commit()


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


@pytest.mark.parametrize(("requires", "expected"), [([0], 1), ([1], 0), ([0, 1], 0), (None, 0)])
async def test_independent_debt_survives_later_failed_take(db_session, requires, expected):
    cid, room, _, hero, npc, letter, scene = await _world(db_session)
    text = "Покупаю у Алисы чернила в долг до полудня. Затем пытаюсь взять чужое письмо."
    user = await TurnRepository(db_session).create(
        cid, TurnCreate(role="user", content=text, scene_id=scene)
    )
    sequence = ActionSequencePlan(
        steps=[
            ActionStepPlan(
                source_action_index=0,
                action_type="interaction",
                intent="Купить в долг.",
                resolution="auto_success",
                observable_outcome="Алиса разрешает заплатить завтра.",
            ),
            ActionStepPlan(
                source_action_index=1,
                action_type="inventory",
                item_id=letter,
                inventory_operation="take",
                intent="Взять чужое письмо.",
                observable_outcome="Вера берёт письмо.",
                resolution="auto_success",
            ),
        ]
    )
    plan = CoordinatedTurnPlan(
        player_intent=text,
        resolution="sequence",
        action_sequence=sequence,
        relationship_changes=[
            RelationshipChange(
                op="new",
                subject_id=hero,
                object_id=npc,
                relation_type="долг",
                description="Вера должна Алисе монету до полудня.",
                requires=requires,
            )
        ],
        opened_threads=[
            OpenedThread(
                summary="Заплатить Алисе до полудня.",
                requires=requires,
                related_entity_ids=[hero, npc],
            )
        ],
    )
    execution = await ActionSequenceExecutor(db_session).execute(cid, scene, user.id, sequence)
    assert [step.status for step in execution.steps] == ["completed", "blocked"]
    plan.scene_transition.execution_report = execution.model_dump(mode="json")
    auth = await TurnAuthorityService(db_session).build(
        campaign_id=cid,
        trigger_turn_id=user.id,
        player_input=text,
        source_scene_id=scene,
        target_scene_id=scene,
        plan=plan,
        acting_character_id=None,
    )
    assert (len(auth.relationship_changes), len(auth.opened_threads)) == (expected, expected)


async def test_invalid_optional_offscreen_identity_keeps_independent_observation():
    """An unsupported offscreen identity must neither appear nor veto the inspection."""
    from types import SimpleNamespace

    from app.models.player_intent import PlayerActionIntent, PlayerIntentContract
    from app.models.turn import ChatMessage
    from app.services.turn_outcome_resolver import TurnOutcomeResolver

    text = "Осматриваю печать на письме. Здесь упомянут Олест?"
    contract = PlayerIntentContract(
        summary=text,
        actions=[
            PlayerActionIntent(action_type="observation", intent="Осмотреть печать на письме.")
        ],
        named_absent_people=["Олест"],
    )

    class Router:
        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate(
                {
                    "action_outcomes": [
                        {
                            "action_index": 0,
                            "resolution": "auto_success",
                            "observable_outcome": "На печати видна трещина.",
                        }
                    ],
                    "npc_introductions": [],
                    "absent_people": [
                        {
                            "cast_id": "newcomer",
                            "mentioned_name": "Олест",
                            "canonical_name": "Секретарь",
                            "role": "секретарь",
                            "temporary_name": False,
                            "personal_name_evidence": "Секретарь",
                            "reason": "Должность указана на письме.",
                            "description": "Служащий архива, чья должность указана в письме.",
                            "appearance": "Мужчина средних лет в очках и сером костюме без украшений.",
                        }
                    ],
                    "observable_consequences": ["На печати видна трещина."],
                }
            ).model_dump(mode="json")

    decision = await TurnOutcomeResolver(Router()).resolve(
        SimpleNamespace(),
        [ChatMessage(role="system", content="Архив.")],
        text,
        contract,
        known_cast={},
        required_absent=("Олест",),
    )
    assert [(a.action_index, a.resolution) for a in decision.action_outcomes] == [
        (0, "auto_success")
    ]
    assert not decision.npc_introductions


async def test_narration_quote_alone_cannot_create_a_current_fluent(file_db):
    """Even a unanimous model vote cannot substitute for an authoritative typed outcome.

    The existing writer fixture has a player looking at the keeper. Only the prose
    describes the keeper as wet. No step, fact claim or receipt establishes wetness.
    """
    import json
    from uuid import UUID

    from app.db.truth_engine_table import FluentAssertion
    from app.models.truth_engine_residual import (
        RawSemanticResidualEnvelope,
        ResidualDispositionEnvelope,
    )
    from app.services.truth_engine_residual import SemanticResidualExtractor
    from app.services.truth_engine_residual_gate import SemanticResidualDispositionGate
    from app.services.truth_engine_writer import SemanticResidualWriterService
    from tests.test_truth_engine_writer import (
        StubJointEntityResolver,
        StubSemanticResolver,
        _envelope,
        _turn_pair,
    )

    class Router:
        async def resolve(self, *args, **kwargs):
            return object()

        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            if response_model is RawSemanticResidualEnvelope:
                return _envelope().model_dump(mode="json")
            payload = json.loads(messages[-1].content)
            key = payload["atoms"][0]["atom_key"]
            if response_model is ResidualDispositionEnvelope:
                return {"decisions": [{"atom_key": key, "disposition": "objective"}]}
            return {
                "admissions": [
                    {
                        "atom_key": key,
                        "verdict": "admit",
                        "evidence_quote": "Хранитель явно промок под дождём.",
                        "receipt_effect_ids": [],
                    }
                ]
            }

    async with file_db() as session:
        campaign, keeper, _, assistant = await _turn_pair(session)
        router = Router()
        writer = SemanticResidualWriterService(
            session,
            extractor=SemanticResidualExtractor(session, model_router=router),
            classifier=SemanticResidualDispositionGate(session, model_router=router),
            entity_resolver=StubJointEntityResolver(UUID(keeper)),
            semantic_resolver=StubSemanticResolver(),
        )
        await writer.write(UUID(assistant))

    async with file_db() as reader:
        values = (
            await reader.scalars(
                select(FluentAssertion.value_json).where(
                    FluentAssertion.campaign_id == campaign,
                    FluentAssertion.subject_entity_id == keeper,
                    FluentAssertion.is_current.is_(True),
                )
            )
        ).all()
        assert values == [], "Narration without a typed outcome became canonical state"


async def test_local_recipient_and_lender_are_distinct_even_when_labels_change(db_session):
    from app.models.turn_authority import PlannedNpcIntroduction, NewcomerItemHandoff
    from app.services.turn_outcome_resolver import (
        _bound_relationship_changes,
        RelationshipChangeDraft,
    )

    cid, _, _, hero, _, letter, scene = await _world(db_session)
    item = await db_session.get(Item, str(letter))
    item.current_owner_id = str(hero)
    user = await TurnRepository(db_session).create(
        cid, TurnCreate(role="user", content="Зову гонца и хозяйку.", scene_id=scene)
    )
    seq = await ActionSequenceExecutor(db_session).execute(
        cid,
        scene,
        user.id,
        ActionSequencePlan(
            steps=[
                ActionStepPlan(
                    action_type="interaction",
                    intent=user.content,
                    resolution="auto_success",
                    observable_outcome="Оба подходят.",
                )
            ]
        ),
    )
    lender = RelationshipChangeDraft(
        op="new",
        subject=str(hero),
        object="npc:1",
        relation_type="долг",
        description="Долг хозяйке",
    )
    authority = TurnAuthority(
        campaign_id=cid,
        trigger_turn_id=user.id,
        player_input=user.content,
        target_scene_id=scene,
        action_sequence=seq.model_dump(mode="json"),
        allowed_new_npcs=[
            PlannedNpcIntroduction(
                canonical_name="Ира", local_ref="npc:1", sent_for=True, reason="Упомянута в письме."
            ),
            PlannedNpcIntroduction(
                canonical_name="Гонец", local_ref="npc:2", reason="Подошёл на зов."
            ),
            PlannedNpcIntroduction(
                canonical_name="Хозяйка", local_ref="npc:1", reason="Подошла на зов."
            ),
        ],
        newcomer_item_handoffs=[
            NewcomerItemHandoff(
                item_id=letter, newcomer_ref="npc:2", evidence="Гонец берёт письмо."
            )
        ],
        relationship_changes=_bound_relationship_changes(
            [lender], {}, {str(hero)}, {"npc:1", "npc:2"}
        ),
    )
    outcome = await TurnOutcomeMaterializer(db_session).materialize(
        authority, source_turn_id=user.id
    )
    _, courier, hostess = outcome.introduced_character_ids
    assert item.current_owner_id == str(courier)
    assert [change.object_id for change in authority.relationship_changes] == [hostess]
