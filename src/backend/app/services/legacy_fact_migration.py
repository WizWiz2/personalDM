"""One-shot move of legacy facts into TE2 fluents (K1.4).

A current, true fact anchored to an entity (``FactMemoryProfile.subject_entity_id``)
becomes a ``set_fluent`` on the TE2 type of its closed catalog predicate. Facts from a turn keep
that turn as provenance, so undoing it reverts the migrated copy too. A fact without an anchor
has no subject ID to be checked against: it stays a legacy note for narrator context only.
Positions and custody are not migrated: executors already own them as engine TE2 slots.
Directorial theses are not migrated here: they become threads when world momentum reads TE2
threads alone (K3), otherwise each would be offered twice.
"""
from __future__ import annotations

from collections import defaultdict
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.memory_taxonomy_table import FactMemoryProfile
from app.db.tables import Entity, Fact, Turn
from app.db.truth_engine_table import TruthEventRecord
from app.models.fact_types import PHYSICAL_FACT_TYPES, fact_type_of
from app.models.truth_engine import CanonicalEventCreate, TruthEffectType, TruthEventEffectCreate
from app.services.outcome_fact_ledger import ensure_fact_types
from app.services.truth_engine import WorldReducer

MIGRATION_KEY = "legacy_fact_migration:v1"


async def migrate_legacy_facts(session: AsyncSession, campaign_id: UUID) -> int | None:
    """Migrate once per campaign; returns migrated fact count, or None when already done."""
    if await session.scalar(select(TruthEventRecord.event_id).where(
        TruthEventRecord.campaign_id == str(campaign_id), TruthEventRecord.event_key == MIGRATION_KEY,
    )):
        return None
    types = await ensure_fact_types(session, campaign_id)
    rows = (await session.execute(
        select(Fact, FactMemoryProfile.subject_entity_id, Turn.id)
        .join(FactMemoryProfile, FactMemoryProfile.fact_id == Fact.id)
        .join(Entity, Entity.id == FactMemoryProfile.subject_entity_id)
        .outerjoin(Turn, Turn.id == Fact.source_turn_id)
        .where(
            Fact.campaign_id == str(campaign_id), Fact.is_current.is_(True), Fact.truth_status == "true",
            Entity.campaign_id == str(campaign_id),
        )
        .order_by(Fact.created_at, Fact.id)
    )).all()
    by_turn: dict[str | None, list[TruthEventEffectCreate]] = defaultdict(list)
    rows = [row for row in rows if fact_type_of(row[0].predicate) not in PHYSICAL_FACT_TYPES]
    for fact, subject_id, turn_id in rows:
        by_turn[turn_id].append(TruthEventEffectCreate(effect_type=TruthEffectType.SET_FLUENT, payload={
            "subject_entity_id": subject_id,
            "semantic_type_id": types[fact_type_of(fact.predicate)],
            "value": fact.object_value if fact.object_value is not None else True,
            "scene_id": fact.scene_id if fact.scope == "scene" else None,
            "authority": "legacy_migration",
            "confidence": fact.confidence,
        }))
    reducer = WorldReducer(session)
    for turn_id, effects in by_turn.items():
        if turn_id is None:
            continue
        await reducer.append_and_reduce(campaign_id, CanonicalEventCreate(
            event_key=f"legacy_facts:{turn_id}", event_type="legacy_facts_migrated",
            description="Legacy facts of this turn moved into TE2.", source_kind="legacy_migration",
            source_turn_id=UUID(turn_id), effects=effects,
        ))
    # The marker carries the facts no turn owns; writing it last makes a partial run retry whole.
    await reducer.append_and_reduce(campaign_id, CanonicalEventCreate(
        event_key=MIGRATION_KEY, event_type="legacy_facts_migrated",
        description="Legacy facts without a source turn moved into TE2.", source_kind="legacy_migration",
        effects=by_turn.get(None, []),
    ))
    return len(rows)


__all__ = ["MIGRATION_KEY", "migrate_legacy_facts"]
