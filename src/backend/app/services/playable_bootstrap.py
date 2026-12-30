from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.campaign_setup_repo import CampaignSetupRepository
from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.location_repo import LocationRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.tables import Entity, Item
from app.models.character import CharacterCreate
from app.models.entity import EntityCreate, EntityType
from app.models.location import LocationCreate
from app.models.scene_state import LocationExitCreate, SceneStateRead, SceneStateUpdate
from app.models.session_zero_interview import SessionZeroStarterItem, SessionZeroStarterNPC, SessionZeroWorldDraft
from app.services.starter_item_custody import freeze_opening_world
from app.services.entity_identity import identity_key
from app.services.scene_state_service import SceneStateService


@dataclass(frozen=True)
class PlayableBootstrapResult:
    state: SceneStateRead
    created_npc_id: UUID | None = None
    created_object_id: UUID | None = None
    created_exit_location_id: UUID | None = None


class PlayableBootstrapService:
    """Materialize typed opening presence and routes; never infer them from prose.

    Manual and legacy records retain their existing cast and graph. Unknown presence
    or topology cannot authorize a new person or exit. A neutral inspectable detail
    supplies an affordance when the scene has no objects.
    """

    SOURCE = "session_zero_playable_bootstrap"
    STRUCTURED_SOURCE = "session_zero_structured_presence"
    INTERVIEW_STATE_KEY = "session_zero_interview"
    def __init__(self, session: AsyncSession):
        self._session = session
        self._setups = CampaignSetupRepository(session)
        self._entities = EntityRepository(session)
        self._locations = LocationRepository(session)
        self._scenes = SceneRepository(session)
        self._state = SceneStateService(session)

    async def ensure(
        self,
        campaign_id: UUID,
        scene_id: UUID,
        *,
        player_character_id: UUID,
        starting_location_id: UUID,
        starting_situation: str,
        tone: str | None = None,
        starter_npc_ids: list[UUID] | None = None,
    ) -> PlayableBootstrapResult:
        situation = self._clean(starting_situation)
        if not situation:
            raise ValueError("Playable bootstrap requires a concrete starting situation")

        await self._state.update(
            campaign_id,
            scene_id,
            SceneStateUpdate(
                world_time_label="Начало приключения",
                world_time_order=0,
                scene_goal=situation,
            ),
        )

        state = await self._state.require_valid(campaign_id, scene_id)
        if player_character_id not in state.participant_ids:
            raise ValueError("Playable bootstrap requires the player in the starting scene")
        if state.location_id != starting_location_id:
            raise ValueError("Playable bootstrap starting location differs from active scene")

        starting_location = await self._locations.get_by_id(starting_location_id)
        if starting_location is None:
            raise ValueError("Starting location disappeared during playable bootstrap")

        created_npc_id = None
        created_object_id = None
        created_exit_location_id = None

        contract_confirmed, starter_npcs = await self._structured_starter_presence(campaign_id)
        keeper_ids: dict[int, UUID] = {}
        if starter_npc_ids is not None:
            if contract_confirmed:
                raise ValueError("The interview already confirmed the starting cast")
            if player_character_id in starter_npc_ids or len(set(starter_npc_ids)) != len(starter_npc_ids):
                raise ValueError("Starting NPCs must be distinct from each other and the player")
            for npc_id in starter_npc_ids:
                npc = await self._entities.get_by_id(npc_id)
                if not npc or npc.campaign_id != campaign_id or npc.status != "active":
                    raise ValueError("Starting NPC must be active in this campaign")
                await self._scenes.add_participant(scene_id, npc_id, allow_movement=False)
        elif contract_confirmed:
            claimed_starter_ids: set[UUID] = {player_character_id}
            for slot, spec in enumerate(starter_npcs):
                if not spec.present_at_start:
                    continue
                character, created = await self._ensure_structured_contact(
                    campaign_id,
                    scene_id,
                    starting_location_id,
                    spec,
                    situation,
                    tone,
                    claimed_starter_ids,
                )
                claimed_starter_ids.add(character.id)
                keeper_ids[slot] = character.id
                if created and created_npc_id is None:
                    created_npc_id = character.id
        # Only explicitly agreed plot props become physical items.
        # Their identity/position is established in Session Zero, not inferred
        # by the narrator from the opening prose or the player's later wishes.
        opening = await self._item_contract(campaign_id, starter_npcs, contract_confirmed)
        for slot, spec in enumerate(opening.starter_items):
            if not spec.present_at_start:
                continue
            origin = starting_location_id
            if spec.location_at is not None:
                origin = uuid5(campaign_id, f"session-zero:location:{spec.location_at}")
                if await self._locations.get_by_id(origin) is None:
                    await self._locations.create(campaign_id, LocationCreate(
                        canonical_name=opening.starter_locations[spec.location_at],
                        custom_fields={"source": self.STRUCTURED_SOURCE}), entity_id=origin)
            new_id = await self._ensure_structured_item(
                campaign_id, origin, player_character_id, spec,
                item_id=uuid5(campaign_id, f"session-zero:item:{slot}"),
                keeper_id=keeper_ids[spec.keeper_at] if spec.keeper_at is not None else None,
            )
            if new_id is not None and created_object_id is None:
                created_object_id = new_id

        state = await self._state.require_valid(campaign_id, scene_id)
        should_create_exit = (
            not state.available_exits
            and await self._structured_exit_allowed(campaign_id)
        )
        if should_create_exit:
            destination = await self._create_fallback_destination(
                campaign_id,
                starting_location_id,
                situation,
                tone,
            )
            await self._state.create_exit(
                campaign_id,
                starting_location_id,
                LocationExitCreate(
                    to_location_id=destination.id,
                    label="наружу",
                    travel_time="несколько минут",
                    discovered=True,
                    active=True,
                    bidirectional=True,
                    reverse_label="обратно",
                ),
            )
            created_exit_location_id = destination.id

        final = await self._state.require_valid(campaign_id, scene_id)
        if not final.scene_goal:
            raise ValueError("Session Zero produced no structured starting hook")

        return PlayableBootstrapResult(
            state=final,
            created_npc_id=created_npc_id,
            created_object_id=created_object_id,
            created_exit_location_id=created_exit_location_id,
        )

    async def _structured_starter_presence(
        self,
        campaign_id: UUID,
    ) -> tuple[bool, list[SessionZeroStarterNPC]]:
        row = await self._setups.get(campaign_id)
        if row is None:
            return False, []
        custom = self._setups.decode_dict(row.custom_fields)
        raw_state = custom.get(self.INTERVIEW_STATE_KEY)
        if not isinstance(raw_state, dict):
            return False, []
        draft = raw_state.get("draft")
        world = draft.get("world") if isinstance(draft, dict) else None
        if not isinstance(world, dict) or not bool(world.get("starter_presence_confirmed")):
            return False, []
        raw_npcs = world.get("starter_npcs", [])
        if not isinstance(raw_npcs, list):
            raise TypeError("Structured starter NPC contract is malformed")
        parsed: list[SessionZeroStarterNPC] = []
        for raw in raw_npcs[:6]:
            try:
                spec = SessionZeroStarterNPC.model_validate(raw)
            except ValueError as exc:
                raise ValueError("Structured starter NPC contract is malformed") from exc
            parsed.append(spec)
        return True, parsed

    async def _item_contract(
        self, campaign_id: UUID, npcs: list[SessionZeroStarterNPC], confirmed: bool,
    ) -> SessionZeroWorldDraft:
        row = await self._setups.get(campaign_id)
        custom = self._setups.decode_dict(row.custom_fields) if row is not None else {}
        return freeze_opening_world(SessionZeroWorldDraft.model_validate({
            key: custom[key] for key in ("starter_items", "starter_locations", "scheduled_deadlines")
            if key in custom
        } | {"starter_npcs": npcs, "starter_presence_confirmed": confirmed}))

    async def _ensure_structured_item(
        self,
        campaign_id: UUID,
        location_id: UUID,
        player_character_id: UUID,
        spec: SessionZeroStarterItem,
        *,
        item_id: UUID | None = None,
        keeper_id: UUID | None = None,
    ) -> UUID | None:
        # Retries must neither steal nor respawn an item. Display names are not IDs.
        if item_id is not None and await self._entities.get_by_id(item_id) is not None:
            return None
        owner_id = player_character_id if spec.held_by_player else None
        if spec.keeper_at is not None:
            if keeper_id is None or keeper_id == player_character_id:
                raise ValueError("Typed starter keeper must be bound to a non-player character ID")
            holder = await self._entities.get_character(keeper_id)
            if holder is None or holder.campaign_id != campaign_id or holder.current_location_id != location_id:
                raise ValueError("Starter item holder must be physically present")
            owner_id = keeper_id
        elif spec.held_by_npc:
            # Imported pre-slot draft; no migration from a name into a slot.
            holders = [
                person for person in await self._entities.list_by_campaign(
                    campaign_id, entity_type="character",
                )
                if identity_key(person.canonical_name) == identity_key(spec.held_by_npc)
            ]
            if len(holders) != 1:
                raise ValueError("Starter item holder must identify exactly one starter NPC")
            holder = await self._entities.get_character(holders[0].id)
            if holder is None or holder.current_location_id != location_id:
                raise ValueError("Starter item holder must be physically present")
            owner_id = holder.id
        entity = await self._entities.create(
            campaign_id,
            EntityCreate(
                entity_type=EntityType.ITEM,
                canonical_name=spec.canonical_name,
                description=spec.description,
                custom_fields={
                    "source": "session_zero_structured_items",
                    **({"dispatch_deadline": str(uuid5(campaign_id, f"session-zero:deadline:{spec.dispatch_at}")),
                        "dispatch_origin": str(location_id),
                        "dispatch_keeper": str(owner_id) if owner_id else None}
                       if spec.dispatch_at is not None and not spec.held_by_player else {}),
                    "initial_placement": spec.initial_placement,
                },
            ),
            entity_id=item_id,
        )
        self._session.add(
            Item(
                entity_id=str(entity.id),
                item_type="plot_clue",
                physical_properties=spec.description,
                current_owner_id=str(owner_id) if owner_id else None,
                current_location_id=None if owner_id else str(location_id),
                placement_detail=spec.initial_placement if not spec.held_by_player else None,
                is_unique=True, quantity=spec.quantity,
            )
        )
        await self._session.flush()
        return entity.id

    async def _ensure_structured_contact(
        self,
        campaign_id: UUID,
        scene_id: UUID,
        location_id: UUID,
        spec: SessionZeroStarterNPC,
        situation: str,
        tone: str | None,
        claimed_starter_ids: set[UUID] | None = None,
    ):
        preferred = self._starter_name(spec)
        claimed = claimed_starter_ids or set()
        explicit_name = bool(self._clean(spec.name))
        state = await self._state.require_valid(campaign_id, scene_id)
        if explicit_name:
            for participant_id in state.participant_ids:
                if participant_id in claimed:
                    continue
                participant = await self._entities.get_character(participant_id)
                if participant and participant.canonical_name.casefold() == preferred.casefold():
                    return participant, False
        else:
            # A shared role is not an identity. Two starter records stay two people.
            # Reuse only the same structured record on a later bootstrap, never the role label.
            role = self._clean(spec.role)
            description = self._clean(spec.description)
            for participant_id in state.participant_ids:
                if participant_id in claimed:
                    continue
                participant = await self._entities.get_character(participant_id)
                if participant is None:
                    continue
                fields = participant.custom_fields or {}
                if fields.get('source') != self.STRUCTURED_SOURCE:
                    continue
                if self._clean(fields.get('role')) != role:
                    continue
                if self._clean(participant.description) != description:
                    continue
                return participant, False

        # A personal name can reuse the character already at this location. A role label cannot:
        # two starter records with the same role are two people.
        if explicit_name:
            for entity in await self._entities.list_by_campaign(campaign_id):
                if entity.id in claimed:
                    continue
                if entity.entity_type != EntityType.CHARACTER.value:
                    continue
                if entity.canonical_name.casefold() != preferred.casefold():
                    continue
                character = await self._entities.get_character(entity.id)
                if character and character.current_location_id == location_id:
                    await self._scenes.add_participant(
                        scene_id,
                        character.id,
                        allow_movement=False,
                    )
                    return character, False

        name = await self._unique_name(campaign_id, EntityType.CHARACTER.value, preferred)
        role = self._clean(spec.role)
        reason = self._clean(spec.reason) or situation
        character = await self._entities.create_character(
            campaign_id,
            CharacterCreate(
                canonical_name=name,
                description=(
                    self._clean(spec.description)
                    or f"Стартовый персонаж ({role}), присутствующий по согласованной ситуации: {reason}"
                ),
                appearance=(
                    "Внешность пока определена только настолько, насколько требуется стартовой сцене."
                ),
                personality="Ведёт себя в рамках своей роли и известных обстоятельств.",
                voice="Манера речи уточняется в живом диалоге.",
                speech_patterns="Отвечает только из собственных знаний и положения в сцене.",
                biography=f"На старте кампании выступает как {role}.",
                backstory_public=f"{role}; физически присутствует в первой сцене.",
                current_location_id=location_id,
                current_intentions=[self._clean(spec.current_goal) or reason],
                custom_fields={
                    "source": self.STRUCTURED_SOURCE,
                    "temporary_name": not bool(self._clean(spec.name)),
                    "bootstrap_role": role,
                    "role": role,
                    "starter_presence_reason": reason,
                    "tone": tone,
                },
            ),
        )
        await self._scenes.add_participant(scene_id, character.id, allow_movement=False)
        return character, True

    @classmethod
    def _starter_name(cls, spec: SessionZeroStarterNPC) -> str:
        value = cls._clean(spec.name) or cls._clean(spec.role) or "Местный собеседник"
        return value[:1].upper() + value[1:] if value else "Местный собеседник"

    async def _create_fallback_destination(
        self,
        campaign_id: UUID,
        location_id: UUID,
        situation: str,
        tone: str | None,
    ):
        source = await self._locations.get_by_id(location_id)
        if source is None:
            raise ValueError("Starting location disappeared during playable bootstrap")
        preferred = f"Окрестности — {source.canonical_name}"
        name = await self._unique_name(campaign_id, EntityType.LOCATION.value, preferred)
        return await self._locations.create(
            campaign_id,
            LocationCreate(
                canonical_name=name,
                description=(
                    "Ближайшее обычное пространство за пределами стартовой сцены. Оно существует "
                    "только как безопасный путь наружу и не добавляет нового сюжетного события. "
                    f"Контекст старта: {situation}"
                ),
                atmosphere=tone,
                custom_fields={"source": self.SOURCE, "bootstrap_affordance": True},
            ),
        )

    async def _unique_name(self, campaign_id: UUID, entity_type: str, preferred: str) -> str:
        rows = (
            await self._session.execute(
                select(Entity.canonical_name).where(
                    Entity.campaign_id == str(campaign_id),
                    Entity.entity_type == entity_type,
                )
            )
        ).scalars().all()
        used = {str(value).casefold() for value in rows}
        if preferred.casefold() not in used:
            return preferred
        index = 2
        while f"{preferred} {index}".casefold() in used:
            index += 1
        return f"{preferred} {index}"

    async def _structured_exit_allowed(self, campaign_id: UUID) -> bool:
        row = await self._setups.get(campaign_id)
        if row is None:
            return False
        custom = self._setups.decode_dict(row.custom_fields)
        state = custom.get(self.INTERVIEW_STATE_KEY)
        draft = state.get("draft") if isinstance(state, dict) else None
        world = draft.get("world") if isinstance(draft, dict) else None
        return isinstance(world, dict) and world.get("starting_exit_allowed") is True

    @staticmethod
    def _clean(value: object) -> str:
        return " ".join(str(value or "").split()).strip()


__all__ = ["PlayableBootstrapResult", "PlayableBootstrapService"]
