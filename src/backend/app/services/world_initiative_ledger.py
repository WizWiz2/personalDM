"""Record accepted world initiative as durable canon with assistant-turn provenance.

This ledger intentionally does not perform movement, custody, introduction,
damage or other physical changes; those need separate typed executors.
"""
from __future__ import annotations

import json
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.event_repo import EventRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.tables import Character, Event
from app.db.truth_engine_table import WorldThread
from app.services.presence_service import PresenceService
from app.services.truth_engine import WorldReducer
from app.services.world_momentum_service import WorldMomentumService
from app.models.event import EventCreate
from app.models.truth_engine import (
    CLOSED_THREAD_STATUSES,
    CanonicalEventCreate,
    TruthEffectType,
    TruthEventEffectCreate,
)
from app.models.turn_authority import TurnAuthority


class WorldInitiativeLedger:
    def __init__(self, session: AsyncSession):
        self._session = session

    async def _record_thread_changes(self, authority: TurnAuthority, assistant_turn_id: UUID) -> None:
        """TE2 thread lifecycle events of this pair; undo reverts them with the pair and rebuilds."""
        effects, closing = [], set()
        for closure in authority.world_thread_closures:
            thread = await self._session.get(WorldThread, str(closure.thread_id)) if closure.thread_id else None
            if thread is None or thread.campaign_id != str(authority.campaign_id) \
                    or thread.status in CLOSED_THREAD_STATUSES or thread.id in closing:
                continue
            closing.add(thread.id)
            effects.append(TruthEventEffectCreate(effect_type=TruthEffectType.SET_THREAD_STATUS, payload={
                "thread_id": thread.id,
                "status": "resolved" if closure.status == "resolved" else "abandoned",
            }))
        for opened in authority.opened_threads:
            effects.append(TruthEventEffectCreate(effect_type=TruthEffectType.OPEN_THREAD, payload={
                "thread_id": str(uuid4()),
                "summary": opened.summary,
                **({"meeting": opened.meeting.model_dump(mode="json")} if opened.meeting else {}),
                "related_entity_ids": [str(entity_id) for entity_id in opened.related_entity_ids],
                "scene_id": str(authority.target_scene_id) if authority.target_scene_id else None,
            }))
        if effects:
            await WorldReducer(self._session).append_and_reduce(authority.campaign_id, CanonicalEventCreate(
                event_key=f"turn_threads:{assistant_turn_id}", event_type="world_thread_changes",
                description="Directorial threads changed by the published outcome.",
                source_kind="turn_outcome", source_turn_id=assistant_turn_id, effects=effects,
            ))

    async def record(self, authority: TurnAuthority, assistant_turn_id: UUID) -> UUID | None:
        await self._record_thread_changes(authority, assistant_turn_id)
        # Resolve agendas even on a quiet turn with no independent move. Their sources are
        # engine-bound, and events preserve turn provenance for ordinary undo/replay.
        for closure in authority.world_thread_closures:
            if closure.thread_id:
                continue  # A TE2 thread closes by its status event above.
            description = closure.model_dump_json()
            existing_closure = await self._session.scalar(select(Event.id).where(
                Event.campaign_id == str(authority.campaign_id), Event.event_type == "world_thread:closed",
                Event.description == description, Event.source_turns == json.dumps([str(assistant_turn_id)]),
            ))
            if not existing_closure:
                await EventRepository(self._session).create(authority.campaign_id, EventCreate(
                    event_type="world_thread:closed", description=description,
                    importance="normal", participant_ids=[],
                ), source_turns=[assistant_turn_id])
        move = authority.world_move
        if not move:
            return None
        provenance = json.dumps([str(assistant_turn_id)])
        existing = await self._session.scalar(
            select(Event.id).where(
                Event.campaign_id == str(authority.campaign_id),
                Event.event_type.like("world_initiative:%"),
                Event.source_turns == provenance,
            )
        )
        if existing:
            return UUID(existing)
        if move.kind == "deadline" and move.deadline_id:
            if await self._session.get(Event, str(move.deadline_id)):
                return None
        elif move.kind == "deadline" and await WorldMomentumService(
            self._session
        ).deadline_already_triggered(authority.campaign_id, move.source):
            return None  # A published deadline is one-shot until undone.
        location_id = (
            await SceneRepository(self._session).get_location_id(authority.target_scene_id)
            if authority.target_scene_id else None
        )
        if move.actor_id:
            actor = await self._session.get(Character, str(move.actor_id))
            if not actor or not actor.current_location_id:
                raise ValueError("Autonomous NPC has no authoritative physical position")
            if move.kind == "npc_move":
                if not move.destination_location_id:
                    raise ValueError("Typed autonomous NPC move has no destination")
                await PresenceService(self._session).move_to_location(
                    authority.campaign_id,
                    move.actor_id,
                    move.destination_location_id,
                    expected_origin=UUID(actor.current_location_id),
                )
            # Offscreen NPC events happen at that NPC's actual location.
            location_id = UUID(actor.current_location_id)
        created = await EventRepository(self._session).create(
            authority.campaign_id,
            EventCreate(
                event_type=f"world_initiative:{move.kind}",
                description=f"{move.source}\n{move.outcome}",
                world_time=authority.scene_time,
                location_id=location_id,
                participant_ids=[move.actor_id] if move.actor_id else [],
                importance="normal",
            ),
            source_turns=[assistant_turn_id],
            event_id=move.deadline_id if move.kind == "deadline" else None,
        )
        return created.id
