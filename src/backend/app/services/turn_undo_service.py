import json
import logging
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.job_repo import GenerationRunRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.scene_state_table import SceneRuntimeState
from app.db.scene_transition_table import SceneTransition
from app.db.tables import Campaign, Character, Entity, Event, EventParticipant, SceneThesis, Turn
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.active_canon_replay import ActiveCanonReplayService
from app.services.scene_bridge_service import SceneBridgeService
from app.services.scene_lifecycle import SceneLifecycleService
from app.services.scene_transition_executor import release_transition_target
from app.services.truth_engine import CanonicalEventStore, WorldReducer

logger = logging.getLogger(__name__)


class TurnUndoService:
    """Undo the latest user/assistant pair and every structured boundary it caused."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._turns = TurnRepository(session)
        self._scenes = SceneRepository(session)
        self._bridges = SceneBridgeService(session)

    async def discard_failed_orphan_turn(
        self, campaign_id: UUID, *, expected_run_id: UUID | None = None,
    ) -> bool:
        """Remove a failed/cancelled orphan user turn + its generation_run.

        Retry/Remove in the GUI must never undo the previous completed pair. When the latest
        generation failed without an assistant reply, only that orphan input is discarded so
        the campaign returns to the last successful user/assistant pair.
        """
        runs = GenerationRunRepository(self._session)
        latest = await runs.list_for_campaign(campaign_id, limit=1)
        if not latest:
            return False
        run = latest[0]
        if expected_run_id is not None and run.id != expected_run_id:
            return False
        if run.status not in {"failed", "cancelled"}:
            return False
        if run.assistant_turn_id is not None:
            return False

        user_turn = await self._turns.get_by_id(run.user_turn_id)
        # Generation row can outlive the turn (manual undo, partial cleanup). Always
        # delete the failed/cancelled orphan run so the GUI is not stuck on it.
        if user_turn is None or user_turn.status == "undone":
            await runs.delete(run.id)
            await self._session.flush()
            return True
        if user_turn.status not in {"active", "failed"}:
            return False
        if user_turn.role not in {"user", "meta_user"}:
            return False

        # No published assistant child may exist for this orphan input.
        child = (
            await self._session.execute(
                select(Turn.id)
                .where(
                    Turn.parent_turn_id == str(user_turn.id),
                    Turn.status == "active",
                    Turn.role.in_(("assistant", "meta_assistant")),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if child is not None:
            return False

        await self._turns.mark_undone(user_turn.id)
        await runs.delete(run.id)
        await self._session.flush()
        return True

    async def undo_last_pair(self, campaign_id: UUID) -> bool:
        if await self.discard_failed_orphan_turn(campaign_id):
            return True
        pair = await self._turns.get_latest_undoable_pair(campaign_id)
        if pair is None:
            return False
        user_turn, assistant_turn = pair

        sequence_executor = ActionSequenceExecutor(self._session)
        action_sequence = await sequence_executor.find_applied_for_turn(
            campaign_id,
            user_turn.id,
        )
        transition = None
        if action_sequence is None:
            transition = (
                await self._session.execute(
                    select(SceneTransition)
                    .where(
                        SceneTransition.campaign_id == str(campaign_id),
                        SceneTransition.trigger_turn_id == str(user_turn.id),
                        SceneTransition.status == "applied",
                    )
                    .order_by(SceneTransition.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

        if not await self._turns.undo_pair(
            campaign_id,
            user_turn.id,
            assistant_turn.id,
        ):
            return False
        # A place the undone turn catalogued must not stay a binding target for the redo.
        for place in (await self._session.execute(select(Entity).where(
            Entity.campaign_id == str(campaign_id), Entity.entity_type == "location",
            Entity.created_at >= user_turn.created_at,
        ))).scalars():
            place.status = "inactive"

        # Prefer restoring the pre-commit rhythm snapshot from the undone turn when present.
        try:
            import json

            from app.services.master_service import MasterService

            snapshot = {}
            raw = getattr(assistant_turn, "context_snapshot", None) or "{}"
            if isinstance(raw, str):
                snapshot = json.loads(raw) if raw else {}
            elif isinstance(raw, dict):
                snapshot = raw
            gm = ((snapshot.get("turn_planner") or {}).get("telemetry") or {}).get("game_master")
            rhythm_before = None
            if isinstance(gm, dict):
                rhythm_before = gm.get("rhythm_before")
            service = MasterService(self._session)
            master_id = str(gm.get("id") or "") if isinstance(gm, dict) else ""
            if isinstance(rhythm_before, dict) and master_id:
                await service.restore_rhythm_snapshot(
                    campaign_id,
                    rhythm_before,
                    expected_master_id=master_id,
                )
            else:
                await service.rewind_pending_rhythm(campaign_id)
        except Exception:
            logger.exception("Unable to rewind game-master rhythm on undo for %s", campaign_id)

        if action_sequence:
            if not await sequence_executor.undo_applied(
                action_sequence.sequence_id
            ):
                raise RuntimeError("Applied action sequence could not be undone")
            parent = (
                await self._session.execute(
                    select(SceneTransition).where(
                        SceneTransition.campaign_id == str(campaign_id),
                        SceneTransition.trigger_turn_id == str(user_turn.id),
                        SceneTransition.detector == "compound_action_executor",
                        SceneTransition.status == "applied",
                    )
                )
            ).scalar_one_or_none()
            if parent:
                parent.status = "undone"
                parent.undone_at = datetime.utcnow()
            await self._reconcile_derived_state(campaign_id, assistant_turn.id)
            await self._session.flush()
            return True

        if transition:
            if transition.source_scene_id:
                source_scene_id = UUID(transition.source_scene_id)
                await self._restore_scene_participant_locations(source_scene_id)
                await SceneLifecycleService(self._session).activate(
                    campaign_id,
                    source_scene_id,
                )
                # The player is not guaranteed to be a scene participant (the playable bootstrap
                # stores the player's location on Character), so restoring participant locations
                # alone can leave the campaign pointing at the transition destination after undo.
                source_location_id = await self._scenes.get_location_id(source_scene_id)
                campaign = await self._session.get(Campaign, str(campaign_id))
                if source_location_id and campaign and campaign.player_character_id:
                    player = await self._session.get(Character, campaign.player_character_id)
                    if player:
                        player.current_location_id = str(source_location_id)
            else:
                campaign = await self._session.get(Campaign, str(campaign_id))
                if campaign:
                    campaign.current_scene_id = None
                    if campaign.player_character_id:
                        player = await self._session.get(
                            Character,
                            campaign.player_character_id,
                        )
                        if player:
                            player.current_location_id = None

            await release_transition_target(self._session, transition)
            transition.status = "undone"
            transition.undone_at = datetime.utcnow()
            await self._bridges.mark_status(UUID(transition.id), "undone")

        await self._reconcile_derived_state(campaign_id, assistant_turn.id)
        await self._session.flush()
        return True

    async def _reconcile_derived_state(
        self,
        campaign_id: UUID,
        assistant_turn_id: UUID,
    ) -> None:
        """Rebuild legacy and TE2 projections after the source pair becomes inactive.

        Keep this boundary stable for migration extensions. TE2 derives the source user turn from the
        persisted assistant-parent relation instead of leaking a new private-method signature into
        legacy guards. Canonical history is append-only: undo changes event inclusion and rebuilds
        derived temporal assertions.
        """
        assistant = await self._turns.get_by_id(assistant_turn_id)
        if assistant and assistant.parent_turn_id:
            from app.services.published_routes import retract_discovered_routes

            await retract_discovered_routes(self._session, assistant.parent_turn_id)
            for source in (assistant.parent_turn_id, assistant_turn_id):
                await CanonicalEventStore(self._session).set_turn_status(
                    campaign_id, source, active=False,
                )
        await ActiveCanonReplayService(self._session).replay(campaign_id)
        await WorldReducer(self._session).rebuild(campaign_id)
        await self._remove_turn_introductions(campaign_id, assistant_turn_id)
        # These world developments are attached to the published assistant pair,
        # never to an earlier plan. /undo must retract them without touching
        # independent events created by the player or by the Scribe.
        spawned_event_ids = select(Event.id).where(
            Event.campaign_id == str(campaign_id),
            or_(
                Event.event_type.like("world_initiative:%"),
                Event.event_type == "world_thread:closed",
            ),
            Event.source_turns == json.dumps([str(assistant_turn_id)]),
        )
        # Not every SQLite deployment enables FK ON DELETE CASCADE.
        await self._session.execute(
            delete(EventParticipant).where(
                EventParticipant.event_id.in_(spawned_event_ids)
            )
        )
        await self._session.execute(
            delete(Event).where(Event.id.in_(spawned_event_ids))
        )
        # Remove the physical effect of an autonomous, published NPC move.
        # Undo always operates on the last published pair, so the character must
        # still occupy the exact recorded destination. Do not teleport an actor
        # from an unexpected later position.
        assistant_row = await self._session.get(Turn, str(assistant_turn_id))
        try:
            undo_metadata = (
                json.loads(assistant_row.context_snapshot or "{}")
                if assistant_row else {}
            )
        except (TypeError, ValueError):
            undo_metadata = {}
        from app.services.published_routes import undo_published_routes

        await undo_published_routes(self._session, campaign_id, undo_metadata, assistant_turn_id)
        move_before = undo_metadata.get("world_move_before") or {}
        if move_before:
            from app.services.presence_service import PresenceService

            await PresenceService(self._session).move_to_location(
                campaign_id,
                UUID(move_before["actor_id"]),
                UUID(move_before["origin_location_id"]),
                expected_origin=UUID(move_before["destination_location_id"]),
            )
        # Undo latest completed turn also restores the preceding paced clock.
        # A scene transition handles its own clock rollback separately; only
        # snapshots actually advanced by publication carry world_clock_before.
        row = await self._session.get(Turn, str(assistant_turn_id))
        try:
            payload = json.loads(row.context_snapshot or "{}") if row else {}
            before = payload.get("world_clock_before") or {}
        except (TypeError, ValueError):
            before = {}
        if before.get("scene_id"):
            scene = await self._session.get(SceneRuntimeState, str(before["scene_id"]))
            if scene is not None and isinstance(before.get("world_time_order"), int):
                scene.world_time_order = before["world_time_order"]
                scene.world_time_label = before.get("world_time_label")
        # Curator-created working-memory rows from the undone turn must not remain active.
        # Existing theses changed by a curator are not reconstructed here; unlike durable canon,
        # they are short-lived scene working memory and will be reconciled on the next active turn.
        await self._session.execute(
            delete(SceneThesis).where(
                SceneThesis.source_turn_id == str(assistant_turn_id),
            )
        )
        # Canon replay can overwrite a player location already restored by
        # transition compensation. Reconcile after replay, as the player is not
        # guaranteed to be listed among scene participants.
        campaign = await self._session.get(Campaign, str(campaign_id))
        if campaign and campaign.current_scene_id and campaign.player_character_id:
            active_location_id = await self._scenes.get_location_id(UUID(campaign.current_scene_id))
            if active_location_id:
                player = await self._session.get(Character, campaign.player_character_id)
                if player:
                    player.current_location_id = str(active_location_id)

    async def _remove_turn_introductions(
        self,
        campaign_id: UUID,
        assistant_turn_id: UUID,
    ) -> None:
        """Remove characters whose very first existence was created by the undone turn."""
        rows = (
            await self._session.execute(
                select(Entity).where(
                    Entity.campaign_id == str(campaign_id),
                    Entity.entity_type.in_(("character", "item", "location")),
                )
            )
        ).scalars().all()
        turn_key = str(assistant_turn_id)
        assistant = await self._session.get(Turn, turn_key)
        snapshot = json.loads(assistant.context_snapshot or "{}") if assistant else {}
        identity_updates = {
            change["entity_id"]: change
            for change in snapshot.get("turn_materialization", {}).get("identity_updates", [])
        }
        for entity in rows:
            try:
                fields = json.loads(entity.custom_fields or "{}")
            except (json.JSONDecodeError, TypeError):
                fields = {}
            if not isinstance(fields, dict):
                continue
            previous = identity_updates.get(entity.id)
            if previous and fields.get("identity_promoted_turn_id") == turn_key:
                entity.canonical_name = previous["previous_name"]
                entity.aliases = previous["previous_aliases"]
                entity.custom_fields = previous["previous_custom_fields"]
            planned = fields.get("introduction_turn_id") == turn_key
            extracted = (
                entity.provenance == "narrator_extracted"
                and fields.get("source_turn_id") == turn_key
            )
            if planned or extracted:
                from app.db.tables import Item, SceneParticipant

                if entity.entity_type == "location":
                    entity.status = "inactive"
                    continue
                if entity.entity_type == "item":
                    item = await self._session.get(Item, entity.id)
                    if item is not None:
                        await self._session.delete(item)
                else:
                    await self._session.execute(
                        delete(SceneParticipant).where(SceneParticipant.entity_id == entity.id)
                    )
                await self._session.delete(entity)
        await self._session.flush()

    async def _restore_scene_participant_locations(self, scene_id: UUID) -> None:
        location_id = await self._scenes.get_location_id(scene_id)
        if not location_id:
            return
        for participant_id in await self._scenes.get_participants(scene_id):
            character = await self._session.get(Character, str(participant_id))
            if character:
                character.current_location_id = str(location_id)
        await self._session.flush()
