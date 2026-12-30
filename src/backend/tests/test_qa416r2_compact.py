from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.services.player_intent_interpreter import PlayerIntentContractDraft, normalize_intent_draft
from tests.test_qa416_actor_schema import _schema


@pytest.mark.product_contract
def test_fixed_fields_are_restored_before_freeze_and_conflicts_rejected():
    hero, npc = str(uuid4()), str(uuid4())
    model, schema = _schema([hero, npc])
    variants = [d["properties"] for d in schema["$defs"].values() if "action_type" in d.get("properties", {})]
    assert variants and all("contribution_kind" not in v for v in variants)
    assert all("spatial_effect" not in v for v in variants if "movement_method" in v)
    move = dict(actor_id=hero, action_type="movement", evidence_quote="Иду в сад",
                intent="Иду в сад.", destination_location="сад", place="new", movement_method="ordinary")
    def freeze(**extra):
        value = model.model_validate(dict(summary="Иду в сад.", actions=[{**move, **extra}]))
        draft = PlayerIntentContractDraft.model_validate(value.model_dump(mode="json"))
        assert draft.actions[0].contribution_kind == "world_action"
        assert value.actions[0].spatial_effect == "travel"
        return normalize_intent_draft(draft, "Иду в сад.")
    assert freeze() == freeze(contribution_kind="world_action", spatial_effect="travel")
    with pytest.raises(ValidationError):
        freeze(contribution_kind="speech")
    with pytest.raises(ValidationError):
        freeze(spatial_effect="local")
