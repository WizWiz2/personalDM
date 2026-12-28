"""D40 — publish findings separately from the narrator's rendering and TE2 facts."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.truth_engine_table import FluentAssertion
from app.models.turn import ChatMessage, TurnCreate
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.player_intent_interpreter import (
    PlayerIntentContractDraft, PlayerIntentInterpreter, normalize_intent_draft,
)
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from app.services.turn_planner import TurnPlanningError
from app.services.outcome_fact_ledger import OutcomeFactLedger
from tests.test_qa415_meetings import Router
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced

TEXT = "Йонас, кто пришёл и во сколько? Смотрю на засов."
ANSWERS = {
    "Q0": {"status": "answered", "detail": "Пришла хозяйка."},
    "Q1": {"status": "unavailable", "detail": "Часов при себе не было."},
    "Q2": {"status": "answered", "detail": "Засов погнут."},
}


def _intent(npc):
    draft = PlayerIntentContractDraft(
        summary=TEXT, addressed_response_requested=True, addressed_character_name="Йонас",
        actions=[
            dict(contribution_kind="speech", intent="Спросить свидетеля."),
            dict(contribution_kind="world_action", action_type="observation", intent="Смотрю на засов."),
        ],
        inquiries=[
            dict(source="witness", question="Кто пришёл?"),
            dict(source="witness", question="Когда?"),
            dict(source="inspection", question="Состояние засова", action_index=1),
        ],
    )
    syntax = SimpleNamespace(action_roles=[], uniform_action_role=None, information_request_only=False)
    PlayerIntentInterpreter(None, SimpleNamespace(analyze=lambda *args: syntax))._apply_ownership(draft, TEXT, None)
    contract = normalize_intent_draft(draft, TEXT)
    contract.addressed_character_id = npc
    return contract


async def _resolve(contract, answers, hall=None):
    router = Router(answers=answers, observable_consequences=["Йонас ответил."], action_outcomes=[{
        "action_index": 0, "resolution": "auto_success", "safe_mundane": True,
        "observable_outcome": "Засов осмотрен.",
    }])
    msg = ChatMessage(role="system", content=f"Physically present characters: Йонас [id={contract.addressed_character_id}]")
    if hall:
        router.draft["established_facts"] = [
            dict(subject=str(contract.addressed_character_id), slot="new", value=ANSWERS["Q0"]["detail"],
                 new_slot=dict(label="Визит", description="Визит хозяйки дома.")),
            dict(subject=str(hall), slot="new", value=ANSWERS["Q2"]["detail"], requires=[0],
                 new_slot=dict(label="Засов", description="Состояние засова на двери.")),
        ]
    return await TurnOutcomeResolver(router).resolve(SimpleNamespace(), [msg], TEXT, contract,
        known_cast={str(contract.addressed_character_id): "Йонас"},
        known_places={str(hall): "Зал"} if hall else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{}, {"Q0": ANSWERS["Q0"]}, {**ANSWERS, "Q1": {"status": "answered", "detail": " "}}])
async def test_missing_or_blank_answer_cannot_be_replaced_by_generic_success(bad):
    with pytest.raises(TurnPlanningError):
        await _resolve(_intent(uuid4()), bad)


@pytest.mark.asyncio
async def test_mixed_findings_survive_history_but_only_direct_observation_becomes_a_fact(file_db):
    async with file_db() as session:
        cid, scene, npc, hall, _ = await _world(session)
        await SceneRepository(session).add_participant(scene, npc)
        contract = _intent(npc)
        decision = await _resolve(contract, ANSWERS, hall)
        assert [r.action_index for r in decision.information_results] == [None, None, 0]
        plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
        turns = TurnRepository(session)
        user = await turns.create(cid, TurnCreate(role="user", content=TEXT, scene_id=scene))
        executor = ActionSequenceExecutor(session)
        report = await executor.execute(cid, scene, user.id, plan.action_sequence)
        await executor.mark_applied(report.sequence_id)
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        auth = await TurnAuthorityService(session).build(
            campaign_id=cid, trigger_turn_id=user.id, player_input=TEXT, source_scene_id=scene,
            target_scene_id=scene, plan=plan, acting_character_id=None)
        await TurnOutcomeMaterializer(session).materialize(auth, source_turn_id=user.id)
        first, second, look = auth.information_results
        assert first.speaker_id == second.speaker_id == npc
        assert second.status == "unavailable"
        assert look.speaker_id is None and look.detail == ANSWERS["Q2"]["detail"]
        assert [f.subject_entity_id for f in auth.established_facts] == [hall]
        assert auth.narrator_payload()["information_results"] == auth.repair_payload()["information_results"]
        lines = auth.information_lines()
        assert len(lines) == 3 and all(line in auth.outcome_preview() for line in lines)
        assert all(value["detail"] in line for line, value in zip(lines, ANSWERS.values()))
        assistant = await turns.create(cid, TurnCreate(
            role="assistant", content="Йонас ответил.", scene_id=scene, parent_turn_id=user.id,
            context_snapshot={"turn_authority": auth.model_dump(mode="json")}))
        assert await OutcomeFactLedger(session).record(auth, assistant.id) == 1
        await session.commit()

    async with file_db() as check:
        latest = (await TurnRepository(check).get_history(cid))[-1].model_dump(mode="json")
        assert latest["information"] == lines and "context_snapshot" not in latest
        [fact] = (await check.scalars(select(FluentAssertion).where(
            FluentAssertion.campaign_id == str(cid), FluentAssertion.is_current.is_(True)))).all()
        assert (fact.subject_entity_id, json.loads(fact.value_json)) == (str(hall), ANSWERS["Q2"]["detail"])


def test_required_response_keys_survive_schema_export():
    from app.services.player_intent_interpreter import _intent_wire_model
    from app.services.turn_outcome_resolver import _outcome_wire_model
    contract = _intent(uuid4())
    assert "inquiries" in _intent_wire_model([]).model_json_schema()["required"]
    schema = _outcome_wire_model(1, inquiries=tuple(contract.inquiries)).model_json_schema()
    from app.providers.llm_provider import LLMProvider
    strict = LLMProvider._strict_schema(LLMProvider._compact_schema(schema))
    assert "answers" in strict["required"] and "answers" in schema["required"]
    assert set(schema["$defs"]["InquiryAnswers"]["required"]) == set(ANSWERS)
    assert "answers" not in _outcome_wire_model(1).model_json_schema()["properties"]


@pytest.mark.asyncio
async def test_unverified_testimony_cannot_open_a_world_fact_slot():
    from app.models.player_intent import PlayerIntentContract

    npc = uuid4()
    contract = PlayerIntentContract(summary="Кто пришёл?", addressed_response_requested=True,
        addressed_character_id=npc, addressed_character_name="Йонас",
        inquiries=[dict(question="Кто пришёл?", source="witness")])
    router = Router(answers={"Q0": ANSWERS["Q0"]}, established_facts=[{
        "subject": str(npc), "slot": "new", "value": "Пришла хозяйка.",
        "new_slot": {"label": "Визит", "description": "Недавний визит хозяйки дома."},
    }])
    decision = await TurnOutcomeResolver(router).resolve(SimpleNamespace(),
        [ChatMessage(role="system", content=f"Physically present characters: Йонас [id={npc}]")],
        contract.summary, contract, known_cast={str(npc): "Йонас"})
    assert not decision.established_facts
    assert decision.information_results[0].speaker_id == npc


@pytest.mark.parametrize("failure", ["blocked", "skipped", "absent", "different", "late"])
def test_missing_source_never_releases_contents_or_substitutes_bystander(failure):
    from app.models.turn_authority import TurnAuthority
    original, other = uuid4(), uuid4()
    steps = [{"status": "completed", "action_type": "observation", "source_action_index": 0}]
    if failure in ("blocked", "skipped"):
        steps[0]["status"] = failure
    if failure == "late":
        steps.append({"status": "blocked", "action_type": "inventory", "source_action_index": 0})
    speaker = other if failure == "different" else original
    auth = TurnAuthority(campaign_id=uuid4(), trigger_turn_id=uuid4(), player_input=TEXT,
        action_sequence={"steps": steps}, beat_owner_id=speaker,
        addressed_response=None if failure == "absent" else dict(speaker_id=speaker, speaker_name="Йонас"),
        information_results=[
            dict(source="witness", speaker_id=original, question="Кто пришёл?", **ANSWERS["Q0"]),
            dict(source="inspection", action_index=0, question="Засов?", **ANSWERS["Q2"]),
        ])
    auth.bind_information()
    answer, inspection = auth.information_results
    no_speaker = failure in ("different", "absent")
    assert (answer.status == "unavailable") == no_speaker
    assert (inspection.status == "answered") == no_speaker
    hidden = ANSWERS["Q0" if no_speaker else "Q2"]["detail"]
    assert all(hidden not in line for line in auth.outcome_preview())


@pytest.mark.asyncio
async def test_registered_read_uses_first_disclosure_not_a_second_model_answer(file_db):
    from app.db.tables import ItemContentDisclosure
    from app.models.player_intent import PlayerIntentContract
    from tests.test_qa219_regressions import _world as with_letter

    original = "Адресат: Лина."
    async with file_db() as session:
        cid, _, _, _, _, letter, scene = await with_letter(session)
        contract = PlayerIntentContract(summary="Читаю адресата письма.",
            actions=[dict(action_type="observation", intent="Читаю адресата.", expected_effect="item_read",
                          subject_item_id=letter)],
            inquiries=[dict(source="document", question="Кому?", action_index=0)])
        for text in (original, "Адресат: Мика."):
            router = Router(answers={"Q0": {"status": "answered", "detail": "Другая фамилия."}},
                action_outcomes=[dict(action_index=0, resolution="auto_success", safe_mundane=True,
                                      observable_outcome="Письмо прочитано.")],
                item_revelations=[dict(action_index=0, item_id=str(letter), content=text)])
            decision = await TurnOutcomeResolver(router).resolve(
                SimpleNamespace(), [], contract.summary, contract)
            plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
            user = await TurnRepository(session).create(cid, TurnCreate(
                role="user", content=contract.summary, scene_id=scene))
            executor = ActionSequenceExecutor(session)
            report = await executor.execute(cid, scene, user.id, plan.action_sequence)
            await executor.mark_applied(report.sequence_id)
            plan.scene_transition.execution_report = report.model_dump(mode="json")
            auth = await TurnAuthorityService(session).build(
                campaign_id=cid, trigger_turn_id=user.id, player_input=contract.summary, source_scene_id=scene,
                target_scene_id=scene, plan=plan, acting_character_id=None)
            await TurnOutcomeMaterializer(session).materialize(auth, source_turn_id=user.id)
            [answer] = auth.information_results
            assert (answer.item_id, answer.detail) == (letter, original)
            await session.commit()
    async with file_db() as check:
        disclosures = await check.scalars(select(ItemContentDisclosure.content).where(
            ItemContentDisclosure.item_id == str(letter)))
        assert disclosures.all() == [original]


@pytest.mark.asyncio
async def test_new_witness_gets_materialized_id_before_player_sees_answer(file_db):
    from app.db.tables import Character
    from app.models.turn_authority import TurnAuthority

    async with file_db() as session:
        cid, scene, _, hall, _ = await _world(session)
        user = await TurnRepository(session).create(cid, TurnCreate(role="user", content=TEXT, scene_id=scene))
        auth = TurnAuthority(campaign_id=cid, trigger_turn_id=user.id, target_scene_id=scene,
            player_input=TEXT, beat_owner_name="Капитан", addressed_response=dict(speaker_name="Капитан"),
            allowed_new_npcs=[dict(canonical_name="Капитан", local_ref="newcomer", role="Капитан",
                                   reason="Встреча на вахте.", temporary_name=True)],
            information_results=[dict(source="witness", question="Кто пришёл?", **ANSWERS["Q0"])])
        change = await TurnOutcomeMaterializer(session).materialize(auth, source_turn_id=user.id)
        [witness] = change.introduced_character_ids
        [result] = auth.information_results
        assert result.speaker_id == auth.beat_owner_id == witness and result.status == "answered"
        await session.commit()
    async with file_db() as check:
        assert (await check.get(Character, str(witness))).current_location_id == str(hall)


def test_typed_inspection_and_read_keep_their_own_sources_even_if_summary_omits_them():
    letter = uuid4()
    draft = PlayerIntentContractDraft(summary="Проверяю печать и читаю адрес.",
        actions=[dict(action_type="observation", intent="Проверяю печать."),
                 dict(action_type="interaction", expected_effect="item_read", subject_item_id=str(letter),
                      intent="Читаю адрес.")],
        inquiries=[dict(source="inspection", question="Адрес?", action_index=1)])
    contract = normalize_intent_draft(draft, draft.summary)
    assert {(q.action_index, q.source) for q in contract.inquiries} == {(0, "inspection"), (1, "document")}


def test_document_cannot_trump_unavailability_or_expand_a_verbatim_extract():
    from app.models.turn_authority import TurnAuthority
    item = uuid4()
    auth = TurnAuthority(campaign_id=uuid4(), trigger_turn_id=uuid4(), player_input="Адрес и время?",
        action_sequence={"steps": [{"status": "completed", "source_action_index": 0,
                                    "action_type": "observation", "observable_outcome": "Прочитано."}]},
        item_states=[dict(item_id=item, name="Письмо", revealed_content="Получатель Лина. Портовый ряд.")],
        information_results=[
            dict(source="document", item_id=item, action_index=0, question="Адрес?",
                 status="answered", detail="Портовый ряд."),
            dict(source="document", item_id=item, action_index=0, question="Время?",
                 status="unavailable", detail="Чернила размыты."),
        ])
    auth.bind_information()
    address, time = auth.information_results
    assert address.detail == "Портовый ряд."
    assert time.status == "unavailable" and time.detail == "Чернила размыты."
