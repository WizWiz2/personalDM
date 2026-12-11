"""K1.5 shadow: what the legacy prose pipeline wrote for a turn versus what the typed outcome did.

Diagnostics only. Both sides are keyed by ``(subject entity ID, TE2 slot ID)``; a legacy fact
without an anchor can only be listed as legacy-only. Values are recorded side by side, never
compared as text. The record lands in the assistant turn snapshot for the debugger and playtest
reports, so the switch to TE2 as the only writer (K3) is judged on observed divergence.
"""
from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.memory_taxonomy_table import FactMemoryProfile
from app.db.tables import Fact, Turn
from app.db.truth_engine_table import TruthEventEffect, TruthEventRecord
from app.models.fact_types import PHYSICAL_FACT_TYPES, fact_type_of
from app.services.outcome_fact_ledger import ensure_fact_types

SNAPSHOT_KEY = "k1_fact_shadow"


async def capture_fact_shadow(session: AsyncSession, campaign_id: UUID, assistant_turn_id: UUID) -> dict:
    types = await ensure_fact_types(session, campaign_id)
    legacy: dict[tuple[str, str], object] = {}
    unanchored: list[dict] = []
    for fact, anchor in (await session.execute(
        select(Fact, FactMemoryProfile.subject_entity_id)
        .outerjoin(FactMemoryProfile, FactMemoryProfile.fact_id == Fact.id)
        .where(Fact.campaign_id == str(campaign_id), Fact.source_turn_id == str(assistant_turn_id),
               Fact.truth_status == "true")
        .order_by(Fact.created_at, Fact.id)
    )).all():
        if fact_type_of(fact.predicate) in PHYSICAL_FACT_TYPES:
            continue
        if anchor is None:
            unanchored.append({"subject": fact.subject, "predicate": fact.predicate, "value": fact.object_value})
        else:
            legacy[(anchor, types[fact_type_of(fact.predicate)])] = fact.object_value

    outcome: dict[tuple[str, str], object] = {}
    event_id = await session.scalar(select(TruthEventRecord.event_id).where(
        TruthEventRecord.campaign_id == str(campaign_id),
        TruthEventRecord.event_key == f"turn_facts:{assistant_turn_id}",
        TruthEventRecord.status == "active",
    ))
    if event_id:
        for effect in (await session.execute(
            select(TruthEventEffect).where(TruthEventEffect.event_id == event_id)
        )).scalars():
            payload = json.loads(effect.payload_json)
            outcome[(payload["subject_entity_id"], payload["semantic_type_id"])] = payload.get("value")

    def item(key, **values):
        return {"subject_entity_id": key[0], "semantic_type_id": key[1], **values}

    record = {
        "both": [item(key, legacy=legacy[key], outcome=outcome[key]) for key in legacy if key in outcome],
        "legacy_only": [item(key, legacy=legacy[key]) for key in legacy if key not in outcome],
        "outcome_only": [item(key, outcome=outcome[key]) for key in outcome if key not in legacy],
        "legacy_unanchored": unanchored,
    }
    record["counts"] = {name: len(values) for name, values in record.items()}

    assistant = await session.get(Turn, str(assistant_turn_id))
    if assistant is not None:
        try:
            snapshot = json.loads(assistant.context_snapshot or "{}")
        except (TypeError, ValueError):
            snapshot = {}
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        snapshot[SNAPSHOT_KEY] = record
        assistant.context_snapshot = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
        await session.flush()
    return record


__all__ = ["SNAPSHOT_KEY", "capture_fact_shadow"]
