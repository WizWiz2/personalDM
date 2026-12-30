"""R5: unavailable information must not turn back into testimony in the published prose."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.turn import ChatMessage, TurnCreate
from app.models.turn_authority import TurnAuthority, CastPerson
from app.models.turn_information import InformationResult
from app.services.turn_authority_validator import TurnAuthorityValidator, findings_model
from app.db.repositories.turn_repo import TurnRepository
from app.services import provisional_narration
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline, NarrationSentenceRepair
from tests.test_streaming_validation import _Provider
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced


def authority(**kw):
    mech, sailor = uuid4(), uuid4()
    results = [
        InformationResult(source="witness", question=q, status="unavailable", detail="Ответ не получен.")
        for q in ("Кто проверял контейнер?", "У кого ключ?", "Как матрос помогает?", "Что он заметил вчера?")
    ]
    return TurnAuthority(campaign_id=kw.pop("campaign_id", uuid4()), trigger_turn_id=kw.pop("trigger_turn_id", uuid4()),
        player_input="Механик, кто проверял контейнер, у кого ключ? Матрос, как помогаешь, что заметил вчера?",
        physical_cast=[CastPerson(id=mech, name="Джордж", role="механик"),
                       CastPerson(id=sailor, name="Джордж", role="матрос")],
        present_character_names=["Джордж", "Джордж"], information_results=results, **kw)


def checked(auth, prose, claims, people=None, prefix=""):
    wire = findings_model(auth, prose, has_prefix=bool(prefix))
    data = wire.model_validate({"physical_people": people or [], "inquiry_rendering": claims}).model_dump()
    return TurnAuthorityValidator._interpret(auth, prose, data, prefix)


def test_unavailable_results_reject_each_specific_fact_despite_shared_name_and_empty_generic_conflicts():
    auth = authority()
    text = ("Механик проверял ящик вечером. Ключ у него на связке. "
            "Матрос пересчитывает груз и крепления. Вчера он видел жирную полосу у люка.")
    # R5 live authority also carried these rejected proposed findings as raw consequences.
    auth.observable_consequences = text.split(". ")
    claims = {f"Q{i}": [{"sentence":f"S{i}", "kind":"answer", "faithful":False,
                        "source":"witness", "speaker_ref":"C0" if i < 2 else "C1"}] for i in range(4)}
    result = checked(auth, text, claims)
    assert result.verdict == "repair_required"
    assert len(result.violations) == 4
    assert {v.violation_type for v in result.violations} == {"canon_conflict"}
    assert "Q3" in result.violations[-1].correction


def test_missing_inquiry_coverage_and_invalid_identity_fail_schema():
    auth = authority()
    wire = findings_model(auth, "Тихо.")
    from app.providers.llm_provider import LLMProvider
    strict = LLMProvider._strict_schema(LLMProvider._compact_schema(wire.model_json_schema()))
    assert "inquiry_rendering" in strict["required"]
    assert set(strict["$defs"]["InquiryCoverage"]["required"]) == {"Q0","Q1","Q2","Q3"}
    for data in ({"physical_people":[]}, {"physical_people":[], "inquiry_rendering":{"Q0":[]}},
                 {"physical_people":[], "inquiry_rendering":{"Q0": [{"sentence":"S0", "kind":"answer",
                     "faithful":True, "source":"witness", "speaker_ref":"C99"}],
                     "Q1":[], "Q2":[], "Q3":[]}}):
        with pytest.raises(ValidationError):
            wire.model_validate(data)


def test_role_correct_attribution_and_semantic_fidelity():
    auth = authority()
    auth.information_results[0] = auth.information_results[0].model_copy(update={
        "status":"answered", "detail":"Механик проверял ящик вечером.",
        "speaker_id":auth.physical_cast[0].id, "speaker_name":"Джордж"})
    text = "Джордж говорит, что лично осматривал ящик под вечер."
    for speaker, faithful, source, verdict in [
        ("C0", True, "witness", "pass"), ("C1", True, "witness", "repair_required"),
        (None, True, "witness", "repair_required"), ("C0", False, "witness", "repair_required"),
        ("C0", True, "inspection", "repair_required")]:
        assert checked(auth, text, {"Q0":[{"sentence":"S0", "kind":"answer", "faithful":faithful,
            "source":source, "speaker_ref":speaker}], "Q1":[], "Q2":[], "Q3":[]}).verdict == verdict


def test_unrelated_dialogue_and_unavailable_response_are_allowed():
    auth = authority()
    text = "Матрос пожимает плечами: «Не помню». В каюте прохладно. «Море нынче спокойно»."
    claims = {"Q0":[], "Q1":[], "Q2":[], "Q3":[{"sentence":"S0","kind":"unavailable",
              "faithful":True,"source":"witness","speaker_ref":"C1"}]}
    assert checked(auth, text, claims).verdict == "pass"


@pytest.mark.asyncio
async def test_pipeline_keeps_first_checked_prose_and_repairs_unsupported_claim(file_db, monkeypatch):
    first = "Механик медленно поправляет оправу очков, а матрос барабанит пальцами по столу."
    bad = "Он проверял контейнер вечером."
    clean = "На вопрос о проверке ответа пока нет."
    seen = []
    monkeypatch.setattr(provisional_narration, "publish", lambda _, text: seen.append(text))
    async with file_db() as session:
        cid, scene, _, _, _ = await _world(session)
        request = await TurnRepository(session).create(cid, TurnCreate(role="user", content="Кто проверял контейнер?", scene_id=scene))
        auth = authority(campaign_id=cid, trigger_turn_id=request.id)
        selection = SimpleNamespace(config=SimpleNamespace(model_name="test"),api_key=None,source="test")
        async def generate(provider, selected, messages, *, response_model, **kw):
            if response_model is NarrationSentenceRepair:
                return {"replacement":clean}
            candidate = messages[1].content.split("[CANDIDATE NARRATION]\n",1)[1].split("\n\n",1)[0]
            claims = {f"Q{i}":[] for i in range(4)}
            if bad in candidate:
                claims["Q0"] = [{"sentence":"S1" if first in candidate else "S0", "kind":"answer",
                                 "faithful":False, "source":"witness","speaker_ref":"C0"}]
            elif clean in candidate:
                claims["Q0"] = [{"sentence":"S1" if first in candidate else "S0", "kind":"unavailable",
                                 "faithful":True, "source":"witness","speaker_ref":None}]
            people = [{"sentence":"S0" if first in candidate else "prefix","cast_ref":k} for k in ("C0","C1")]
            return {"physical_people":people, "inquiry_rendering":claims}
        router = SimpleNamespace(resolve=AsyncMock(return_value=selection), generate_json=generate)
        result = await AuthorityNarrationPipeline(session,router,_Provider([first+" ",bad],[])).generate(
            campaign_id=cid, trigger_turn_id=request.id,scene_id=scene,authority=auth,
            narrator_messages=[ChatMessage(role="system",content="Пиши.")],narrator_selection=selection)
        assert seen and seen[0] == first
        assert all(first in update and bad not in update for update in seen)
        assert result.text == first + " " + clean
        assert result.validation_status == "repaired"

@pytest.mark.asyncio
async def test_pipeline_missing_q_coverage_never_publishes_unchecked_text(file_db, monkeypatch):
    first = "В каюте тускло горит лампа, тихо гудят механизмы за переборкой."
    bad = "Матрос видел груз вчера у люка."
    seen = []
    monkeypatch.setattr(provisional_narration, "publish", lambda _, text: seen.append(text))
    async with file_db() as session:
        cid, scene, _, _, _ = await _world(session)
        request = await TurnRepository(session).create(cid, TurnCreate(role="user", content="Что видели?", scene_id=scene))
        auth = authority(campaign_id=cid, trigger_turn_id=request.id, observable_consequences=[bad])
        selection = SimpleNamespace(config=SimpleNamespace(model_name="test"),api_key=None,source="test")
        async def generate(provider, selected, messages, *, response_model, **kw):
            candidate = messages[1].content.split("[CANDIDATE NARRATION]\n",1)[1].split("\n\n",1)[0]
            if bad in candidate:
                return {"physical_people": []}  # schema violation: cannot become a pass
            return {"physical_people": [], "inquiry_rendering": {f"Q{i}":[] for i in range(4)}}
        router = SimpleNamespace(resolve=AsyncMock(return_value=selection), generate_json=generate)
        result = await AuthorityNarrationPipeline(session,router,_Provider([first+" ",bad],[])).generate(
            campaign_id=cid, trigger_turn_id=request.id,scene_id=scene,authority=auth,
            narrator_messages=[ChatMessage(role="system",content="Пиши.")],narrator_selection=selection)
        assert seen and seen[0] == first
        assert all(first in update and bad not in update for update in seen)
        assert result.text.startswith(first) and bad not in result.text
        assert result.validation_status == "safe_fallback"
        assert all(q.question in result.text for q in auth.information_results)


def test_long_disclosed_document_correction_is_bounded():
    auth = authority()
    auth.information_results[0] = InformationResult(
        source="document", question="Что написано в корабельном журнале?",
        status="answered", detail="Длинная запись в журнале. " * 80,
    )
    claims = {"Q0": [{"sentence":"S0","kind":"answer","faithful":False,
                      "source":"document","speaker_ref":None}],
              "Q1":[], "Q2":[], "Q3":[]}
    result = checked(auth, "В журнале пусто.", claims)
    assert result.verdict == "repair_required"
    [violation] = result.violations
    assert violation.evidence == "В журнале пусто."
    assert len(violation.correction) <= 1000
