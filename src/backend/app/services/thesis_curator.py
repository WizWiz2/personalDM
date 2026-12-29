import json
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.fact_types import predicate_label
from app.config import settings
from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.event_repo import EventRepository
from app.db.repositories.fact_repo import FactRepository
from app.db.repositories.provider_config_repo import ProviderConfigRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Scene, SceneThesis, Turn
from app.models.scene_thesis import SceneThesisCreate, SceneThesisUpdate
from app.models.turn import ChatMessage
from app.providers.llm_provider import LLMProvider, LLMProviderError
from app.services import campaign_write_barrier
from app.services.memory_operations import MemoryOperationsService
from app.services.role_model_router import ModelRole, RoleModelRouter


# Facts (canon) and agendas (tension, unresolved_beat) are typed by the outcome into TE2; the curator
# keeps only notes nothing typed owns yet.
CuratorThesisType = Literal["intention", "relationship_dynamic", "secret", "visual_state", "music_mood"]


class DesiredThesis(BaseModel):
    thesis_type: CuratorThesisType
    text: str = Field(min_length=3, max_length=800)
    priority: int = Field(default=0, ge=-10, le=10)
    visibility: str = "dm"
    related_entity_ids: list[UUID] = Field(default_factory=list)
    existing_thesis_id: UUID | None = None
    semantic_key: str | None = Field(default=None, max_length=160)


class CuratorResponse(BaseModel):
    desired_active: list[DesiredThesis] = Field(default_factory=list, max_length=12)
    resolve_thesis_ids: list[UUID] = Field(default_factory=list, max_length=12)


@dataclass
class ThesisReconcileResult:
    created: int = 0
    superseded: int = 0
    resolved: int = 0
    kept: int = 0
    pinned_conflicts: int = 0
    duplicate_scopes: int = 0


class ThesisCurator:
    """Maintain coherent scene working memory without treating omission as resolution."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._scene_repo = SceneRepository(session)
        self._entity_repo = EntityRepository(session)
        self._fact_repo = FactRepository(session)
        self._event_repo = EventRepository(session)
        self._turn_repo = TurnRepository(session)
        self._config_repo = ProviderConfigRepository(session)
        self._model_router = RoleModelRouter(self._config_repo)
        self._llm_provider = LLMProvider()

    @staticmethod
    def _supports_lifecycle(session) -> bool:
        return all(
            callable(getattr(session, name, None))
            for name in ("execute", "flush", "get", "add")
        )

    @staticmethod
    def scope_key(thesis_type: str, related_entity_ids: list[UUID]) -> str:
        entity_scope = ",".join(sorted(str(value) for value in related_entity_ids))
        return f"{thesis_type}:{entity_scope or 'scene'}"

    async def _lifecycle_thesis(self, thesis):
        """Use the ORM row for lifecycle FKs; repository DTO ids are UUID objects."""
        if not self._supports_lifecycle(self._session):
            return None
        return await self._session.get(SceneThesis, str(thesis.id))

    async def _existing_semantic_key(self, thesis) -> str | None:
        """Return the stored label of a thesis without creating a profile.

        The key is a display label for the curator, never an identity: theses
        are matched only by id.
        """
        db_thesis = await self._lifecycle_thesis(thesis)
        if db_thesis is None:
            return None
        from app.db.thesis_lifecycle_table import ThesisLifecycleProfile

        profile = await self._session.get(ThesisLifecycleProfile, db_thesis.id)
        return profile.semantic_key if profile else None

    async def _reinforce_profile(
        self,
        thesis,
        source_turn_id: UUID,
        semantic_key: str | None,
    ) -> None:
        db_thesis = await self._lifecycle_thesis(thesis)
        if db_thesis is None:
            return
        await MemoryOperationsService(self._session).ensure_thesis_profile(
            db_thesis,
            reinforced_turn_id=source_turn_id,
            semantic_key=semantic_key,
        )

    async def _mark_profile_closed(self, thesis, reason: str) -> None:
        db_thesis = await self._lifecycle_thesis(thesis)
        if db_thesis is None:
            return
        profile = await MemoryOperationsService(self._session).ensure_thesis_profile(db_thesis)
        profile.closure_reason = reason
        await self._session.flush()

    async def _recent_scene_window(
        self,
        campaign_id: UUID,
        scene_id: UUID,
        user_content: str,
        assistant_content: str,
        entity_names: dict[str, str],
    ) -> list[str]:
        pair_count = max(2, int(settings.CURATOR_INTERVAL_TURNS))
        history = await self._turn_repo.get_history(
            campaign_id,
            limit=max(12, pair_count * 4),
            active_only=True,
            channel="narrative",
        )
        relevant = [
            turn
            for turn in history
            if turn.scene_id == scene_id and turn.role in {"user", "assistant"}
        ][-(pair_count * 2) :]
        lines: list[str] = []
        for turn in relevant:
            if turn.role == "user":
                label = "ИГРОК"
            elif turn.acting_character_id:
                label = entity_names.get(str(turn.acting_character_id), "NPC")
            else:
                label = "ДМ"
            lines.append(f"{label}: {turn.content}")

        current_result = f"ДМ: {assistant_content}"
        if not lines or lines[-1] != current_result:
            lines.extend([f"ИГРОК: {user_content}", current_result])
        return lines[-(pair_count * 2) :]

    async def curate_after_turn(
        self,
        campaign_id: UUID,
        scene_id: UUID | None,
        source_turn_id: UUID,
        user_content: str,
        assistant_content: str,
        *,
        serialize_writes: bool = False,
    ) -> ThesisReconcileResult | None:
        if not scene_id or not assistant_content.strip():
            return None

        selection = await self._model_router.resolve(campaign_id, ModelRole.CURATOR)
        if selection is None:
            return None

        scene = await self._scene_repo.get_by_id(scene_id)
        if not scene or scene.status != "active":
            return None

        if self._supports_lifecycle(self._session):
            await MemoryOperationsService(self._session).expire_scene_theses(campaign_id, scene_id)
        active = await self._scene_repo.list_theses_by_scene(scene_id, active_only=True)
        entity_names: dict[str, str] = {}
        for entity_id in scene.participants:
            entity = await self._entity_repo.get_by_id(entity_id)
            if entity:
                entity_names[str(entity.id)] = entity.canonical_name

        current_lines = []
        for thesis in active:
            names = [
                entity_names.get(str(value), str(value))
                for value in thesis.related_entity_ids
            ]
            semantic_key = await self._existing_semantic_key(thesis)
            current_lines.append(
                json.dumps(
                    {
                        "id": str(thesis.id),
                        "scope": self.scope_key(
                            thesis.thesis_type,
                            thesis.related_entity_ids,
                        ),
                        "semantic_key": semantic_key,
                        "type": thesis.thesis_type,
                        "text": thesis.text,
                        "priority": thesis.priority,
                        "visibility": thesis.visibility,
                        "related_entities": names,
                        "related_entity_ids": [
                            str(value) for value in thesis.related_entity_ids
                        ],
                        "pinned": thesis.pinned,
                    },
                    ensure_ascii=False,
                )
            )

        facts = await self._fact_repo.list_active(campaign_id, scene_id=scene_id)
        fact_lines = [
            f"- {fact.subject} | {predicate_label(fact.predicate)} | {fact.object_value or 'null'} "
            f"[{fact.truth_status}; {fact.scope}]"
            for fact in facts[-24:]
        ]
        events = await self._event_repo.list_by_campaign(campaign_id, limit=12)
        event_lines = [
            f"- {event.event_type}: {event.description}"
            for event in events
        ]
        recent_lines = await self._recent_scene_window(
            campaign_id,
            scene_id,
            user_content,
            assistant_content,
            entity_names,
        )

        entity_lines = [
            f"- {name}: {entity_id}" for entity_id, name in entity_names.items()
        ]
        prompt = f"""Ты куратор живых тезисов сцены настольной RPG.
Верни только изменения рабочей памяти, которые действительно подтверждены данным окном ходов.
Все тексты тезисов пиши только на русском языке.

Тезис — краткоживущая рабочая память ДМа. Это не биография, не инвентарь,
не вечный канон и не пересказ старой истории.

КРИТИЧЕСКАЯ СЕМАНТИКА:
- Тезис определяется только своим id. Чтобы изменить существующий тезис, укажи его existing_thesis_id;
  без existing_thesis_id создаётся новый тезис. semantic_key — только короткая подпись.
- Сюжетные нити, напряжение и канон ведёт движок мира, не куратор.
- desired_active содержит только новые, изменившиеся или явно подтверждённые этим окном тезисы.
- ПРОПУСК существующего тезиса НЕ означает, что он завершён: он останется жить до TTL.
- resolve_thesis_ids содержит только ID тезисов, которые окно ходов ЯВНО завершило или опровергло.
- Никогда не resolve pinned тезис.
- Не закрывай сюжетную нить только потому, что последние реплики были о другом.
- Попытка игрока не становится правдой без подтверждения ДМа.
- Structured facts/events ниже приоритетнее пересказа модели и являются источником истины.
- Используй только перечисленные UUID персонажей.
- Не записывай запланированное событие как уже случившееся.
- Обычно одновременно может жить 4-10 тезисов, но не заполняй квоту искусственно.

Допустимые thesis_type:
intention, relationship_dynamic, secret, visual_state, music_mood

Сцена: {scene.title}
{scene.location_description or ''}
Настроение: {scene.mood or ''}; напряжение: {scene.tension or ''}

Участники:
{chr(10).join(entity_lines) or '- нет'}

Текущие тезисы:
{chr(10).join(current_lines) or '- нет'}

Актуальные structured facts:
{chr(10).join(fact_lines) or '- нет'}

Недавние structured events:
{chr(10).join(event_lines) or '- нет'}

Окно ходов с прошлого запуска Curator:
{chr(10).join(recent_lines) or '- нет'}

Верни только JSON:
{{
  "desired_active":[
    {{"thesis_type":"intention","text":"...","priority":5,"visibility":"dm","related_entity_ids":[],"existing_thesis_id":null,"semantic_key":"короткий стабильный ключ"}}
  ],
  "resolve_thesis_ids":[]
}}
"""

        response_data = await self._model_router.generate_json(
            self._llm_provider,
            selection,
            [ChatMessage(role="system", content=prompt)],
            max_tokens=1100,
            temperature=0.1,
            response_model=CuratorResponse,
        )

        envelope = self._validate_envelope(
            response_data,
            set(entity_names),
            {str(thesis.id) for thesis in active},
        )
        if envelope is None:
            raise LLMProviderError("Thesis Curator returned invalid structured output")
        # Identity-only resolution: the curator names the ids it saw closed.
        # No text overlap decides whether a thesis ended.
        resolutions: set[UUID] = {
            UUID(str(value)) for value in envelope.resolve_thesis_ids
        }

        if not serialize_writes:
            return await self.reconcile(
                scene_id, source_turn_id, envelope.desired_active,
                resolve_thesis_ids=resolutions,
            )

        # Everything above is read/inference. Drop the snapshot before the
        # short write transaction; never keep a SQLite writer open across LLM.
        await self._session.rollback()
        async with campaign_write_barrier.for_campaign(campaign_id):
            source = await self._session.get(Turn, str(source_turn_id))
            parent = (
                await self._session.get(Turn, source.parent_turn_id)
                if source and source.parent_turn_id else None
            )
            current_scene = await self._session.get(Scene, str(scene_id))
            if (
                not source or source.status != "active"
                or not parent or parent.status != "active"
                or not current_scene or current_scene.status != "active"
            ):
                await self._session.rollback()
                return None
            result = await self.reconcile(
                scene_id, source_turn_id, envelope.desired_active,
                resolve_thesis_ids=resolutions,
            )
            await self._session.commit()
            return result

    @staticmethod
    def _validate_envelope(
        data: dict,
        allowed_entity_ids: set[str],
        active_thesis_ids: set[str] | None = None,
    ) -> CuratorResponse | None:
        try:
            parsed = CuratorResponse.model_validate(data)
        except (ValidationError, TypeError):
            return None

        desired = []
        for thesis in parsed.desired_active:
            if thesis.visibility not in {"dm", "public", "character_only"}:
                continue
            if any(
                str(entity_id) not in allowed_entity_ids
                for entity_id in thesis.related_entity_ids
            ):
                continue
            desired.append(thesis)

        allowed_theses = active_thesis_ids or set()
        resolve_ids = [
            thesis_id
            for thesis_id in parsed.resolve_thesis_ids
            if not allowed_theses or str(thesis_id) in allowed_theses
        ]
        return CuratorResponse(
            desired_active=desired,
            resolve_thesis_ids=resolve_ids,
        )

    @classmethod
    def _validate_response(
        cls,
        data: dict,
        allowed_entity_ids: set[str],
    ) -> list[DesiredThesis] | None:
        envelope = cls._validate_envelope(data, allowed_entity_ids)
        return envelope.desired_active if envelope is not None else None

    @classmethod
    def _parse_response(
        cls,
        text: str,
        allowed_entity_ids: set[str],
    ) -> list[DesiredThesis] | None:
        clean = text.strip()
        if clean.startswith("```"):
            lines = clean.splitlines()
            clean = "\n".join(lines[1:-1]).strip()
        try:
            data = json.loads(clean)
        except (json.JSONDecodeError, TypeError):
            return None
        return cls._validate_response(data, allowed_entity_ids)

    async def reconcile(
        self,
        scene_id: UUID,
        source_turn_id: UUID,
        desired: list[DesiredThesis],
        *,
        resolve_thesis_ids: set[UUID] | None = None,
    ) -> ThesisReconcileResult:
        """Apply the curator's desired set by thesis id only.

        - ``existing_thesis_id`` naming an active thesis updates that thesis;
          any other item creates a new thesis.
        - Only ``resolve_thesis_ids`` closes a thesis; omission keeps it alive
          until its lifecycle TTL.
        - Pinned theses never change.
        """
        result = ThesisReconcileResult()
        active = await self._scene_repo.list_theses_by_scene(scene_id, active_only=True)
        active_by_id = {thesis.id: thesis for thesis in active}
        resolve_ids = set(resolve_thesis_ids or set())

        for old in active:
            if old.id in resolve_ids and not old.pinned:
                await self._scene_repo.update_thesis(
                    old.id,
                    SceneThesisUpdate(status="resolved"),
                )
                await self._mark_profile_closed(old, "curator_explicit_resolution")
                result.resolved += 1

        touched: set[UUID] = set()
        for new in sorted(desired, key=lambda value: value.priority, reverse=True):
            old = active_by_id.get(new.existing_thesis_id) if new.existing_thesis_id else None
            if old is not None and (old.id in resolve_ids and not old.pinned):
                continue
            if old is not None:
                if old.id in touched:
                    result.duplicate_scopes += 1
                    continue
                touched.add(old.id)
                if old.pinned:
                    if old.text.strip() != new.text.strip():
                        result.pinned_conflicts += 1
                    else:
                        result.kept += 1
                    continue
                if old.text.strip() == new.text.strip() and str(getattr(old.thesis_type, "value", old.thesis_type)) == new.thesis_type:
                    changes = {}
                    if old.priority != new.priority:
                        changes["priority"] = new.priority
                    if old.visibility != new.visibility:
                        changes["visibility"] = new.visibility
                    if changes:
                        updated = await self._scene_repo.update_thesis(
                            old.id,
                            SceneThesisUpdate(**changes),
                        )
                        if updated is not None:
                            old = updated
                    await self._reinforce_profile(old, source_turn_id, new.semantic_key)
                    result.kept += 1
                    continue
                await self._scene_repo.update_thesis(
                    old.id,
                    SceneThesisUpdate(status="superseded"),
                )
                await self._mark_profile_closed(old, "curator_update")
                result.superseded += 1
            else:
                result.created += 1
            created = await self._scene_repo.create_thesis(
                scene_id,
                SceneThesisCreate(
                    thesis_type=new.thesis_type,
                    text=new.text,
                    priority=new.priority,
                    visibility=new.visibility,
                    related_entity_ids=new.related_entity_ids,
                ),
                source_turn_id=source_turn_id,
            )
            await self._reinforce_profile(created, source_turn_id, new.semantic_key)

        result.kept += sum(
            1 for thesis in active
            if thesis.id not in touched and (thesis.id not in resolve_ids or thesis.pinned)
        )
        await self._session.flush()
        return result
