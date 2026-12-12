"""One canon snapshot per turn, shared by planner, narrator and validator (K2).

Facts come from the TE2 projection and are selected by graph, not by recency: the subjects who are
here (present cast, the scene's place) and the subjects this turn's effects touch. Each entry gets a
short ref (``F<n>``) so the validator can cite exactly which fact a sentence contradicts. Legacy
facts that never reached TE2 (no entity anchor, or written by the legacy pipeline after migration)
are rendered as notes (``N<n>``): visible, citable, but without a subject ID.

Positions and custody are not listed here: present characters, item states and executed steps
already carry them from the executors.
"""
from __future__ import annotations

import json
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.memory_taxonomy_table import FactMemoryProfile
from app.db.tables import Entity, Fact
from app.db.truth_engine_table import FluentAssertion, SemanticType, TruthEventRecord
from app.models.fact_types import PHYSICAL_FACT_TYPES, fact_type_of, predicate_label
from app.models.turn_authority import CanonEntry
from app.services.legacy_fact_migration import MIGRATION_KEY
from app.services.outcome_fact_ledger import fact_type_key
from app.services.truth_engine_receipts import CORE_ENTITY_LOCATION, CORE_ITEM_POSITION

FOCUS_FACT_LIMIT = 32
OTHER_FACT_LIMIT = 8
NOTE_LIMIT = 12
_PHYSICAL_SLOTS = (CORE_ENTITY_LOCATION, CORE_ITEM_POSITION,
                   *(fact_type_key(type_id) for type_id in PHYSICAL_FACT_TYPES))


class CanonView(BaseModel):
    entries: list[CanonEntry] = []

    def refs(self) -> dict[str, str]:
        return {entry.ref: entry.text for entry in self.entries}

    def render(self) -> str:
        return "\n".join(f"{entry.ref}: {entry.text}" for entry in self.entries)


def _value(raw: str) -> str:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return str(raw)
    if value is True:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


async def build_canon_view(
    session: AsyncSession,
    campaign_id: UUID,
    scene_id: UUID | None,
    focus_entity_ids: set[str],
) -> CanonView:
    scene_clause = or_(FluentAssertion.scene_id.is_(None), FluentAssertion.scene_id == str(scene_id)) \
        if scene_id else FluentAssertion.scene_id.is_(None)
    rows = (await session.execute(
        select(FluentAssertion, SemanticType.canonical_label, Entity.canonical_name)
        .join(SemanticType, SemanticType.id == FluentAssertion.semantic_type_id)
        .join(Entity, Entity.id == FluentAssertion.subject_entity_id)
        .where(
            FluentAssertion.campaign_id == str(campaign_id), FluentAssertion.is_current.is_(True),
            scene_clause, or_(SemanticType.system_key.is_(None), SemanticType.system_key.notin_(_PHYSICAL_SLOTS)),
        )
    )).all()
    order = lambda row: (row[2], row[1], row[0].created_at, row[0].id)  # noqa: E731 - deterministic tie-break
    focus = sorted((row for row in rows if row[0].subject_entity_id in focus_entity_ids), key=order)
    others = sorted((row for row in rows if row[0].subject_entity_id not in focus_entity_ids),
                    key=lambda row: (row[0].created_at, row[0].id))[-OTHER_FACT_LIMIT:]
    entries = [
        CanonEntry(
            ref=f"F{index}", text=" — ".join(part for part in (name, label, _value(fluent.value_json)) if part),
            subject_entity_id=UUID(fluent.subject_entity_id), semantic_type_id=UUID(fluent.semantic_type_id),
        )
        for index, (fluent, label, name) in enumerate([*focus[:FOCUS_FACT_LIMIT], *others], start=1)
    ]
    entries += [
        CanonEntry(ref=f"N{index}", text=text, fact_id=fact_id)
        for index, (fact_id, text) in enumerate(await _legacy_notes(session, campaign_id, scene_id), start=1)
    ]
    return CanonView(entries=entries)


async def _legacy_notes(
    session: AsyncSession, campaign_id: UUID, scene_id: UUID | None,
) -> list[tuple[UUID, str]]:
    """Legacy facts TE2 does not hold: never anchored, or written after the one-shot migration."""
    migrated_at = await session.scalar(select(TruthEventRecord.created_at).where(
        TruthEventRecord.campaign_id == str(campaign_id), TruthEventRecord.event_key == MIGRATION_KEY,
    ))
    scope = Fact.scope == "campaign"
    if scene_id:
        scope = or_(scope, (Fact.scope == "scene") & (Fact.scene_id == str(scene_id)))
    rows = (await session.execute(
        select(Fact, FactMemoryProfile.subject_entity_id)
        .outerjoin(FactMemoryProfile, FactMemoryProfile.fact_id == Fact.id)
        .where(Fact.campaign_id == str(campaign_id), Fact.is_current.is_(True),
               Fact.truth_status == "true", scope)
        .order_by(Fact.updated_at, Fact.id)
    )).all()
    notes: dict[str, UUID] = {}
    for fact, anchor in rows:
        if fact_type_of(fact.predicate) not in PHYSICAL_FACT_TYPES \
                and (anchor is None or migrated_at is None or fact.created_at > migrated_at):
            text = " ".join(f"{fact.subject} {predicate_label(fact.predicate)} {fact.object_value or ''}".split())
            notes.setdefault(text, UUID(fact.id))
    return [(fact_id, text) for text, fact_id in notes.items()][-NOTE_LIMIT:]


__all__ = ["CanonEntry", "CanonView", "build_canon_view"]
