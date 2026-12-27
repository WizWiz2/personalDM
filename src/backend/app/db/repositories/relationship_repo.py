from uuid import UUID

from sqlalchemy import select

from app.db.repositories.base import BaseRepository
from app.db.tables import ProposedChange, RelationshipAssertion
from app.models.relationship import (
    RelationshipCreate,
    RelationshipRead,
    RelationshipUpdate,
)


class RelationshipRepository(BaseRepository):
    @staticmethod
    def normalize(value: object) -> str:
        return " ".join(str(value or "").casefold().split())

    async def create(
        self,
        campaign_id: UUID,
        data: RelationshipCreate,
        *, assertion_id: UUID | None = None,
    ) -> RelationshipRead:
        db_relationship = RelationshipAssertion(
            campaign_id=str(campaign_id),
            subject_id=str(data.subject_id),
            object_id=str(data.object_id),
            relation_type=data.relation_type,
            description=data.description,
            reason=data.reason,
            intensity=data.intensity,
            source_turn_id=(str(data.source_turn_id) if data.source_turn_id else None),
            provenance=data.provenance,
            confidence=1.0,
            is_current=True,
            visibility=data.visibility,
        )
        if assertion_id is not None:
            db_relationship.id = str(assertion_id)
        self._session.add(db_relationship)
        await self._session.flush()
        return RelationshipRead.model_validate(db_relationship)

    async def get_by_id(
        self,
        assertion_id: UUID,
    ) -> RelationshipRead | None:
        result = await self._session.execute(
            select(RelationshipAssertion).where(
                RelationshipAssertion.id == str(assertion_id)
            )
        )
        db_relationship = result.scalar_one_or_none()
        if not db_relationship:
            return None
        return RelationshipRead.model_validate(db_relationship)

    async def get_for_character(
        self,
        subject_id: UUID,
        object_ids: list[UUID] | None = None,
        active_only: bool = True,
    ) -> list[RelationshipRead]:
        query = select(RelationshipAssertion).where(
            RelationshipAssertion.subject_id == str(subject_id)
        )
        if active_only:
            query = query.where(RelationshipAssertion.is_current == True)
        if object_ids:
            query = query.where(
                RelationshipAssertion.object_id.in_(
                    [str(object_id) for object_id in object_ids]
                )
            )
        result = await self._session.execute(query)
        return [RelationshipRead.model_validate(item) for item in result.scalars().all()]

    async def list_active(self, campaign_id: UUID) -> list[RelationshipRead]:
        result = await self._session.execute(
            select(RelationshipAssertion).where(
                RelationshipAssertion.campaign_id == str(campaign_id),
                RelationshipAssertion.is_current == True,
            )
        )
        return [RelationshipRead.model_validate(item) for item in result.scalars().all()]

    async def update(
        self,
        assertion_id: UUID,
        data: RelationshipUpdate,
    ) -> RelationshipRead | None:
        result = await self._session.execute(
            select(RelationshipAssertion).where(
                RelationshipAssertion.id == str(assertion_id)
            )
        )
        db_relationship = result.scalar_one_or_none()
        if not db_relationship:
            return None
        for key, value in data.model_dump(exclude_unset=True).items():
            if key == "superseded_by" and value is not None:
                setattr(db_relationship, key, str(value))
            else:
                setattr(db_relationship, key, value)
        await self._session.flush()
        return RelationshipRead.model_validate(db_relationship)

    async def supersede(
        self,
        assertion_id: UUID,
        new_data: RelationshipCreate,
    ) -> RelationshipRead:
        result = await self._session.execute(
            select(RelationshipAssertion).where(
                RelationshipAssertion.id == str(assertion_id)
            )
        )
        old_relationship = result.scalar_one_or_none()
        if not old_relationship:
            raise ValueError(f"Relationship assertion {assertion_id} not found")
        created_new = await self.create(UUID(old_relationship.campaign_id), new_data)
        old_relationship.is_current = False
        old_relationship.superseded_by = str(created_new.id)
        await self._session.flush()
        return created_new

    async def apply_change(
        self,
        campaign_id: UUID,
        data: RelationshipCreate,
        *,
        operation: str = "assert",
        assertion_id: UUID | None = None,
        target_id: UUID | None = None,
    ) -> RelationshipRead | None:
        operation = operation if operation in {"assert", "revise", "retract", "contradict"} else "assert"
        # A typed proposal owns one assertion. Distinct loans can have the
        # same endpoints and relation type. Only the selected ID can be ended.
        if assertion_id is not None or target_id is not None:
            if operation == "assert":
                return await self.create(campaign_id, data, assertion_id=assertion_id)
            target = await self.get_by_id(target_id) if target_id else None
            if not target or not target.is_current or (
                target.campaign_id, target.subject_id, target.object_id
            ) != (campaign_id, data.subject_id, data.object_id):
                return None
            replacement = None
            if operation != "retract":
                replacement = await self.create(campaign_id, data, assertion_id=assertion_id)
            await self.update(target.id, RelationshipUpdate(
                is_current=False, superseded_by=replacement.id if replacement else None,
            ))
            return replacement
        # Historical replay has no stable target. Restrict its old matching
        # semantics to legacy rows, never to proposal-backed assertions.
        row = RelationshipAssertion
        legacy = await self._session.scalars(
            select(row).where(
                row.campaign_id == str(campaign_id), row.is_current.is_(True),
                row.subject_id == str(data.subject_id), row.object_id == str(data.object_id),
                ~select(ProposedChange.id).where(ProposedChange.id == row.id).exists(),
            )
        )
        current = [
            RelationshipRead.model_validate(item) for item in legacy
            if self.normalize(item.relation_type) == self.normalize(data.relation_type)
        ]
        exact = [
            item
            for item in current
            if self.normalize(item.description) == self.normalize(data.description)
            and item.intensity == data.intensity
        ]

        if operation == "retract":
            for item in current:
                await self.update(item.id, RelationshipUpdate(is_current=False))
            return None
        if exact and operation == "assert":
            return exact[0]

        created = await self.create(campaign_id, data)
        if operation in {"revise", "contradict"} or current:
            for item in current:
                if item.id == created.id:
                    continue
                await self.update(
                    item.id,
                    RelationshipUpdate(is_current=False, superseded_by=created.id),
                )
        return created
