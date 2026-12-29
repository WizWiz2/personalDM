import json
from collections import defaultdict
from uuid import UUID

from sqlalchemy import or_, select

from app.db.repositories.base import BaseRepository
from app.db.tables import Event, EventParticipant, Turn
from app.db.truth_engine_table import TruthEventRecord
from app.models.event import EventCreate, EventRead


class EventRepository(BaseRepository):
    async def create(
        self,
        campaign_id: UUID,
        data: EventCreate,
        source_turns: list[UUID] | None = None,
        *, event_id: UUID | None = None,
    ) -> EventRead:
        effective_sources = source_turns if source_turns is not None else data.source_turns
        db_event = Event(
            campaign_id=str(campaign_id),
            event_type=data.event_type,
            description=data.description,
            world_time=data.world_time,
            location_id=str(data.location_id) if data.location_id else None,
            importance=data.importance,
            source_turns=json.dumps([str(turn_id) for turn_id in effective_sources]),
        )
        if event_id is not None:
            db_event.id = str(event_id)
        self._session.add(db_event)
        await self._session.flush()

        for participant_id in data.participant_ids:
            self._session.add(
                EventParticipant(
                    event_id=db_event.id,
                    entity_id=str(participant_id),
                )
            )
        await self._session.flush()
        return await self.get_by_id(UUID(db_event.id))

    async def get_by_id(self, event_id: UUID) -> EventRead | None:
        result = await self._session.execute(
            select(Event).where(Event.id == str(event_id))
        )
        db_event = result.scalar_one_or_none()
        if not db_event:
            return None
        truth_record = await self._session.get(TruthEventRecord, str(event_id))

        participants_result = await self._session.execute(
            select(EventParticipant.entity_id).where(
                EventParticipant.event_id == str(event_id)
            )
        )
        participant_ids = [
            UUID(participant_id)
            for participant_id in participants_result.scalars().all()
        ]

        source_turns = self._sources(db_event)
        status = truth_record.status if truth_record else "active"
        if status == "active":
            statuses = await self._source_statuses(db_event.campaign_id, {str(t) for t in source_turns})
            status = self._status(source_turns, statuses)
        return self._read(db_event, source_turns, participant_ids, status)

    @staticmethod
    def _sources(row: Event) -> list[UUID]:
        try:
            return [UUID(ref) for ref in json.loads(row.source_turns or "[]")]
        except (ValueError, TypeError, AttributeError):
            return []

    async def _source_statuses(self, campaign: str, ids: set[str]) -> dict[str, str]:
        refs = list(ids)
        statuses = {}
        for start in range(0, len(refs), 500):
            statuses.update((await self._session.execute(
                select(Turn.id, Turn.status).where(
                    Turn.campaign_id == campaign, Turn.id.in_(refs[start:start + 500]))
            )).all())
        return statuses

    @staticmethod
    def _status(sources: list[UUID], statuses: dict[str, str]) -> str:
        known = {statuses[str(ref)] for ref in sources if str(ref) in statuses}
        if "undone" in known:
            return "undone"
        return "inactive" if known - {"active"} else "active"

    @staticmethod
    def _read(db_event: Event, source_turns: list[UUID], participant_ids: list[UUID], status: str) -> EventRead:
        return EventRead(
            id=UUID(db_event.id),
            campaign_id=UUID(db_event.campaign_id),
            # Public API keeps the legacy movement type; provenance remains
            # explicit in the persisted event for safe independent GM undo.
            event_type="movement" if db_event.event_type == "gm_movement" else db_event.event_type,
            status=status,
            description=db_event.description,
            world_time=db_event.world_time,
            location_id=(UUID(db_event.location_id) if db_event.location_id else None),
            importance=db_event.importance,
            source_turns=source_turns,
            participant_ids=participant_ids,
            created_at=db_event.created_at,
        )

    async def list_by_campaign(
        self,
        campaign_id: UUID,
        importance: str | None = None,
        *, limit: int | None = None,
    ) -> list[EventRead]:
        query = select(Event).outerjoin(
            TruthEventRecord, TruthEventRecord.event_id == Event.id,
        ).where(
            Event.campaign_id == str(campaign_id),
            or_(TruthEventRecord.event_id.is_(None), TruthEventRecord.status == "active"),
        )
        if importance:
            query = query.where(Event.importance == importance)
        if limit is not None and limit <= 0:
            return []
        # A SQL LIMIT alone can hide older active events behind undone source turns.
        # Batch provenance checks, then load participants only for the visible rows.
        size = 128 if limit is None else min(128, max(32, limit))
        query = query.order_by(Event.created_at.desc(), Event.id.desc())
        rows = await self._session.stream_scalars(query.execution_options(yield_per=size))
        events = []
        try:
            async for batch in rows.partitions(size):
                sources = {row.id: self._sources(row) for row in batch}
                statuses = await self._source_statuses(
                    str(campaign_id), {str(ref) for refs in sources.values() for ref in refs},
                )
                active = [row for row in batch if self._status(sources[row.id], statuses) == "active"]
                if limit is not None:
                    active = active[:limit - len(events)]
                if not active:
                    continue
                participants = defaultdict(list)
                for key, entity in await self._session.execute(
                    select(EventParticipant.event_id, EventParticipant.entity_id)
                    .where(EventParticipant.event_id.in_([row.id for row in active]))
                ):
                    participants[key].append(UUID(entity))
                events.extend(self._read(row, sources[row.id], participants[row.id], "active") for row in active)
                if limit is not None and len(events) >= limit:
                    break
        finally:
            await rows.close()
        return events
