import json
import logging
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.memory_witness import witnesses_of
from app.db.repositories.belief_repo import BeliefRepository
from app.db.repositories.campaign_repo import CampaignRepository
from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.fact_repo import FactRepository
from app.db.repositories.provider_config_repo import ProviderConfigRepository
from app.db.repositories.relationship_repo import RelationshipRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import CharacterGoal, Entity, Event, Item, ProposedChange, Turn
from app.db.truth_engine_table import TruthEventEffect, TruthEventRecord, WorldThread
from app.models.truth_engine import CLOSED_THREAD_STATUSES
from app.models.fact_types import predicate_label
from app.services.canon_view import build_canon_view
from app.services.outcome_fact_authority import completed_world_outcomes
from app.models.turn import ChatMessage, TurnRead

try:
    import tiktoken

    _encoder = tiktoken.get_encoding("cl100k_base")

    def count_tokens(text: str) -> int:
        return len(_encoder.encode(text))

except ImportError:

    def count_tokens(text: str) -> int:
        return max(1, len(text) // 3)


logger = logging.getLogger(__name__)


class ContextCompiler:
    """Build narrator or actor-scoped prompts with an auditable manifest.

    Actor mode includes only the selected character's card, beliefs, public state and
    that character's own recent conversation. It never imports another NPC's reply or
    private belief merely because it happened in the same scene.
    """

    ACTOR_HISTORY_LIMIT = 8
    RECEIPT_TURN_LIMIT = 4

    def __init__(self, session: AsyncSession):
        self._session = session
        self._campaign_repo = CampaignRepository(session)
        self._scene_repo = SceneRepository(session)
        self._entity_repo = EntityRepository(session)
        self._fact_repo = FactRepository(session)
        self._belief_repo = BeliefRepository(session)
        self._relationship_repo = RelationshipRepository(session)
        self._config_repo = ProviderConfigRepository(session)
        self._turn_repo = TurnRepository(session)

    async def _owned_items(self, owner_id: UUID) -> list[tuple[UUID, str]]:
        result = await self._session.execute(
            select(Entity.id, Entity.canonical_name)
            .join(Item, Item.entity_id == Entity.id)
            .where(Item.current_owner_id == str(owner_id), Entity.status != "destroyed")
            .order_by(Entity.canonical_name)
        )
        return [(UUID(entity_id), name) for entity_id, name in result.all()]

    @staticmethod
    def _profile_lists(custom_fields: dict | None) -> tuple[list[str], list[str]]:
        custom = custom_fields or {}
        capabilities = [
            str(value) for value in custom.get("capabilities", []) if str(value).strip()
        ]
        limitations = [
            str(value) for value in custom.get("limitations", []) if str(value).strip()
        ]
        return capabilities, limitations

    async def _full_character_profile(
        self,
        character,
        include_private: bool,
        included_item_ids: list[str],
    ) -> str:
        lines = [f"[Character Card: {character.canonical_name}]"]
        fields = [
            ("Description", character.description),
            ("Appearance", character.appearance),
            ("Personality", character.personality),
            ("Voice", character.voice),
            ("Speech style", character.speech_patterns),
            ("Public background", character.backstory_public or character.biography),
            ("Current emotional state", character.emotional_state),
        ]
        for label, value in fields:
            if value:
                lines.append(f"{label}: {value}")

        for label, values in (
            ("Values", character.values),
            ("Fears", character.fears),
            ("Desires", character.desires),
            ("Current intentions", character.current_intentions),
        ):
            if values:
                lines.append(f"{label}: " + "; ".join(values))

        capabilities, limitations = self._profile_lists(character.custom_fields)
        if capabilities:
            lines.append("Capabilities: " + "; ".join(capabilities))
        if limitations:
            lines.append("Explicit limitations: " + "; ".join(limitations))

        items = await self._owned_items(character.id)
        if items:
            lines.append("Owned equipment: " + "; ".join(name for _, name in items))
            included_item_ids.extend(str(item_id) for item_id, _ in items)
        else:
            lines.append("Owned equipment: none recorded")

        if include_private and character.backstory_secret:
            lines.append(f"Secret background: {character.backstory_secret}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _same_scene(turn: TurnRead, scene_id: UUID | None) -> bool:
        return scene_id is None or turn.scene_id == scene_id

    @staticmethod
    def _short(value: object, limit: int = 240) -> str:
        clean = " ".join(str(value or "").split())
        return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"

    @classmethod
    def _proposal_summary(
        cls,
        change_type: str,
        payload: dict,
        entity_names: dict[str, str],
    ) -> str | None:
        def display(value: object) -> str:
            raw = str(value or "").strip()
            return entity_names.get(raw, raw)

        if change_type == "event":
            return cls._short(payload.get("description")) or None
        if change_type == "fact":
            subject = display(payload.get("subject"))
            predicate = cls._short(payload.get("predicate"), 90)
            value = cls._short(payload.get("object_value"), 140)
            return cls._short(f"{subject}: {predicate} — {value}".strip(" —")) or None
        if change_type == "movement":
            character = display(payload.get("character_id"))
            location = display(payload.get("location_id"))
            return cls._short(f"{character} переместился: {location}") or None
        if change_type == "relationship":
            subject = display(payload.get("subject_id"))
            target = display(payload.get("object_id"))
            relation = cls._short(payload.get("relation_type"), 80)
            description = cls._short(payload.get("description"), 140)
            return cls._short(
                f"{subject} → {target}: {relation}; {description}".strip("; ")
            ) or None
        if change_type == "knowledge":
            recipient = display(payload.get("recipient_id"))
            proposition = cls._short(payload.get("proposition"), 190)
            return cls._short(f"{recipient} узнал: {proposition}") or None
        if change_type == "item_transfer":
            item = display(payload.get("item_id"))
            owner = display(payload.get("owner_id"))
            location = display(payload.get("location_id"))
            destination = owner or location
            return cls._short(f"{item} теперь у/в: {destination}") or None
        return None

    async def _typed_progress(
        self, campaign_id: UUID, turn_ids: list[str], entity_names: dict[str, str],
    ) -> dict[str, list[str]]:
        """Progress a published turn made through typed authority, never through its prose."""
        progress: dict[str, list[str]] = {turn_id: [] for turn_id in turn_ids}
        for turn_id in turn_ids:
            progress[turn_id].extend(await completed_world_outcomes(self._session, campaign_id, UUID(turn_id)))
        records = (await self._session.execute(
            select(TruthEventRecord.source_turn_id, TruthEventEffect.effect_type, TruthEventEffect.payload_json)
            .join(TruthEventEffect, TruthEventEffect.event_id == TruthEventRecord.event_id)
            .where(
                TruthEventRecord.campaign_id == str(campaign_id), TruthEventRecord.status == "active",
                TruthEventRecord.source_turn_id.in_(turn_ids),
                or_(TruthEventRecord.event_key.like("turn_facts:%"), TruthEventRecord.event_key.like("turn_threads:%")),
            )
            .order_by(TruthEventRecord.sequence, TruthEventEffect.effect_index)
        )).all()
        for turn_id, effect_type, raw in records:
            payload = json.loads(raw or "{}")
            if effect_type == "set_fluent":
                line = f"{entity_names.get(payload.get('subject_entity_id'), '?')}: {payload.get('value')}"
            elif effect_type == "open_thread":
                line = f"Новая нить: {payload.get('summary')}"
            else:
                line = f"Нить закрыта ({payload.get('status')})."
            progress[turn_id].append(line)
        moves = (await self._session.execute(
            select(Event.description, Event.source_turns).where(
                Event.campaign_id == str(campaign_id), Event.event_type.like("world_initiative:%"),
            )
        )).all()
        for description, source_turns in moves:
            for turn_id in turn_ids:
                if turn_id in (source_turns or ""):
                    progress[turn_id].append(description)
        return progress

    async def _scene_progress_receipt(
        self,
        campaign_id: UUID,
        scene_id: UUID,
    ) -> tuple[list[str], bool, int]:
        stagnation_window = max(1, int(settings.NARRATOR_STAGNATION_TURNS))
        turn_limit = max(self.RECEIPT_TURN_LIMIT, stagnation_window)
        result = await self._session.execute(
            select(Turn.id)
            .where(
                Turn.scene_id == str(scene_id),
                Turn.role == "assistant",
                Turn.status == "active",
            )
            .order_by(Turn.created_at.desc())
            .limit(turn_limit)
        )
        recent_turn_ids = [str(value) for value in result.scalars().all()]
        if not recent_turn_ids:
            return [], False, 0

        result = await self._session.execute(
            select(ProposedChange)
            .where(
                ProposedChange.turn_id.in_(recent_turn_ids),
                ProposedChange.status.in_(("proposed", "accepted", "edited")),
                ProposedChange.change_type.notin_(("scene_thesis", "canon_gap")),
            )
            .order_by(ProposedChange.created_at.asc())
        )
        proposals = result.scalars().all()
        entity_names = {
            str(entity.id): entity.canonical_name
            for entity in await self._entity_repo.list_by_campaign(campaign_id)
        }
        by_turn: dict[str, list[str]] = {turn_id: [] for turn_id in recent_turn_ids}
        progress_by_turn: dict[str, bool] = {
            turn_id: False for turn_id in recent_turn_ids
        }
        for proposal in proposals:
            raw_payload = (
                proposal.user_edit
                if proposal.status == "edited" and proposal.user_edit
                else proposal.payload
            )
            try:
                payload = json.loads(raw_payload or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(payload, dict) or payload.get("_validation_error"):
                continue
            if (payload.get("_canon") or {}).get("authority") == "witnessed":
                continue  # the typed progress below already lists what was seen
            summary = self._proposal_summary(
                proposal.change_type,
                payload,
                entity_names,
            )
            if summary and summary not in by_turn[proposal.turn_id]:
                by_turn[proposal.turn_id].append(summary)
            if proposal.change_type in {
                "fact",
                "event",
                "relationship",
                "movement",
                "item_transfer",
            }:
                progress_by_turn[proposal.turn_id] = True

        # Typed progress: executed world steps, TE2 facts/threads and world moves of the turn.
        for turn_id, lines in (await self._typed_progress(campaign_id, recent_turn_ids, entity_names)).items():
            for line in lines:
                if line not in by_turn[turn_id]:
                    by_turn[turn_id].append(line)
            progress_by_turn[turn_id] = progress_by_turn[turn_id] or bool(lines)

        receipt: list[str] = []
        for turn_id in reversed(recent_turn_ids):
            receipt.extend(by_turn[turn_id])
        max_items = max(1, int(settings.NARRATOR_RECEIPT_MAX_ITEMS))
        receipt = receipt[-max_items:]

        watched = recent_turn_ids[:stagnation_window]
        stagnant = len(watched) == stagnation_window and all(
            not progress_by_turn[turn_id] for turn_id in watched
        )
        return receipt, stagnant, len(recent_turn_ids)

    async def _history_records(
        self,
        campaign_id: UUID,
        actor_mode: bool,
        acting_character_id: UUID | None,
        scene_id: UUID | None,
        current_user_content: str | None,
    ) -> list[TurnRead]:
        records = await self._turn_repo.get_history(
            campaign_id,
            limit=80 if actor_mode else 40,
            active_only=True,
        )
        records = [record for record in records if self._same_scene(record, scene_id)]
        if not actor_mode:
            history_limit = max(4, int(settings.NARRATOR_HISTORY_LIMIT))
            return records[-history_limit:]

        own_dialogue: list[TurnRead] = []
        for record in records:
            if record.acting_character_id != acting_character_id:
                continue
            if (
                record.role == "user"
                and current_user_content
                and record.content == current_user_content
                and record is records[-1]
            ):
                continue
            own_dialogue.append(record)
        return own_dialogue[-self.ACTOR_HISTORY_LIMIT :]

    SCENE_WINDOW_OTHER_FACTS = 12
    SCENE_WINDOW_LOCAL_FACTS = 24
    CHARACTER_BELIEF_WINDOW = 8

    @classmethod
    def _belief_window(cls, beliefs):
        return sorted(beliefs, key=lambda belief: (belief.updated_at, str(belief.id)))[-cls.CHARACTER_BELIEF_WINDOW:]

    @classmethod
    def _scene_window(cls, facts, scene_id: UUID | None, scene_entity_ids: set[str]):
        """This scene's facts and facts about who/what is here; only the latest few others.

        Context must not grow with campaign length: everything else is reachable through
        the bridge and the player memory query, not replayed into every prompt.
        """
        here = sorted([
            fact for fact in facts
            if (scene_id is not None and fact.scene_id == scene_id)
            or str(fact.subject_entity_id) in scene_entity_ids
        ], key=lambda fact: fact.updated_at)
        here_ids = {fact.id for fact in here}
        here = here[-cls.SCENE_WINDOW_LOCAL_FACTS:]
        others = sorted(
            (fact for fact in facts if fact.id not in here_ids), key=lambda fact: fact.updated_at
        )[-cls.SCENE_WINDOW_OTHER_FACTS :]
        return sorted([*here, *others], key=lambda fact: fact.updated_at)

    async def compile_context(
        self,
        campaign_id: UUID,
        acting_character_id: UUID | None = None,
        scene_id: UUID | None = None,
        current_user_content: str | None = None,
        max_budget_override: int | None = None,
    ) -> tuple[list[ChatMessage], dict]:
        config = await self._config_repo.get_by_campaign_id(campaign_id)
        context_window = config.context_window if config else settings.LLM_CONTEXT_WINDOW
        safety_margin = int(context_window * settings.SAFETY_MARGIN_PERCENT)
        max_budget = context_window - settings.RESPONSE_RESERVE_TOKENS - safety_margin
        if max_budget_override is not None:
            max_budget = max_budget_override
        actor_mode = acting_character_id is not None

        campaign = await self._campaign_repo.get_by_id(campaign_id)
        system_instr = (
            campaign.system_instructions
            if campaign and campaign.system_instructions
            else "You are a Tabletop Roleplaying Game Master."
        )
        style = (
            f"\nStyle instructions: {campaign.narrative_style}"
            if campaign and campaign.narrative_style
            else ""
        )
        from app.services.planning_context import NARRATOR_EXECUTION_BOUNDARY

        boundary = (
            "\nYou are roleplaying one specific character. Continue the character's "
            "own recent conversation naturally. Use only knowledge present in this "
            "prompt. Do not infer hidden DM facts or other characters' secrets. Do not "
            "speak or decide for the player. Do not use abilities or equipment absent "
            "from your card."
            if actor_mode
            else NARRATOR_EXECUTION_BOUNDARY
        )
        system_msg = ChatMessage(role="system", content=f"{system_instr}{style}{boundary}")
        if not actor_mode:
            try:
                from app.services.master_service import MasterService

                persona_suffix = await MasterService(self._session).persona_suffix(
                    campaign_id, channel="narrative"
                )
                if persona_suffix.strip():
                    system_msg = ChatMessage(
                        role="system",
                        content=f"{system_msg.content}{persona_suffix}",
                    )
            except Exception:
                logger.exception("Unable to compile optional master persona for %s", campaign_id)
        current_budget_used = count_tokens(system_msg.content)
        reserved_user_tokens = (
            count_tokens(current_user_content)
            if actor_mode and current_user_content
            else 0
        )
        content_budget = max_budget - reserved_user_tokens

        included_layers = ["layer_0_system"]
        included_fact_ids: list[str] = []
        included_belief_ids: list[str] = []
        included_thesis_ids: list[str] = []
        included_turn_ids: list[str] = []
        included_item_ids: list[str] = []
        included_character_ids: list[str] = []
        packages: list[str] = []
        scene_receipt_items = 0
        stagnation_detected = False
        recent_scene_turns = 0

        scene = await self._scene_repo.get_by_id(scene_id) if scene_id else None
        if scene:
            scene_info = f"[Current Scene: {scene.title}]\n"
            if scene.location_description:
                scene_info += f"Location: {scene.location_description}\n"
            if scene.mood:
                scene_info += f"Mood: {scene.mood}\n"
            if scene.tension:
                scene_info += f"Tension: {scene.tension}\n"

            visible_theses = []
            for thesis in await self._scene_repo.list_theses_by_scene(
                scene_id,
                active_only=True,
            ):
                if not actor_mode or thesis.visibility == "public" or (
                    thesis.visibility == "character_only"
                    and acting_character_id in thesis.related_entity_ids
                ):
                    visible_theses.append(thesis)
            if visible_theses:
                scene_info += "Active Scene Notes:\n"
                for thesis in sorted(
                    visible_theses,
                    key=lambda item: (item.priority, item.pinned),
                    reverse=True,
                ):
                    scene_info += (
                        f"- {thesis.text}"
                        f"{' (Important)' if thesis.pinned else ''}\n"
                    )
            if not actor_mode:
                # Agendas are TE2 threads: the outcome opens and closes them by id.
                open_threads = list((await self._session.execute(
                    select(WorldThread.summary).where(
                        WorldThread.scene_id == str(scene_id),
                        WorldThread.status.not_in(CLOSED_THREAD_STATUSES),
                    ).order_by(WorldThread.id)
                )).scalars())
                if open_threads:
                    scene_info += "Open threads (directorial, not facts):\n" + "".join(
                        f"- {summary}\n" for summary in open_threads)
            receipt_items_candidate = 0
            stagnation_candidate = False
            recent_turns_candidate = 0
            if not actor_mode:
                receipt, stagnation_candidate, recent_turns_candidate = (
                    await self._scene_progress_receipt(campaign_id, scene_id)
                )
                receipt_items_candidate = len(receipt)
                if receipt:
                    scene_info += (
                        "Recent authoritative scene progress:\n"
                        + "".join(f"- {item}\n" for item in receipt)
                        + "Continue from these consequences; do not retell them.\n"
                    )
                if stagnation_candidate:
                    scene_info += (
                        "[Progress Watchdog] Последние ходы не дали нового "
                        "устойчивого последствия. В этом ответе сдвинь сцену: "
                        "раскрой конкретный факт, измени опасность, позицию или "
                        "отношение, либо дай явное последствие текущей попытки. "
                        "Не повторяй прежний вопрос или обсуждение.\n"
                    )
            scene_thesis_ids = [str(thesis.id) for thesis in visible_theses]
            scene_tokens = count_tokens(scene_info)
            if current_budget_used + scene_tokens < content_budget:
                packages.append(scene_info)
                current_budget_used += scene_tokens
                included_thesis_ids.extend(scene_thesis_ids)
                included_layers.append("layer_1_scene")
                scene_receipt_items = receipt_items_candidate
                stagnation_detected = stagnation_candidate
                recent_scene_turns = recent_turns_candidate

        scene_characters = (
            await self._entity_repo.get_characters_in_scene(scene_id)
            if scene_id
            else []
        )

        if acting_character_id:
            character = await self._entity_repo.get_character(acting_character_id)
            if character and character.campaign_id == campaign_id:
                actor_item_ids: list[str] = []
                actor_belief_ids: list[str] = []
                actor_package = await self._full_character_profile(
                    character,
                    include_private=True,
                    included_item_ids=actor_item_ids,
                )

                goals_result = await self._session.execute(
                    select(CharacterGoal).where(
                        CharacterGoal.character_id == str(acting_character_id),
                        CharacterGoal.status == "active",
                    )
                )
                goals = goals_result.scalars().all()
                if goals:
                    actor_package += "Goals:\n"
                    for goal in goals:
                        actor_package += f"- {goal.description} (Priority {goal.priority})\n"

                beliefs = self._belief_window(await self._belief_repo.get_for_character(
                    acting_character_id,
                    active_only=True,
                ))
                if beliefs:
                    actor_package += "Beliefs & Private Knowledge:\n"
                    for belief in beliefs:
                        actor_package += (
                            f"- {belief.proposition} "
                            f"(Confidence: {belief.confidence})\n"
                        )
                        actor_belief_ids.append(str(belief.id))

                other_ids = [
                    item.id for item in scene_characters if item.id != acting_character_id
                ]
                if other_ids:
                    names = {item.id: item.canonical_name for item in scene_characters}
                    relationships = await self._relationship_repo.get_for_character(
                        acting_character_id,
                        object_ids=other_ids,
                    )
                    if relationships:
                        actor_package += "Relationships to others in scene:\n"
                        for relationship in relationships:
                            object_id = UUID(str(relationship.object_id))
                            actor_package += (
                                f"- Toward {names.get(object_id, 'Someone')}: "
                                f"{relationship.relation_type} "
                                f"({relationship.description})\n"
                            )

                actor_tokens = count_tokens(actor_package)
                if current_budget_used + actor_tokens < content_budget:
                    packages.append(actor_package)
                    current_budget_used += actor_tokens
                    included_character_ids.append(str(character.id))
                    included_item_ids.extend(actor_item_ids)
                    included_belief_ids.extend(actor_belief_ids)
                    included_layers.append("layer_2_actor")

        scene_entity_ids = {str(item.id) for item in scene_characters} | (
            {str(scene.location_id)} if scene and getattr(scene, "location_id", None) else set())
        fact_package, fact_ids = "", []
        # Legacy rows still say who witnessed what (NPC cards). An NPC knows only public facts:
        # visibility limits knowledge, not the fact check.
        facts = self._scene_window(
            await self._fact_repo.list_active(
                campaign_id, visibility="public" if actor_mode else None, scene_id=scene_id),
            scene_id, scene_entity_ids,
        )
        if actor_mode:
            if facts:
                fact_package = "[Campaign Facts & History]\n" + "".join(
                    f"- {fact.subject} {predicate_label(fact.predicate)} {fact.object_value or ''}\n"
                    for fact in facts)
                fact_ids = [str(fact.id) for fact in facts]
        elif scene_id:
            # The same CanonView refs the validator cites, so a contradiction names its fact.
            view = await build_canon_view(self._session, campaign_id, scene_id, scene_entity_ids)
            if view.entries:
                fact_package = "[Campaign Facts & History — canon refs]\n" + view.render() + "\n"
                fact_ids = [str(entry.fact_id) for entry in view.entries if entry.fact_id]
        if fact_package:
            fact_tokens = count_tokens(fact_package)
            if current_budget_used + fact_tokens < content_budget:
                packages.append(fact_package)
                current_budget_used += fact_tokens
                included_fact_ids.extend(fact_ids)
                included_layers.append("layer_3_facts")

        if scene_characters:
            participant_package = (
                "[Other Present NPCs]\n" if actor_mode else
                "[Present Character Cards]\nAn NPC knows only its own lines, its private knowledge and what "
                "its card lists as witnessed; it never states anything else in this context.\n"
            )
            participant_character_ids: list[str] = []
            participant_belief_ids: list[str] = []
            participant_item_ids: list[str] = []
            present_by_id = {character.id: character for character in scene_characters}
            held = {} if actor_mode else {
                character.id: self._belief_window(await self._belief_repo.get_for_character(character.id, active_only=True))
                for character in scene_characters
            }
            # A present NPC's own published lines (scribe beliefs sourced from it) are its record.
            said: dict = {}
            memories = [*(facts or []), *(belief for beliefs in held.values() for belief in beliefs)]
            witnessed = await witnesses_of(self._session, [memory.id for memory in memories])
            player_id = campaign.player_character_id if campaign else None
            for belief in (belief for beliefs in held.values() for belief in beliefs):
                if belief.source_character_id in held and belief.source_character_id != player_id:
                    said.setdefault(belief.source_character_id, {})[
                        self._belief_repo.normalize(belief.proposition)
                    ] = belief
            if not actor_mode:
                for character in scene_characters:
                    if character.id != player_id:
                        said[character.id] = {
                            self._belief_repo.normalize(belief.proposition): belief
                            for belief in await self._belief_repo.recall_spoken(character.id, current_user_content or "")
                        }
            for character in scene_characters:
                if actor_mode and character.id == acting_character_id:
                    continue
                participant_character_ids.append(str(character.id))
                if actor_mode:
                    participant_package += (
                        f"- {character.canonical_name} (Status: {character.status})\n"
                    )
                    if character.description:
                        participant_package += f"  Public description: {character.description}\n"
                    if character.appearance:
                        participant_package += f"  Appearance: {character.appearance}\n"
                else:
                    participant_package += await self._full_character_profile(
                        character,
                        include_private=True,
                        included_item_ids=participant_item_ids,
                    )
                    own = {belief.id for belief in said.get(character.id, {}).values()}
                    seen = [] if character.id == player_id else [
                        memory for memory in memories
                        if character.id in witnessed.get(str(memory.id), ()) and memory.id not in own
                        and getattr(memory, "character_id", None) != character.id
                    ]
                    for header, group in (
                        # The hero's private knowledge is not in the shared card: whoever voices
                        # an NPC cannot see it, so no NPC can repeat what only the hero heard.
                        ("Private knowledge", [] if character.id == player_id else [
                            b for b in held[character.id]
                            if b.source_character_id not in held or b.source_character_id == player_id
                        ]),
                        (("Already said by this character (established: stay consistent with it, "
                          "never repeat it word for word)"), list(said.get(character.id, {}).values())),
                        ("Witnessed (was present when it was published)", seen),
                    ):
                        participant_package += f"{header}:\n" if group else ""
                        for belief in group:
                            # A listener's memory keeps its source even with both parties present.
                            speaker = getattr(belief, "source_character_id", None)
                            source = None
                            if speaker and speaker != character.id:
                                source = present_by_id.get(speaker) or await self._entity_repo.get_by_id(speaker)
                            heard = f"heard from {source.canonical_name}: " if source else ""
                            line = getattr(belief, "proposition", None) or (
                                f"{belief.subject} {belief.predicate} {belief.object_value or ''}"
                            )
                            participant_package += f"- {heard}{line}\n"
                            if hasattr(belief, "proposition"):
                                participant_belief_ids.append(str(belief.id))

            participant_tokens = count_tokens(participant_package)
            if current_budget_used + participant_tokens < content_budget:
                packages.append(participant_package)
                current_budget_used += participant_tokens
                included_character_ids.extend(participant_character_ids)
                included_belief_ids.extend(participant_belief_ids)
                included_item_ids.extend(participant_item_ids)
                included_layers.append("layer_4_character_cards")

        history_records = await self._history_records(
            campaign_id,
            actor_mode,
            acting_character_id,
            scene_id,
            current_user_content,
        )
        history_to_include: list[ChatMessage] = []
        for turn in reversed(history_records):
            message_tokens = count_tokens(turn.content)
            if current_budget_used + message_tokens >= content_budget:
                break
            current_budget_used += message_tokens
            history_to_include.insert(
                0,
                ChatMessage(role=turn.role, content=turn.content),
            )
            included_turn_ids.insert(0, str(turn.id))
        if history_to_include:
            included_layers.append(
                "layer_5_actor_dialogue_history" if actor_mode else "layer_5_history"
            )

        system_content = system_msg.content
        for package in packages:
            system_content += f"\n\n{package}"
        final_messages = [ChatMessage(role="system", content=system_content)]
        final_messages.extend(history_to_include)

        if actor_mode and current_user_content:
            final_messages.append(ChatMessage(role="user", content=current_user_content))
            current_budget_used += reserved_user_tokens
            included_layers.append("layer_6_current_user")

        metadata = {
            "token_budget_max": max_budget,
            "token_budget_used": current_budget_used,
            "included_layers": included_layers,
            "acting_character_id": str(acting_character_id) if acting_character_id else None,
            "scene_id": str(scene_id) if scene_id else None,
            "actor_scope_strict": actor_mode,
            "included_fact_ids": included_fact_ids,
            "included_belief_ids": list(dict.fromkeys(included_belief_ids)),
            "included_thesis_ids": included_thesis_ids,
            "included_turn_ids": included_turn_ids,
            "included_item_ids": list(dict.fromkeys(included_item_ids)),
            "included_character_ids": list(dict.fromkeys(included_character_ids)),
            "history_turns_count": len(history_to_include),
            "current_user_reserved": bool(actor_mode and current_user_content),
            "narrator_history_limit": (
                max(4, int(settings.NARRATOR_HISTORY_LIMIT)) if not actor_mode else None
            ),
            "scene_receipt_items": scene_receipt_items,
            "recent_scene_turns_checked": recent_scene_turns,
            "stagnation_detected": stagnation_detected,
        }
        return final_messages, metadata
