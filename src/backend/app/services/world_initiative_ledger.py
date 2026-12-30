"""Record accepted world initiative as durable canon with assistant-turn provenance.

Typed movement is delegated to PresenceService with an undo receipt.
"""
from __future__ import annotations

import json
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.event_repo import EventRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.tables import Character, Event
from app.services.presence_service import PresenceService
from app.services.truth_engine import WorldReducer
from app.services.world_momentum_service import WorldMomentumService
from app.models.event import EventCreate
from app.models.truth_engine import (
    CanonicalEventCreate,
    TruthEffectType,
    TruthEventEffectCreate,
)
from app.models.turn_authority import TurnAuthority


class WorldInitiativeLedger:
    def __init__(self, session: AsyncSession):
        self._session = session
        self.move_before: dict[str, str] | None = None

    async def _record_thread_changes(self, authority: TurnAuthority, assistant_turn_id: UUID) -> None:
        """TE2 thread lifecycle events of this pair; undo reverts them with the pair and rebuilds."""
        effects = []
        for closure in await WorldMomentumService(self._session).grounded_closures(
            authority.campaign_id, authority.target_scene_id, authority.world_thread_closures,
        ):
            if not closure.thread_id:
                continue
            effects.append(TruthEventEffectCreate(effect_type=TruthEffectType.SET_THREAD_STATUS, payload={
                "thread_id": str(closure.thread_id),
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
        self.move_before = None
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
            ).order_by(Event.created_at).limit(1)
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
                before = {"actor_id": str(move.actor_id), "origin_location_id": actor.current_location_id,
                          "destination_location_id": str(move.destination_location_id)}
                presence = PresenceService(self._session)
                await presence.move_to_location(
                    authority.campaign_id,
                    move.actor_id,
                    move.destination_location_id,
                    expected_origin=move.origin_location_id or UUID(actor.current_location_id),
                )
                if location_id == move.destination_location_id and authority.target_scene_id:
                    scene_id = authority.target_scene_id
                    if move.actor_id not in await SceneRepository(self._session).get_participants(scene_id):
                        await presence.add_participant(scene_id, move.actor_id)
                        before["joined_scene_id"] = str(scene_id)
                self.move_before = before
            # Offscreen NPC events happen at that NPC's actual location.
            location_id = UUID(actor.current_location_id)
        primary_id = None
        for index, item in enumerate([move, *authority.additional_deadlines]):
            if index and (item.kind != "deadline" or not item.deadline_id
                          or bool(item.due_phase) == bool(item.due_event)):
                raise ValueError("Invalid scheduled deadline receipt")
            if item.kind == "deadline" and item.due_event and item.deadline_id:
                # Both receipts belong to the same assistant pair, including when
                # a separate NPC initiative occupies the primary world move.
                await WorldReducer(self._session).append_and_reduce(
                    authority.campaign_id, CanonicalEventCreate(
                        event_key=f"scheduled_event:{assistant_turn_id}:{item.deadline_id}",
                        event_type="scheduled_world_event", source_kind="scheduled_world_event",
                        source_turn_id=assistant_turn_id, world_time=authority.scene_time,
                        description=item.due_event.outcome,
                        payload={"deadline_id": str(item.deadline_id), "trigger": item.due_event.model_dump(),
                                 **({"dispatched_item_ids": [str(d.item_id) for d in item.dispatches]}
                                    if item.dispatches else {}),
                                 **({"trigger_actions": item.trigger_actions} if item.trigger_actions else {})},
                    ),
                )
            created = await EventRepository(self._session).create(
                authority.campaign_id,
                EventCreate(
                    event_type=f"world_initiative:{item.kind}",
                    description=f"{item.source}\n{item.outcome}",
                    world_time=item.due_phase or authority.scene_time,
                    location_id=location_id if not index else None,
                    participant_ids=[item.actor_id] if item.actor_id else [],
                    importance="normal",
                ),
                source_turns=[assistant_turn_id],
                event_id=item.deadline_id if item.kind == "deadline" else None,
            )
            if not index:
                primary_id = created.id
        return primary_id
