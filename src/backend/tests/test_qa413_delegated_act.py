"""QA-413 D-7: «опиши, что я делаю… выдумывай» was frozen as the hero's act and the outcome invented it."""
from __future__ import annotations

from types import SimpleNamespace

from app.services.player_intent_interpreter import (
    PlayerActionIntentDraft,
    PlayerIntentContractDraft,
    PlayerIntentInterpreter,
    _IntentWire,
    normalize_intent_draft,
)

TEXT = "Опиши, что я делаю от злости: чем я швыряю и что при этом говорю. Мне всё равно, выдумывай."


def test_an_act_the_player_asks_the_master_to_invent_is_a_pending_choice_not_an_action():
    draft = PlayerIntentContractDraft(summary=TEXT, actions=[PlayerActionIntentDraft(
        evidence_quote="чем я швыряю и что при этом говорю", contribution_kind="delegated",
        action_type="other", intent="Швырнуть что-то от злости и что-то сказать",
    )])
    PlayerIntentInterpreter(SimpleNamespace())._apply_ownership(draft, TEXT, None)
    contract = normalize_intent_draft(draft, TEXT)
    assert contract.actions == []
    assert contract.pending_player_choice


def test_the_intent_schema_offers_the_delegated_kind():
    kinds = {variant.get("properties", {}).get("contribution_kind", {}).get("const")
             for variant in _IntentWire.model_json_schema()["$defs"].values()}
    assert "delegated" in kinds
