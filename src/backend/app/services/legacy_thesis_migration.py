"""One-shot move of directorial theses into TE2 threads (K3.5).

Active ``tension`` and ``unresolved_beat`` theses were the curator's agendas for world momentum and
the plot source. They become open TE2 threads of their scene, keyed by a backend-issued id, so
world momentum and the plot source read one store and the typed outcome closes them by id. A
thesis from a turn keeps that turn as provenance, so undoing it removes the thread too.
"""
from __future__ import annotations

import json
from collections import defaultdict
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tables import Entity, Scene, SceneThesis, Turn
from app.db.truth_engine_table import TruthEventRecord
from app.models.truth_engine import CanonicalEventCreate, TruthEffectType, TruthEventEffectCreate
from app.services.truth_engine import WorldReducer

MIGRATION_KEY = "legacy_thesis_migration:v1"
LEGACY_THREAD_KEY_PREFIX = "legacy_theses"
THREAD_THESIS_TYPES = ("tension", "unresolved_beat")


async def migrate_legacy_theses(session: AsyncSession, campaign_id: UUID) -> int | None:
    if await session.scalar(select(TruthEventRecord.event_id).where(
        TruthEventRecord.campaign_id == str(campaign_id), TruthEventRecord.event_key == MIGRATION_KEY,
    )):
        return None
    rows = (await session.execute(
        select(SceneThesis, Turn.id)
        .join(Scene, Scene.id == SceneThesis.scene_id)
        .outerjoin(Turn, Turn.id == SceneThesis.source_turn_id)
        .where(Scene.campaign_id == str(campaign_id), SceneThesis.status == "active",
               SceneThesis.thesis_type.in_(THREAD_THESIS_TYPES))
        .order_by(SceneThesis.created_at, SceneThesis.id)
    )).all()
    known = set((await session.execute(
        select(Entity.id).where(Entity.campaign_id == str(campaign_id)))).scalars())
    by_turn: dict[str | None, list[TruthEventEffectCreate]] = defaultdict(list)
    for thesis, turn_id in rows:
        try:
            related = [item for item in json.loads(thesis.related_entity_ids or "[]") if item in known]
        except (TypeError, ValueError):
            related = []
        thesis.status = "migrated"  # the thread is the agenda now; the note must not show twice
        by_turn[turn_id].append(TruthEventEffectCreate(effect_type=TruthEffectType.OPEN_THREAD, payload={
            "thread_id": str(uuid4()), "summary": thesis.text, "related_entity_ids": related[:4],
            "scene_id": thesis.scene_id,
        }))
    reducer = WorldReducer(session)
    for turn_id, effects in by_turn.items():
        if turn_id is not None:
            await reducer.append_and_reduce(campaign_id, CanonicalEventCreate(
                event_key=f"{LEGACY_THREAD_KEY_PREFIX}:{turn_id}", event_type="legacy_theses_migrated",
                description="Directorial theses of this turn moved into TE2 threads.",
                source_kind="legacy_migration", source_turn_id=UUID(turn_id), effects=effects,
            ))
    await reducer.append_and_reduce(campaign_id, CanonicalEventCreate(
        event_key=MIGRATION_KEY, event_type="legacy_theses_migrated",
        description="Directorial theses without a source turn moved into TE2 threads.",
        source_kind="legacy_migration", effects=by_turn.get(None, []),
    ))
    return len(rows)


__all__ = ["LEGACY_THREAD_KEY_PREFIX", "MIGRATION_KEY", "THREAD_THESIS_TYPES", "migrate_legacy_theses"]
