import math
import re
from collections import Counter
from uuid import UUID

from sqlalchemy import select

from app.db.memory_witness import record_witnesses
from app.db.repositories.base import BaseRepository
from app.db.tables import Belief
from app.models.belief import BeliefCreate, BeliefRead, BeliefUpdate


class BeliefRepository(BaseRepository):
    @staticmethod
    def normalize(value: object) -> str:
        return " ".join(str(value or "").casefold().split())

    async def create(self, data: BeliefCreate, *, belief_id: UUID | None = None) -> BeliefRead:
        db_belief = Belief(
            character_id=str(data.character_id),
            fact_id=str(data.fact_id) if data.fact_id else None,
            proposition=data.proposition,
            status=data.status,
            confidence=data.confidence,
            source_turn_id=(str(data.source_turn_id) if data.source_turn_id else None),
            source_character_id=(
                str(data.source_character_id) if data.source_character_id else None
            ),
            visibility=data.visibility,
            is_current=True,
        )
        if belief_id is not None:
            db_belief.id = str(belief_id)
        self._session.add(db_belief)
        await self._session.flush()
        await record_witnesses(self._session, db_belief.id, data.source_turn_id)
        return BeliefRead.model_validate(db_belief)

    async def get_by_id(self, belief_id: UUID) -> BeliefRead | None:
        result = await self._session.execute(
            select(Belief).where(Belief.id == str(belief_id))
        )
        db_belief = result.scalar_one_or_none()
        if not db_belief:
            return None
        return BeliefRead.model_validate(db_belief)

    async def get_for_character(
        self,
        character_id: UUID,
        active_only: bool = True,
    ) -> list[BeliefRead]:
        query = select(Belief).where(Belief.character_id == str(character_id))
        if active_only:
            query = query.where(Belief.is_current == True)
        result = await self._session.execute(query)
        return [BeliefRead.model_validate(item) for item in result.scalars().all()]

    async def recall_spoken(self, speaker_id: UUID, query: str, *, limit: int = 12) -> list[BeliefRead]:
        """Bounded lexical recall of a speaker's own sourced words, regardless of listener age.

        This retrieves evidence; it does not promote a claim into objective truth. Old promises
        quoted in the current question must compete by relevance rather than lose to recent chatter.
        """
        rows = (await self._session.execute(select(Belief).where(
            Belief.source_character_id == str(speaker_id), Belief.is_current.is_(True),
        ).order_by(Belief.updated_at.desc(), Belief.id))).scalars().all()
        unique = list({self.normalize(row.proposition): row for row in reversed(rows)}.values())
        terms = lambda text: set(re.findall(r"[\w]+", text.casefold().replace("ё", "е")))
        query_terms = terms(query)
        documents = {row.id: terms(row.proposition) for row in unique}
        frequencies = Counter(word for words in documents.values() for word in words)
        score = lambda row: sum(math.log(1 + len(unique) / frequencies[word])
                                for word in query_terms & documents[row.id])
        relevant = sorted(unique, key=lambda row: (score(row), row.updated_at, row.id), reverse=True)
        selected = [row for row in relevant if score(row) > 0][:limit // 2]
        selected_ids = {row.id for row in selected}
        recent = sorted(unique, key=lambda row: (row.updated_at, row.id), reverse=True)
        selected += [row for row in recent if row.id not in selected_ids][:limit - len(selected)]
        return [BeliefRead.model_validate(row) for row in selected]

    async def update(
        self,
        belief_id: UUID,
        data: BeliefUpdate,
    ) -> BeliefRead | None:
        result = await self._session.execute(
            select(Belief).where(Belief.id == str(belief_id))
        )
        db_belief = result.scalar_one_or_none()
        if not db_belief:
            return None
        update_data = data.model_dump(exclude_unset=True)
        for key, value in update_data.items():
            if key in {"fact_id", "source_character_id", "superseded_by"} and value is not None:
                setattr(db_belief, key, str(value))
            else:
                setattr(db_belief, key, value)
        await self._session.flush()
        return BeliefRead.model_validate(db_belief)

    async def supersede(
        self,
        belief_id: UUID,
        new_belief: BeliefCreate,
    ) -> BeliefRead:
        result = await self._session.execute(
            select(Belief).where(Belief.id == str(belief_id))
        )
        old_belief = result.scalar_one_or_none()
        if not old_belief:
            raise ValueError(f"Belief {belief_id} not found")
        created_new = await self.create(new_belief)
        old_belief.is_current = False
        old_belief.superseded_by = str(created_new.id)
        await self._session.flush()
        return created_new

    async def apply_change(
        self,
        data: BeliefCreate,
        *,
        operation: str = "assert",
        previous_proposition: str | None = None,
        belief_id: UUID | None = None,
    ) -> BeliefRead | None:
        """Deduplicate beliefs and preserve explicit corrections as versions."""
        # An accepted proposal may be delivered again after its projection was
        # superseded. Never recreate it or reuse its key for a second version.
        if belief_id is not None:
            persisted = await self.get_by_id(belief_id)
            if persisted is not None:
                return persisted
        operation = operation if operation in {"assert", "revise", "retract", "contradict"} else "assert"
        current = await self.get_for_character(data.character_id)
        proposition_key = self.normalize(data.proposition)
        exact = [
            belief
            for belief in current
            if self.normalize(belief.proposition) == proposition_key
            and belief.fact_id == data.fact_id
            and belief.source_character_id == data.source_character_id
        ]
        previous_key = self.normalize(previous_proposition)

        if operation == "retract":
            targets = exact
            if previous_key:
                targets = [
                    belief
                    for belief in current
                    if self.normalize(belief.proposition) == previous_key
                ]
            elif data.fact_id:
                targets = [belief for belief in current if belief.fact_id == data.fact_id]
            for belief in targets:
                await self.update(belief.id, BeliefUpdate(is_current=False))
            return None

        if exact and operation == "assert":
            return exact[0]

        created = await self.create(data, belief_id=belief_id)
        targets: list[BeliefRead] = []
        if operation in {"revise", "contradict"}:
            if previous_key:
                targets = [
                    belief
                    for belief in current
                    if self.normalize(belief.proposition) == previous_key
                ]
            elif data.fact_id:
                targets = [belief for belief in current if belief.fact_id == data.fact_id]

        for belief in targets:
            if belief.id == created.id:
                continue
            await self.update(
                belief.id,
                BeliefUpdate(is_current=False, superseded_by=created.id),
            )
        return created
