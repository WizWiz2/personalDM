"""K1.5: the shadow record keys both writers by entity and slot ID and never compares text."""
from __future__ import annotations

import json

import pytest

from app.db.repositories.fact_repo import FactRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Turn
from app.models.fact import FactCreate
from app.models.turn import TurnCreate
from app.models.turn_authority import FactClaim, TurnAuthority
from app.services.fact_shadow import SNAPSHOT_KEY, capture_fact_shadow
from app.services.outcome_fact_ledger import OutcomeFactLedger, ensure_fact_types
from tests.test_qa219_regressions import _world


@pytest.mark.asyncio
async def test_shadow_lists_agreement_and_each_writer_s_extra_facts(db_session):
    cid, room, _, _, npc, _, scene = await _world(db_session)
    types = await ensure_fact_types(db_session, cid)
    turns = TurnRepository(db_session)
    user = await turns.create(cid, TurnCreate(role="user", content="Бью Алису и запираю дверь.", scene_id=scene))
    assistant = await turns.create(cid, TurnCreate(
        role="assistant", content="Алиса ранена, дверь заперта.", scene_id=scene, parent_turn_id=user.id))

    await OutcomeFactLedger(db_session).record(TurnAuthority(
        campaign_id=cid, trigger_turn_id=user.id, player_input="x", target_scene_id=scene, established_facts=[
            FactClaim(subject_entity_id=npc, subject_name="Алиса", semantic_type_id=types["condition"],
                      slot_label="состояние", value="ранена"),
            FactClaim(subject_entity_id=room, subject_name="комната", semantic_type_id=types["access_state"],
                      slot_label="доступ", value="заперта"),
        ]), assistant.id)
    facts = FactRepository(db_session)
    # Same key, different wording: still the same fact for the shadow.
    await facts.create(cid, FactCreate(subject="Алиса", predicate="condition", object_value="кровоточит",
                                       subject_entity_id=npc, source_turn_id=assistant.id))
    await facts.create(cid, FactCreate(subject="Алиса", predicate="role", object_value="стражница",
                                       subject_entity_id=npc, source_turn_id=assistant.id))
    await facts.create(cid, FactCreate(subject="фонарь", predicate="operational_state", object_value="погас",
                                       source_turn_id=assistant.id))

    record = await capture_fact_shadow(db_session, cid, assistant.id)

    assert record["both"] == [{"subject_entity_id": str(npc), "semantic_type_id": types["condition"],
                               "legacy": "кровоточит", "outcome": "ранена"}]
    assert record["legacy_only"] == [{"subject_entity_id": str(npc), "semantic_type_id": types["role"],
                                      "legacy": "стражница"}]
    assert record["outcome_only"] == [{"subject_entity_id": str(room), "semantic_type_id": types["access_state"],
                                       "outcome": "заперта"}]
    assert [item["subject"] for item in record["legacy_unanchored"]] == ["фонарь"]
    stored = json.loads((await db_session.get(Turn, str(assistant.id))).context_snapshot)
    assert stored[SNAPSHOT_KEY]["counts"] == {"both": 1, "legacy_only": 1, "outcome_only": 1, "legacy_unanchored": 1}
