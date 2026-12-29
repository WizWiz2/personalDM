"""Intent actor choices stay closed and local to one request, shared across action variants."""
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.turn import ChatMessage
from app.providers.llm_provider import LLMProvider
from app.services.player_intent_interpreter import _intent_wire_model
from tests.test_qa415_geography import _step
from tests.test_qa416_strict_outcome import _check_refs


def _schema(people):
    names = ", ".join(f"Гость [id={person}]" for person in people)
    context = ChatMessage(role="system", content=(
        f"Controlled character: {people[0]}\nPhysically present characters: {names}"))
    model = _intent_wire_model([context], {str(uuid4()): "Зал"})
    schema = LLMProvider._strict_schema(LLMProvider._compact_schema(model.model_json_schema()))
    _check_refs(schema)
    return model, schema


@pytest.mark.product_contract
def test_strict_intent_uses_one_actor_catalog_per_request():
    hero, first, second = (str(uuid4()) for _ in range(3))
    requests = [_schema([hero, guest]) for guest in (first, second)]
    for (model, schema), guest, absent in zip(requests, (first, second), (second, first), strict=True):
        choices = [definition["properties"]["actor_id"] for definition in schema["$defs"].values()
                   if "actor_id" in definition.get("properties", {}) and "const" not in definition["properties"]["actor_id"]]
        assert len(choices) > 1
        assert all(choice == choices[0] and "$ref" in choice for choice in choices)
        catalog = schema["$defs"][choices[0]["$ref"].removeprefix("#/$defs/")]
        assert set(catalog["enum"]) == {hero, guest}
        look = _step("observation", spatial_effect="local", expected_effect="ordinary")
        def parse(actor):
            return model.model_validate(dict(summary="Осмотреть зал.", actions=[dict(look, actor_id=actor)]))
        assert parse(guest).actions[0].actor_id == guest
        with pytest.raises(ValidationError):
            parse(absent)
