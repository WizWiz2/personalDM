"""K2: one CanonView per turn; the validator's canon conflicts must cite one of its refs."""
from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.fact import FactCreate
from app.models.truth_engine import CanonicalEventCreate, TruthEffectType, TruthEventEffectCreate
from app.models.turn_authority import CanonEntry, TurnAuthority
from app.db.repositories.fact_repo import FactRepository
from app.services.canon_view import FOCUS_FACT_LIMIT, OTHER_FACT_LIMIT, build_canon_view
from app.services.outcome_fact_ledger import ensure_fact_types
from app.services.truth_engine import WorldReducer
from app.services.turn_authority_validator import TurnAuthorityValidator, findings_model
from tests.test_qa219_regressions import _world


async def _set(db_session, cid, subject, type_id, value, key):
    await WorldReducer(db_session).append_and_reduce(cid, CanonicalEventCreate(
        event_key=key, event_type="test", description="test", source_kind="test",
        effects=[TruthEventEffectCreate(effect_type=TruthEffectType.SET_FLUENT, payload={
            "subject_entity_id": str(subject), "semantic_type_id": type_id, "value": value})],
    ))


@pytest.mark.asyncio
async def test_focus_facts_are_selected_by_graph_not_recency(db_session):
    cid, room, elsewhere, _, npc, letter, scene = await _world(db_session)
    types = await ensure_fact_types(db_session, cid)
    # An old fact about who is here: the legacy slice (12 newest public facts) dropped it.
    await _set(db_session, cid, npc, types["condition"], "ранена", "old")
    for index in range(OTHER_FACT_LIMIT + 6):
        await _set(db_session, cid, elsewhere, types["trait"], f"деталь {index}", f"noise:{index}")
    await _set(db_session, cid, npc, types["location"], str(room), "physical")

    view = await build_canon_view(db_session, cid, scene, {str(npc)})

    assert view.entries[0].ref == "F1" and view.entries[0].text == "Алиса — физическое/душевное состояние — ранена"
    facts = [entry for entry in view.entries if entry.ref.startswith("F")]
    assert len(facts) == 1 + OTHER_FACT_LIMIT  # every focus fact, the latest few others
    assert all(entry.semantic_type_id is None or str(entry.semantic_type_id) != types["location"] for entry in facts)
    assert FOCUS_FACT_LIMIT >= 12


@pytest.mark.asyncio
async def test_legacy_facts_without_an_anchor_are_citable_notes(db_session):
    cid, *_, scene = await _world(db_session)
    await FactRepository(db_session).create(cid, FactCreate(subject="колокол", predicate="operational_state",
                                                            object_value="треснул"))
    await FactRepository(db_session).create(cid, FactCreate(subject="колокол", predicate="location",
                                                            object_value="башня"))
    view = await build_canon_view(db_session, cid, scene, set())
    assert [(entry.ref, entry.text) for entry in view.entries] == [
        ("N1", "колокол работает/сломано/включено треснул")]


def _authority(**updates) -> TurnAuthority:
    return TurnAuthority(campaign_id=uuid4(), trigger_turn_id=uuid4(), player_input="Смотрю на Алису.",
                         canon=[CanonEntry(ref="F1", text="Алиса — состояние — ранена")], **updates)


def test_a_canon_conflict_must_cite_a_ref_and_names_the_fact_in_its_correction():
    prose = "Алиса цела и невредима."
    wire = findings_model(_authority(), prose)
    assert "canon_conflict" not in wire.model_json_schema()["$defs"]["FoundViolation"]["properties"][
        "violation_type"]["enum"]
    with pytest.raises(ValidationError):
        wire.model_validate({"canon_conflicts": [{"sentence": "S0", "contradicts": "F9"}]})
    with pytest.raises(ValidationError):
        wire.model_validate({"violations": [{"violation_type": "canon_conflict", "sentence": "S0"}]})

    data = wire.model_validate({"canon_conflicts": [{"sentence": "S0", "contradicts": "F1"}]}).model_dump()
    result = TurnAuthorityValidator._interpret(_authority(), prose, data)
    [violation] = result.violations
    assert (result.verdict, violation.violation_type) == ("repair_required", "canon_conflict")
    assert "Алиса — состояние — ранена" in violation.correction


def test_without_anything_to_cite_no_canon_conflict_can_be_reported():
    authority = TurnAuthority(campaign_id=uuid4(), trigger_turn_id=uuid4(), player_input="Жду.")
    wire = findings_model(authority, "Тихо.")
    assert wire.model_json_schema()["properties"]["canon_conflicts"]["maxItems"] == 0
    assert set(authority.validator_payload()["canon"]) == set()


def test_an_item_ref_states_custody_not_just_a_name():
    """QA-411 A-5: a bare item name made any sentence about coins a 'conflict'."""
    from app.models.item_state import ItemStateSnapshot

    authority = _authority(item_states=[
        ItemStateSnapshot(item_id=uuid4(), name="Горсть монет", owner_name="Марта"),
        ItemStateSnapshot(item_id=uuid4(), name="Расписка", location_name="Кладовая",
                          placement_detail="на полке"),
    ])
    refs = authority.citable_refs()
    assert refs["I0"] == "Горсть монет — у Марта"
    assert refs["I1"] == "Расписка — Кладовая, на полке"


def test_a_step_correction_never_asks_for_a_move_the_turn_did_not_authorize():
    """QA-411 A-1: quoting a step that reads like a move made repair re-add the move, then fail."""
    prose = "Ты остаёшься в сенях."
    authority = _authority(action_sequence={"steps": [{
        "action_type": "interaction", "status": "completed",
        "observable_outcome": "Мирко проходит из сеней в общий зал. Марты там нет.",
    }]})
    data = findings_model(authority, prose).model_validate(
        {"canon_conflicts": [{"sentence": "S0", "contradicts": "A0"}]}).model_dump()
    [violation] = TurnAuthorityValidator._interpret(authority, prose, data).violations
    assert "Никто не меняет места" in violation.correction


def test_validator_is_told_positions_never_come_from_step_text():
    _SYSTEM_PROMPT = TurnAuthorityValidator.SYSTEM_PROMPT

    assert "never moves anyone" in " ".join(_SYSTEM_PROMPT.split())
