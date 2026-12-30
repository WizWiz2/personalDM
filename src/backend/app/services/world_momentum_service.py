"""Ground independent story developments in published canon and NPC goals.

Read-only selection: this service offers possible sources and a pacing signal.
It NEVER moves characters or changes facts. A separate authority gate validates
the selected event before narration and the world initiative ledger publishes it.
"""
from __future__ import annotations

import json
from collections import defaultdict, deque
from uuid import UUID, uuid5

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.campaign_setup_repo import CampaignSetupRepository
from app.models.session_zero_interview import SessionZeroDeadline
from app.services.scene_state_service import SceneStateService
from app.db.action_sequence_table import ActionSequence, ActionStep
from app.db.scene_transition_table import SceneTransition
from app.db.scene_location_table import SceneLocationLink
from app.models.turn_authority import PhaseWindow, PlannedWorldMove, WorldThreadClosure
from app.db.scene_state_table import LocationExit, SceneRuntimeState
from app.db.truth_engine_table import TruthEventRecord, WorldThread
from app.services.legacy_thesis_migration import LEGACY_THREAD_KEY_PREFIX, MIGRATION_KEY as LEGACY_THESIS_MIGRATION_KEY
from app.models.truth_engine import CLOSED_THREAD_STATUSES
from app.db.tables import (
    Campaign, Character, CharacterGoal, Entity, Event, Scene, SceneParticipant,
    Turn,
)


def initiative_input(snapshot: dict) -> dict:
    """Send each scheduled consequence once. Keep the complete snapshot for authority and audit."""
    view = dict(snapshot)
    schedule = {d["deadline_id"]: d for d in view.pop("scheduled_deadlines", ())}
    sources = []
    for item in snapshot["sources"]:
        deadline = schedule.pop(item.get("deadline_id"), {})
        sources.append({k: v for k, v in (deadline | item).items() if v is not None})
    view["sources"] = sources
    if schedule:  # preserve any entries beyond the candidate cap
        view["scheduled_deadlines"] = list(schedule.values())
    due = view.pop("automatic_deadline", None)
    if due and due.get("deadline_id"):
        view["automatic_deadline_id"] = due["deadline_id"]
    elif due:
        view["automatic_deadline"] = due
    return view


def _meeting_ready(campaign_id: UUID):
    """Only active TE2 receipts release conditional meetings, including after rebuild or undo."""
    occurred = select(func.json_extract(TruthEventRecord.payload_json, "$.deadline_id")).where(
        TruthEventRecord.campaign_id == str(campaign_id),
        TruthEventRecord.source_kind == "scheduled_world_event",
        TruthEventRecord.status == "active",
    )
    return or_(WorldThread.meeting_deadline_id.is_(None), WorldThread.meeting_deadline_id.in_(occurred))


def _distances_to(goal: str, incoming: dict[str, set[str]]) -> dict[str, int]:
    """Fewest directed, usable exits remaining. Cycles and dead ends cannot advance a meeting."""
    distance = {goal: 0}
    queue = deque([goal])
    while queue:
        place = queue.popleft()
        for origin in incoming.get(place, ()):
            if origin not in distance:
                distance[origin] = distance[place] + 1
                queue.append(origin)
    return distance


class WorldMomentumService:
    QUIET_TURNS_THRESHOLD = 6
    MAX_THREAD_SOURCES = 12

    def __init__(self, session: AsyncSession):
        self._session = session

    async def scheduled_deadlines(self, campaign_id: UUID) -> list[dict]:
        setups = CampaignSetupRepository(self._session)
        setup = await setups.get(campaign_id)
        custom = setups.decode_dict(setup.custom_fields) if setup else {}
        schedule = (custom.get("scheduled_deadlines") or [])[:4]
        if not schedule:
            return []
        # Session Zero is frozen at campaign start. Use the original slot even
        # when another entry is invalid. The one-shot ledger receipt shares its ID.
        keys = [str(uuid5(campaign_id, f"session-zero:deadline:{i}")) for i in range(len(schedule))]
        fired = dict((await self._session.execute(
            select(Event.id, Event.description).where(Event.campaign_id == str(campaign_id),
                                                       Event.event_type == "world_initiative:deadline")
        )).all())
        legacy = [text for key, text in fired.items() if key not in keys]
        dispatches = defaultdict(list)
        for entity_id, fields in (await self._session.execute(
            select(Entity.id, Entity.custom_fields).where(
                Entity.campaign_id == str(campaign_id), Entity.entity_type == "item",
                func.json_extract(Entity.custom_fields, "$.dispatch_deadline").in_(keys),
            ).order_by(Entity.id)
        )).all():
            data = json.loads(fields)
            dispatches[data["dispatch_deadline"]].append(dict(
                item_id=entity_id, origin_id=data["dispatch_origin"], keeper_id=data.get("dispatch_keeper")))
        result = []
        for key, raw in zip(keys, schedule):
            try:
                deadline = SessionZeroDeadline.model_validate(raw)
            except (ValueError, TypeError):
                continue
            if key in fired or (deadline.due_phase and any(
                text.startswith(deadline.source + "\n") for text in legacy
            )):
                continue
            outcome = deadline.consequence
            if deadline.due_event:
                outcome = f"{deadline.due_event.outcome} {outcome}"
            result.append({"kind": "deadline", "deadline_id": key, "source": deadline.source,
                           "outcome": outcome, "due_phase": deadline.due_phase,
                           **({"dispatches": dispatches[key]} if dispatches[key] else {}),
                           **({"due_event": deadline.due_event.model_dump()} if deadline.due_event else {})})
        return result

    async def reached_deadlines(
        self, campaign_id: UUID, turn_id: UUID, window: PhaseWindow, final_time: str | None,
        schedule: list[dict], *, multiple_steps: bool,
    ) -> list[PlannedWorldMove]:
        """Expand confirmed forward clock changes. An unknown start establishes no prior interval."""
        phases = SceneStateService.TIME_PHASES
        visited = [window.initial_phase] if window.initial_phase else []
        points = []
        if multiple_steps:
            points = list(await self._session.scalars(
                select(SceneTransition.time_after)
                .join(ActionStep, ActionStep.transition_id == SceneTransition.id)
                .join(ActionSequence, ActionSequence.id == ActionStep.sequence_id)
                .where(ActionSequence.campaign_id == str(campaign_id),
                       ActionSequence.trigger_turn_id == str(turn_id),
                       ActionStep.status == "completed", SceneTransition.time_after.is_not(None),
                       SceneTransition.status.in_(("prepared", "applied")))
                .order_by(ActionStep.step_index)
            ))
        for point in [*points, final_time]:
            end = SceneStateService.normalize_day_part(point)
            if not end:
                continue
            if not visited:
                visited.append(end)
            while visited[-1] != end:
                visited.append(phases[(phases.index(visited[-1]) + 1) % len(phases)])
        allowed = {str(key) for key in window.deadline_ids}
        return [
            PlannedWorldMove.model_validate(entry)
            for phase in dict.fromkeys(visited) for entry in schedule
            if entry["deadline_id"] in allowed and entry["due_phase"] == phase
        ]

    async def grounded_closures(
        self, campaign_id: UUID, scene_id: UUID | None, reviews: list[WorldThreadClosure],
    ) -> list[WorldThreadClosure]:
        """Check proposed reviews against the current world, never against recalled prose."""
        ids = {str(r.thread_id) for r in reviews if r.thread_id}
        if not ids:
            return list(reviews)
        # Historical membership survives travel. Both actual positions must still match.
        present = (
            select(func.count(func.distinct(SceneParticipant.entity_id)))
            .join(Character, Character.entity_id == SceneParticipant.entity_id)
            .join(Entity, Entity.id == Character.entity_id)
            .join(SceneLocationLink, SceneLocationLink.scene_id == SceneParticipant.scene_id)
            .where(
                SceneParticipant.scene_id == str(scene_id),
                Campaign.current_scene_id == SceneParticipant.scene_id,
                SceneLocationLink.location_id == WorldThread.meeting_location_id,
                Character.current_location_id == WorldThread.meeting_location_id,
                Entity.status.not_in(("dead", "destroyed")),
                or_(Character.entity_id == WorldThread.meeting_actor_id,
                    Character.entity_id == Campaign.player_character_id),
            ).correlate(WorldThread, Campaign).scalar_subquery()
        )
        rows = await self._session.execute(
            select(WorldThread.id, WorldThread.meeting_actor_id, present, _meeting_ready(campaign_id))
            .join(Campaign, Campaign.id == WorldThread.campaign_id)
            .where(WorldThread.campaign_id == str(campaign_id), WorldThread.id.in_(ids),
                   WorldThread.status.not_in(CLOSED_THREAD_STATUSES))
        )
        available = {tid: (actor, count, ready) for tid, actor, count, ready in rows}
        accepted = []
        for review in reviews:
            if not review.thread_id:
                accepted.append(review)
                continue
            match = available.get(str(review.thread_id))
            if match is None:
                continue
            actor, count, ready = match
            if actor and (actor != str(review.actor_id) or (review.status == "resolved" and (not ready or count != 2))):
                continue
            del available[str(review.thread_id)]
            accepted.append(review)
        return accepted

    async def threads(self, campaign_id: UUID, scene_id: UUID | None, *, schedule=None) -> list[dict]:
        if scene_id is None:
            return []
        campaign = await self._session.get(Campaign, str(campaign_id))
        if not campaign:
            return []
        items: list[dict] = []
        runtime = await self._session.get(SceneRuntimeState, str(scene_id))
        if runtime and runtime.active_conflict:
            items.append({
                "source": runtime.active_conflict,
                "actor_id": None,
                "actor_name": None,
                "actor_location_id": None,
                "offscreen": False,
            })
        # Deadlines outrank optional actor threads and stale scene notes, and
        # a completed deadline must never be fed back as an active pressure.
        if schedule is None:
            schedule = await self.scheduled_deadlines(campaign_id)
        for deadline in schedule:
            items.append({
                "deadline_id": deadline["deadline_id"],
                "source": deadline["source"],
                "actor_id": None,
                "actor_name": None,
                "actor_location_id": None,
                "offscreen": False,
                "due_phase": deadline["due_phase"],
                **({"due_event": deadline["due_event"]} if deadline.get("due_event") else {}),
            })

        # TE2 threads: identity is the id, and their status already says they are open. A thread
        # migrated from a scene note stays an agenda of its scene while that scene runs; once the
        # scene ends, its open question carries on (QA-411 K-2: it used to hang open, offered nowhere).
        legacy = select(TruthEventRecord.event_id).where(
            TruthEventRecord.campaign_id == str(campaign_id),
            or_(TruthEventRecord.event_key.like(f"{LEGACY_THREAD_KEY_PREFIX}:%"),
                TruthEventRecord.event_key == LEGACY_THESIS_MIGRATION_KEY),
        )
        current_scene = await SceneRepository(self._session).get_by_id(scene_id)
        current_place_id = str(current_scene.location_id) if current_scene and current_scene.location_id else None
        for thread, actor_name, origin, actor_status, ready in (await self._session.execute(
            select(WorldThread, Entity.canonical_name, Character.current_location_id, Entity.status,
                   _meeting_ready(campaign_id))
            .outerjoin(Entity, Entity.id == WorldThread.meeting_actor_id)
            .outerjoin(Character, Character.entity_id == Entity.id)
            .where(
                WorldThread.campaign_id == str(campaign_id),
                WorldThread.status.not_in(CLOSED_THREAD_STATUSES),
                or_(
                    WorldThread.opened_by_event_id.not_in(legacy),
                    WorldThread.scene_id == str(scene_id),
                    WorldThread.scene_id.in_(select(Scene.id).where(
                        Scene.campaign_id == str(campaign_id), Scene.status != "active",
                    )),
                ),
            ).order_by(WorldThread.meeting_actor_id.is_(None), WorldThread.id)
        )).all():
            if thread.meeting_actor_id and (actor_status != "active" or not origin
                                            or thread.meeting_actor_id == campaign.player_character_id):
                continue
            items.append({
                "source": thread.summary,
                "actor_id": thread.meeting_actor_id,
                "actor_name": actor_name,
                "actor_location_id": origin,
                "offscreen": bool(origin and origin != current_place_id),
                **({"meeting_location_id": thread.meeting_location_id} if thread.meeting_location_id else {}),
                **({"waiting_for_deadline_id": thread.meeting_deadline_id} if not ready else {}),
                "te2_thread_id": thread.id,
            })

        # Only previously encountered actors, not every hidden NPC in the DB.
        seen_ids = select(SceneParticipant.entity_id).join(
            Scene, SceneParticipant.scene_id == Scene.id,
        ).where(Scene.campaign_id == str(campaign_id))
        rows = await self._session.execute(
            select(CharacterGoal, Entity, Character)
            .join(Entity, Entity.id == CharacterGoal.character_id)
            .join(Character, Character.entity_id == Entity.id)
            .where(
                Entity.campaign_id == str(campaign_id),
                Entity.entity_type == "character",
                CharacterGoal.status == "active",
                CharacterGoal.is_secret.is_(False),
                Entity.id != (campaign.player_character_id or ""),
                Entity.id.in_(seen_ids),
                Character.current_location_id.is_not(None),
            )
            .order_by(CharacterGoal.priority.desc(), CharacterGoal.id)
            .limit(12)
        )
        for goal, entity, character in rows.all():
            items.append({
                "source": goal.description,
                "actor_id": entity.id,
                "actor_name": entity.canonical_name,
                "actor_location_id": character.current_location_id,
                "offscreen": character.current_location_id != current_place_id,
            })
        # Character cards already store short-term intentions. Use them even
        # when the richer CharacterGoal table has no rows (common for NPCs
        # introduced mid-game). Never invent an agenda from their job title.
        actor_rows = await self._session.execute(
            select(Entity, Character)
            .join(Character, Character.entity_id == Entity.id)
            .where(
                Entity.campaign_id == str(campaign_id),
                Entity.entity_type == "character",
                Entity.id != (campaign.player_character_id or ""),
                # Encountered actors, and people someone was sent to fetch (offscreen errand targets).
                or_(Entity.id.in_(seen_ids), func.json_extract(Entity.custom_fields, "$.sent_for").is_(True)),
                Character.current_location_id.is_not(None),
            )
            .order_by(Entity.canonical_name)
            .limit(25)
        )
        for entity, character in actor_rows.all():
            try:
                intentions = json.loads(character.current_intentions or "[]")
            except (ValueError, TypeError):
                intentions = []
            if not isinstance(intentions, list):
                continue
            for statement in intentions[:2]:
                if not isinstance(statement, str) or len(statement.strip()) < 8:
                    continue
                items.append({
                    "source": statement.strip(),
                    "actor_id": entity.id,
                    "actor_name": entity.canonical_name,
                    "actor_location_id": character.current_location_id,
                    "offscreen": character.current_location_id != current_place_id,
                })
        # Read active published authority, not derived Event projections which a replay may
        # rebuild. Undo deactivates the source turn and therefore reopens its agendas.
        closed = set()
        for raw in (await self._session.execute(select(func.json_extract(
            Turn.context_snapshot, "$.turn_authority.world_thread_closures",
        )).where(Turn.campaign_id == str(campaign_id), Turn.role == "assistant",
                 Turn.status == "active", Turn.context_snapshot.is_not(None)))).scalars():
            if not raw:
                continue
            for record in json.loads(raw):
                if record.get("thread_id"):
                    continue
                closed.add((record["source"].casefold().strip(), record.get("actor_id")))
        items = [item for item in items if item.get("te2_thread_id") or item.get("deadline_id")
                 or (item["source"].casefold().strip(), item["actor_id"]) not in closed]
        # Deduplicate identical legacy source+actor references without reordering.
        sources = list({
            item.get("te2_thread_id") or item.get("deadline_id") or (item["source"].casefold(), item["actor_id"]): item
            for item in items if item["source"].strip()
        }.values())[:self.MAX_THREAD_SOURCES]
        await self._offer_routes(campaign_id, [s for s in sources if not s.get("waiting_for_deadline_id")])
        return sources

    async def _offer_routes(self, campaign_id: UUID, sources: list[dict]) -> None:
        origins = {item["actor_location_id"] for item in sources if item["actor_location_id"]}
        if not origins:
            return
        meetings = {s["meeting_location_id"] for s in sources if s.get("meeting_location_id")
                    and s["meeting_location_id"] != s["actor_location_id"]}
        exits = (
            select(LocationExit.from_location_id, LocationExit.to_location_id, Entity.canonical_name)
            .join(Entity, Entity.id == LocationExit.to_location_id)
            .where(LocationExit.campaign_id == str(campaign_id),
                   LocationExit.active.is_(True), LocationExit.discovered.is_(True),
                   or_(LocationExit.access_rule.is_(None), LocationExit.access_rule == ""),
                   Entity.status == "active", Entity.campaign_id == str(campaign_id))
            .order_by(LocationExit.label, Entity.canonical_name, Entity.id)
        )
        if not meetings:
            exits = exits.where(LocationExit.from_location_id.in_(origins))
        routes = defaultdict(dict)
        incoming = defaultdict(set)
        for origin, destination, name in await self._session.execute(exits):
            if origin in origins:
                routes[origin][destination] = name
            if meetings:
                incoming[destination].add(origin)

        # One reverse traversal per meeting address, shared across NPCs. Never publish the map.
        distances = {goal: _distances_to(goal, incoming) for goal in meetings}
        for item in sources:
            if origin := item["actor_location_id"]:
                goal = item.get("meeting_location_id")
                distance = distances.get(goal, {})
                item["available_destinations"] = [
                    {"destination_location_id": dest, "name": name}
                    for dest, name in routes[origin].items()
                    if not goal or (origin in distance and distance.get(dest) == distance[origin] - 1)
                ]

    async def snapshot(
        self, campaign_id: UUID, scene_id: UUID | None, *, patience: int | None = None,
    ) -> dict:
        """``patience``: the master's quiet published turns before the world must act."""
        patience = patience or self.QUIET_TURNS_THRESHOLD
        schedule = await self.scheduled_deadlines(campaign_id) if scene_id else []
        threads = await self.threads(campaign_id, scene_id, schedule=schedule)
        if not threads:
            return {"sources": [], "pressure_due": False, "quiet_turns": 0,
                    "world_time_label": None, "automatic_deadline": None}
        for index, thread in enumerate(threads):
            thread["thread_id"] = f"thread_{index}"
        last_independent, last_kind = (await self._session.execute(
            select(Event.created_at, Event.event_type).where(
                Event.campaign_id == str(campaign_id),
                Event.event_type.like("world_initiative:%"),
            ).order_by(Event.created_at.desc()).limit(1)
        )).first() or (None, None)
        published = select(Turn.created_at).where(
            Turn.campaign_id == str(campaign_id),
            Turn.role == "assistant",
            Turn.status == "active",
        )
        if last_independent is not None:
            published = published.where(Turn.created_at > last_independent)
        quiet_turns = len((await self._session.execute(
            published.order_by(Turn.created_at.desc()).limit(patience)
        )).scalars().all())
        runtime = (
            await self._session.get(SceneRuntimeState, str(scene_id))
            if scene_id else None
        )
        phase = SceneStateService.normalize_day_part(
            runtime.world_time_label if runtime else None
        )
        due = next((item for item in schedule if phase and item["due_phase"] == phase), None)
        return {
            "sources": threads,
            "pressure_due": quiet_turns >= patience,
            "quiet_turns": quiet_turns,
            "last_world_move_kind": last_kind.removeprefix("world_initiative:") if last_kind else None,
            "world_time_label": phase,
            "automatic_deadline": due,
            "scheduled_deadlines": schedule,
        }

    async def deadline_already_triggered(
        self, campaign_id: UUID, source: str,
    ) -> bool:
        # Assistant-bound world events are retractable on /undo; a deadline is
        # one-shot while its outcome remains published.
        rows = (
            await self._session.execute(
                select(Event.description).where(
                    Event.campaign_id == str(campaign_id),
                    Event.event_type == "world_initiative:deadline",
                )
            )
        ).scalars().all()
        return any(text.startswith(source + "\n") for text in rows)
