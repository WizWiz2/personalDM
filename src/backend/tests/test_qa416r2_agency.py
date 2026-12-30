from uuid import uuid4

import pytest

from app.services.player_intent_interpreter import (
    PlayerIntentContractDraft, PlayerIntentInterpreter, normalize_intent_draft, _IntentWire,
)
from tests.test_qa415_geography import _step

pytestmark = pytest.mark.product_contract


@pytest.mark.parametrize("quoted", [True, False])
def test_first_person_promises_do_not_execute_but_real_acts_survive(quoted):
    hero = str(uuid4())
    text = 'Говорю: «Осмотрю мост и вернусь». Осматриваю окно.' if quoted else 'Обещаю вернуться. Осматриваю окно.'
    look = dict(_step("observation", spatial_effect="local", expected_effect="ordinary"),
                actor_id=hero, evidence_quote="Осматриваю окно", intent="Осмотреть окно.")
    promise = (dict(look, evidence_quote="Осмотрю мост", intent="Осмотреть мост.") if quoted else
               dict(actor_id=hero, intent="Вернуться позже.", contribution_kind="future_commitment", expected_effect="ordinary",
                    evidence_quote="Обещаю вернуться"))
    wire = _IntentWire.model_validate(dict(summary=text, actions=[promise,look]))
    draft = PlayerIntentContractDraft.model_validate(wire.model_dump())
    PlayerIntentInterpreter(None)._apply_ownership(draft,text,hero)
    contract = normalize_intent_draft(draft,text)
    assert [a.intent for a in contract.actions] == ["Осмотреть окно."]
    assert promise["evidence_quote"] in contract.spoken_contributions
    assert contract.inquiries[0].action_index == 0


def test_strict_wire_has_one_owner_for_spoken_words_but_keeps_the_legacy_audit_readable():
    from app.providers.llm_provider import LLMProvider

    schema = LLMProvider._strict_schema(LLMProvider._compact_schema(_IntentWire.model_json_schema()))
    assert "spoken_contributions" not in schema["required"] and "spoken_contributions" not in schema["properties"]
    hero = str(uuid4())
    stated, invented = "Останусь на пристани", "Сожгу мост"
    value = dict(summary=stated, actions=[dict(contribution_kind="future_commitment", actor_id=hero,
                 intent=stated, evidence_quote=stated, expected_effect="ordinary")])
    for legacy in ({}, {"spoken_contributions": [invented]}):
        wire = _IntentWire.model_validate({**value, **legacy})
        draft = PlayerIntentContractDraft.model_validate(wire.model_dump())
        PlayerIntentInterpreter(None)._apply_ownership(draft, stated, hero)
        contract = normalize_intent_draft(draft, stated)
        assert contract.spoken_contributions == [stated] and contract.actions == []
