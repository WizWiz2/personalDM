"""D41: preserve evidence boundaries between executed actions, positions and identities."""
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Character
from app.models.player_intent import ActionOutcomeDecision, PlayerActionIntent, PlayerIntentContract, TurnOutcomeDecision
from app.models.turn import TurnCreate
from app.models.turn_authority import TurnAuthority
from app.providers.llm_provider import LLMProvider
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_authority_validator import TurnAuthorityValidator, findings_model
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced


def _judge(auth, candidate, **claims):
    wire = findings_model(auth, candidate)
    LLMProvider._strict_schema(LLMProvider._compact_schema(wire.model_json_schema()))
    if auth.physical_cast is not None:
        hero_ref = next(ref for ref, person in auth.cast_catalog().items() if person["id"] == str(auth.player_character_id))
        claims["physical_people"] = [{"sentence": "S0", "cast_ref": hero_ref}]
    data = wire.model_validate(claims).model_dump()
    return TurnAuthorityValidator._interpret(auth, candidate, data)


@pytest.mark.asyncio
async def test_local_motion_keeps_its_receipt_but_cannot_authorize_a_journey(file_db):
    async with file_db() as session:
        cid, scene, npc, hall, pier = await _world(session)
        text = "Перехожу от окна к стойке и смотрю на часы."
        contract = PlayerIntentContract(summary=text, actions=[
            PlayerActionIntent(action_type="movement", intent="Подойти к стойке.",
                               destination_location_id=hall, destination_location="Зал"),
            PlayerActionIntent(action_type="observation", intent="Посмотреть на часы."),
        ])
        decision = TurnOutcomeDecision(resolution="sequence", action_outcomes=[
            ActionOutcomeDecision(action_index=i, resolution="auto_success", safe_mundane=True,
                                  observable_outcome=outcome)
            for i, outcome in enumerate(("Ирма отошла от окна к стойке.", "Часы показывают полдень."))
        ])
        plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
        user = await TurnRepository(session).create(cid, TurnCreate(role="user", content=text, scene_id=scene))
        executor = ActionSequenceExecutor(session)
        report = await executor.execute(cid, scene, user.id, plan.action_sequence)
        await executor.mark_applied(report.sequence_id)
        await session.commit()

    async with file_db() as check:
        report = await ActionSequenceExecutor(check).get(report.sequence_id)
        move, look = report.steps
        assert move.action_type == "local_movement" and move.transition_id is None
        assert move.source_location_id == move.target_location_id == look.source_location_id == hall
        assert look.status == "completed" and report.final_scene_id == scene
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        auth = await TurnAuthorityService(check).build(
            campaign_id=cid, trigger_turn_id=user.id, player_input=text, source_scene_id=scene,
            target_scene_id=scene, plan=plan, acting_character_id=None)
        hero = auth.player_character_id
        for who in (hero, npc):
            assert (await check.get(Character, str(who))).current_location_id == str(hall)
        assert not auth.has_location_change_authority()
        step = auth.validator_payload()["executed_steps"][0]
        assert step["within_location_id"] == str(hall)
        assert auth.repair_payload()["executed_steps"][0] == step
        claim = {"sentence": "S0", "within_step": "A0", "actor_id": str(hero)}
        assert _judge(auth, move.observable_outcome, location_change_claims=[claim]).verdict == "pass"
        for bad in (dict(claim, within_step="A1"), dict(claim, actor_id=str(npc))):
            with pytest.raises(ValidationError):
                _judge(auth, move.observable_outcome, location_change_claims=[bad])
        trip = "Из зала Ирма направилась на пристань."
        rejection = _judge(auth, trip, location_change_claims=["S0"])
        assert [v.violation_type for v in rejection.violations] == ["invalid_movement"]
        from app.services.narration_publication_guard import NarrationPublicationGuard
        frame = NarrationPublicationGuard.stationary_retry(auth, rejection)
        assert frame["executed_steps"][0] == step
        assert _judge(auth, trip, location_change_claims=[claim], violations=[
            {"violation_type": "invalid_movement", "sentence": "S0"}]).verdict == "repair_required"


@pytest.mark.parametrize("status,origin", [("blocked", True), ("completed", False)])
def test_a_failed_or_unlocated_step_is_no_local_movement_authority(status, origin):
    place, hero = str(uuid4()), uuid4()
    auth = TurnAuthority(campaign_id=uuid4(), trigger_turn_id=uuid4(), player_character_id=hero,
        player_input="Подхожу к стойке.", action_sequence={"steps": [{
            "status": status, "action_type": "local_movement", "source_location_id": place if origin else None,
            "target_location_id": place if origin else None,
        }]})
    assert "within_location_id" not in auth.executed_steps()[0]
    with pytest.raises(ValidationError):
        _judge(auth, "Ирма вышла.", location_change_claims=[
            {"sentence": "S0", "within_step": "A0", "actor_id": str(hero)}])


RECORD = "22:00. Старший смены Лин Орда, восточный пост"
CITATION = f"На листе указано: «{RECORD}»."


def _reading(cid=None, turn=None, *, documented=False):
    from app.models.item_state import ItemStateSnapshot

    return TurnAuthority(
        campaign_id=cid or uuid4(), trigger_turn_id=turn or uuid4(), player_input="Читаю запись.",
        present_character_names=["Старший смены"], player_character_name="Рем",
        scene_disposition="sequence", target_location_path=["Рубка"],
        item_states=[ItemStateSnapshot(item_id=uuid4(), name="Ведомость", location_name="Рубка",
                    revealed_content=RECORD if documented else None,
                    content_source_step_id=uuid4() if documented else None)],
        action_sequence={"steps": [
            {"action_type": "interaction", "status": "completed", "observable_outcome": "Лист развёрнут."},
            {"action_type": "observation", "status": "completed", "observable_outcome": CITATION},
            {"action_type": "observation", "status": "blocked", "public_blocking_reason": "Печать стёрлась."},
        ]},
    )


@pytest.mark.parametrize("ref", ["A1", "I0"])
def test_attributed_record_is_not_a_cast_rename_and_needs_verbatim_evidence(ref):
    auth = _reading(documented=ref == "I0")
    before = auth.model_dump()
    mention = {"sentence": "S1", "quoted_from": ref, "name": "Лин Орда"}
    assert _judge(auth, CITATION, names_given=[mention]).verdict == "pass"
    assert auth.model_dump() == before
    for forged in [CITATION.replace("восточный", "западный"), CITATION.replace("«", "").replace("»", "")]:
        assert _judge(auth, forged, names_given=[mention]).verdict == "repair_required"
    rename = {"sentence": "S1", "who": "Старший смены", "name": "Лин Орда"}
    assert _judge(auth, CITATION, names_given=[rename]).verdict == "repair_required"
    with pytest.raises(ValidationError):
        _judge(auth, CITATION, names_given=[dict(mention, who="Старший смены")])
    for bad in ("A0", "A2", "I5", "F1"):
        with pytest.raises(ValidationError):
            _judge(auth, CITATION, names_given=[dict(mention, quoted_from=bad)])
    assert _judge(auth, CITATION, names_given=[mention], canon_conflicts=[
        {"sentence": "S1", "contradicts": "I0"}]).verdict == "repair_required"


def test_an_unrevealed_document_cannot_source_a_name_or_borrow_the_verified_prefix():
    auth = _reading()
    mention = {"sentence": "S1", "quoted_from": "I0", "name": "Лин Орда"}
    with pytest.raises(ValidationError):
        _judge(auth, CITATION, names_given=[mention])
    continuation = "Лин Орда поднимает глаза."
    forged = {"sentence": "S0", "quoted_from": "A1", "name": "Лин Орда"}
    result = TurnAuthorityValidator._interpret(auth, continuation, {"names_given": [forged]}, CITATION)
    assert result.verdict == "repair_required"
    prefix, suffix = CITATION.split(". ", 1)
    result = TurnAuthorityValidator._interpret(auth, suffix, {"names_given": [forged]}, prefix + ".")
    assert result.verdict == "pass"


@pytest.mark.asyncio
async def test_document_repair_keeps_shown_prefix_and_persists_only_validated_text(file_db, monkeypatch):
    import json

    from app.db.narration_validation_table import NarrationValidationRun
    from app.db.tables import Entity
    from app.models.turn import ChatMessage
    from app.services import provisional_narration
    from app.services.authority_narration_pipeline import AuthorityNarrationPipeline
    from tests.test_qa413_shown_prefix import _Narrator
    from tests.test_round3_playability_recovery import _selection

    opening = "Лист развёрнут под лампой."
    rejected = "«Я Лин Орда», — представился старший смены."
    shown = []
    publish = provisional_narration.publish

    def observe(turn_id, text):
        publish(turn_id, text)
        shown.append(provisional_narration.read(turn_id))

    monkeypatch.setattr(provisional_narration, "publish", observe)

    class Router:
        async def resolve(self, cid, *args, **kwargs):
            return _selection(cid)

        async def generate_json(self, provider, selection, messages, **kwargs):
            anchors = json.loads(messages[-1].content.rsplit("[SENTENCE ANCHORS]\n", 1)[1])
            findings = []
            for ref, sentence in anchors.items():
                if sentence == rejected:
                    findings.append({"sentence": ref, "who": "Старший смены", "name": "Лин Орда"})
                elif "Лин Орда" in sentence:
                    findings.append({"sentence": ref, "quoted_from": "A1", "name": "Лин Орда"})
            return {"names_given": findings}

    async with file_db() as session:
        cid, scene, npc, *_ = await _world(session)
        actor = await session.get(Entity, str(npc))
        actor.canonical_name = "Старший смены"
        user = await TurnRepository(session).create(cid, TurnCreate(role="user", content="Читаю запись.", scene_id=scene))
        await session.commit()
        try:
            result = await AuthorityNarrationPipeline(
                session, Router(), _Narrator([opening + " " + rejected, CITATION])
            ).generate(campaign_id=cid, trigger_turn_id=user.id, scene_id=scene,
                       narrator_selection=_selection(cid), narrator_messages=[ChatMessage(role="system", content="Рассказ")],
                       authority=_reading(cid, user.id))
            await session.commit()
        finally:
            provisional_narration.clear(user.id)
    async with file_db() as check:
        audit = await check.get(NarrationValidationRun, str(result.validation_run_id))
        assert audit.status == "repaired" and audit.repair_attempts == 1
        assert audit.final_text == result.text == opening + " " + CITATION
        assert shown[0] == opening and all(result.text.startswith(part) for part in shown)
        assert (await check.get(Entity, str(npc))).canonical_name == "Старший смены"
