"""World facts established by the typed outcome, written to TE2 by ID.

A fact is a ``(subject_entity_id, semantic_type_id) -> value`` fluent. The outcome picks the
subject from the turn's cast/place catalog and the slot from the campaign's fluent catalog (the
closed fact-type catalog seeded as TE2 types, plus slots earlier outcomes defined), or defines one
new slot. Single-cardinality slots supersede by key in the reducer; prose never writes here.
Engine-owned slots (positions, custody) are not offered and are refused: only typed executors
move people and items.
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tables import Entity
from app.db.truth_engine_table import SemanticType
from app.models.fact_types import FACT_TYPE_IDS, FACT_TYPES, OUTCOME_FACT_TYPES
from app.models.truth_engine import (
    CanonicalEventCreate,
    SemanticTypeCreate,
    TruthEffectType,
    TruthEventEffectCreate,
)
from app.models.turn_authority import TurnAuthority
from app.services.truth_engine import SemanticTypeRegistry, WorldReducer

FACT_SLOT_CATALOG_LIMIT = 60
OUTCOME_SLOT_KEYS = frozenset(f"fact_type:{type_id}" for type_id in OUTCOME_FACT_TYPES)


def fact_type_key(type_id: str) -> str:
    return f"fact_type:{type_id}"


async def ensure_fact_types(session: AsyncSession, campaign_id: UUID) -> dict[str, str]:
    """The closed fact-type catalog as TE2 fluent types of this campaign: type ID -> semantic ID."""
    existing = {
        row.system_key: row.id for row in (await session.execute(select(SemanticType).where(
            SemanticType.campaign_id == str(campaign_id),
            SemanticType.system_key.in_([fact_type_key(type_id) for type_id in FACT_TYPE_IDS]),
        ))).scalars()
    }
    created = False
    for type_id in FACT_TYPE_IDS:
        if fact_type_key(type_id) in existing:
            continue
        cardinality, label = FACT_TYPES[type_id]
        row = SemanticType(
            campaign_id=str(campaign_id), system_key=fact_type_key(type_id), kind="fluent",
            canonical_label=label, description=f"{label} ({type_id})", cardinality=cardinality,
        )
        session.add(row)
        created = True
    if created:
        await session.flush()
        existing = {
            row.system_key: row.id for row in (await session.execute(select(SemanticType).where(
                SemanticType.campaign_id == str(campaign_id),
                SemanticType.system_key.in_([fact_type_key(type_id) for type_id in FACT_TYPE_IDS]),
            ))).scalars()
        }
    return {type_id: existing[fact_type_key(type_id)] for type_id in FACT_TYPE_IDS}


def _outcome_writable(slot: SemanticType) -> bool:
    return slot.kind == "fluent" and (slot.system_key is None or slot.system_key in OUTCOME_SLOT_KEYS)


async def fact_slot_catalog(session: AsyncSession, campaign_id: UUID) -> dict[str, dict]:
    """Slots the outcome may write, keyed ``S1..Sn`` for a ``Literal`` choice: catalog types first."""
    await ensure_fact_types(session, campaign_id)
    rows = list((await session.execute(
        select(SemanticType).where(
            SemanticType.campaign_id == str(campaign_id),
            SemanticType.kind == "fluent",
            or_(SemanticType.system_key.is_(None), SemanticType.system_key.in_(OUTCOME_SLOT_KEYS)),
        )
    )).scalars())
    order = {fact_type_key(type_id): index for index, type_id in enumerate(OUTCOME_FACT_TYPES)}
    catalog = sorted((row for row in rows if row.system_key), key=lambda row: order[row.system_key])
    defined = sorted((row for row in rows if not row.system_key), key=lambda row: (row.created_at, row.id))
    rows = catalog + defined[-max(0, FACT_SLOT_CATALOG_LIMIT - len(catalog)):]
    return {
        f"S{index}": {
            "semantic_type_id": row.id, "label": row.canonical_label,
            "description": row.description, "cardinality": row.cardinality,
        }
        for index, row in enumerate(rows, start=1)
    }


class OutcomeFactLedger:
    def __init__(self, session: AsyncSession):
        self._session = session

    async def _slot_id(self, authority: TurnAuthority, fact) -> str | None:
        if fact.new_slot is not None:
            return str(await SemanticTypeRegistry(self._session).create(
                authority.campaign_id, SemanticTypeCreate(
                    kind="fluent", canonical_label=fact.new_slot.label,
                    description=fact.new_slot.description, cardinality=fact.new_slot.cardinality,
                ),
            ))
        slot = await self._session.get(SemanticType, str(fact.semantic_type_id))
        if slot is None or slot.campaign_id != str(authority.campaign_id) or not _outcome_writable(slot):
            return None
        return slot.id

    async def record(self, authority: TurnAuthority, assistant_turn_id: UUID) -> int:
        """One TE2 event per published pair; undo reverts it with the pair and rebuilds."""
        effects, subjects = [], []
        for fact in authority.established_facts:
            subject = await self._session.get(Entity, str(fact.subject_entity_id))
            if subject is None or subject.campaign_id != str(authority.campaign_id):
                continue
            slot_id = await self._slot_id(authority, fact)
            if slot_id is None:
                continue
            subjects.append(fact.subject_entity_id)
            effects.append(TruthEventEffectCreate(effect_type=TruthEffectType.SET_FLUENT, payload={
                "subject_entity_id": subject.id, "semantic_type_id": slot_id,
                "value": fact.value, "authority": "turn_outcome",
            }))
        if effects:
            await WorldReducer(self._session).append_and_reduce(authority.campaign_id, CanonicalEventCreate(
                event_key=f"turn_facts:{assistant_turn_id}", event_type="world_facts_established",
                description="World facts established by the published outcome.",
                source_kind="turn_outcome", source_turn_id=assistant_turn_id,
                participant_ids=list(dict.fromkeys(subjects)), effects=effects,
            ))
        return len(effects)


__all__ = [
    "FACT_SLOT_CATALOG_LIMIT", "OUTCOME_SLOT_KEYS", "OutcomeFactLedger",
    "ensure_fact_types", "fact_slot_catalog", "fact_type_key",
]
