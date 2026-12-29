"""QA-416. Exercise the actual Responses payload after schema compaction and strict conversion."""
import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.player_intent import RelationshipClaim
from app.models.turn import ChatMessage
from app.providers import llm_provider
from app.providers.llm_provider import LLMProvider
from app.services.turn_outcome_resolver import TurnOutcomeResolver, _outcome_wire_model
from tests.test_chatgpt_plan_provider import _chatgpt_config, _ResponsesClient
from tests.test_qa415_information import ANSWERS, TEXT, _intent


def _check_refs(node):
    if isinstance(node, dict):
        if isinstance(node.get("$ref"), str):
            assert set(node) == {"$ref"}, node
        for value in node.values():
            _check_refs(value)
    elif isinstance(node, list):
        for value in node:
            _check_refs(value)


class _Router:
    async def generate_json(self, provider, selection, messages, **opts):
        return await provider.generate_json(messages, selection, "test-token", **opts)


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [False, True])
async def test_strict_inquiry_wire_preserves_every_answer_and_its_source(monkeypatch, mixed):
    npc = uuid4()
    contract = _intent(npc)
    if not mixed:
        contract = contract.model_copy(update={"summary": "Осматриваю палубу.", "inquiries": contract.inquiries[2:],
            "addressed_character_name": None, "addressed_character_id": None, "addressed_response_requested": False})
    answers = ANSWERS if mixed else {"Q0": ANSWERS["Q2"]}
    draft = dict(answers=answers, observable_consequences=["Осмотр завершён."],
                 action_outcomes=[dict(action_index=0, resolution="auto_success", safe_mundane=True,
                                       observable_outcome="Засов осмотрен.")])
    class Client(_ResponsesClient):
        requests = []
        response_text = json.dumps(draft)

    monkeypatch.setattr(llm_provider.httpx, "AsyncClient", Client)
    ctx = ChatMessage(role="system", content=f"Physically present characters: Йонас [id={npc}]")
    decision = await TurnOutcomeResolver(_Router()).resolve(
        _chatgpt_config(), [ctx], TEXT if mixed else contract.summary, contract, known_cast={str(npc): "Йонас"})
    [request] = Client.requests
    fmt = request["json"]["text"]["format"]
    assert fmt["strict"] and fmt["type"] == "json_schema"
    schema = fmt["schema"]
    _check_refs(schema)
    assert schema["$defs"]["InquiryAnswers"]["required"] == list(answers)
    assert [(r.source, r.question, r.action_index, r.status, r.detail) for r in decision.information_results] == [
        (q.source, q.question, q.action_index, a["status"], a["detail"])
        for q, a in zip(contract.inquiries, answers.values(), strict=True)]


def test_strict_bond_and_inquiry_slots_stay_distinct_and_required():
    hero, npc = uuid4(), uuid4()
    model = _outcome_wire_model(1, inquiries=tuple(_intent(npc).inquiries),
        controlled_id=str(hero), known_cast={str(hero): "Рем", str(npc): "Йонас"},
        relationship_claims=(RelationshipClaim(kind="recognize", counterparty_id=npc, evidence="Я должен."),))
    schema = LLMProvider._strict_schema(LLMProvider._compact_schema(model.model_json_schema()))
    _check_refs(schema)
    assert "B0" in schema["$defs"]["BondDecisions"]["required"]
    data = dict(answers=ANSWERS, relationship_changes={"B0": None, "other": []},
                action_outcomes=[dict(action_index=0, resolution="auto_success", observable_outcome="Осмотрено.")])
    assert model.model_validate(data).relationship_changes.B0 is None
    with pytest.raises(ValidationError):
        model.model_validate({**data, "answers": {"Q0": ANSWERS["Q0"]}})
