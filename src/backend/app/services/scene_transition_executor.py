import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.action_sequence_table import ActionSequence
from app.db.repositories.location_repo import LocationRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.scene_location_table import SceneLocationLink
from app.db.scene_state_table import SceneRuntimeState
from app.db.scene_transition_table import SceneTransition
from app.db.tables import Campaign, Character, Entity, Scene, SceneParticipant
from app.models.action_sequence import ActionSequenceExecution
from app.models.location import LocationCreate
from app.models.scene import SceneCreate, SceneRead
from app.services.location_identity import (
    display_location_name,
    is_route_labeled_location_name,
    same_location_reference,
)
from app.services.player_destination_authorization import (
    DestinationAuthorization,
    PlayerDestinationAuthorizer,
)
from app.services.scene_bridge_service import SceneBridgeService
from app.services.scene_lifecycle import SceneLifecycleService
from app.services.scene_state_service import SceneStateService
from app.services.turn_planner import ActionSequencePlan, SceneTransitionPlan


def _destination_profile(bridge_summary: str | None) -> str | None:
    """Read the planner's typed public profile without importing the profile guard.

    The executor is the durable identity boundary: a profile accepted by the planner must be
    written in the same transaction as a newly-created Location, rather than relying on a later
    best-effort observer job.
    """
    text = " ".join(str(bridge_summary or "").split())
    folded = text.casefold()
    marker = "destination profile:"
    end_marker = "transition:"
    start = folded.find(marker)
    if start < 0:
        return None
    start += len(marker)
    end = folded.find(end_marker, start)
    if end < 0:
        return None
    profile = text[start:end].strip(" -—–;,.")
    words = profile.split()
    if len(profile) < 80 or len(words) < 10 or len({word.casefold() for word in words}) < 8:
        return None
    return profile


@dataclass(frozen=True)
class AppliedSceneTransition:
    scene: SceneRead
    source_scene_id: UUID | None
    target_scene_id: UUID
    source_location_id: UUID | None
    target_location_id: UUID | None
    transition_id: UUID
    status: str
    action_sequence: ActionSequenceExecution | None = None


class SceneTransitionExecutor:
    """Prepare, finalize and compensate structured scene boundaries."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._scenes = SceneRepository(session)
        self._locations = LocationRepository(session)
        self._state = SceneStateService(session)
        self._bridges = SceneBridgeService(session)
        self._destination_authorizer = PlayerDestinationAuthorizer(session)

    async def existing_for_turn(
        self,
        campaign_id: UUID,
        trigger_turn_id: UUID,
    ) -> AppliedSceneTransition | None:
        result = await self._session.execute(
            select(SceneTransition)
            .where(
                SceneTransition.campaign_id == str(campaign_id),
                SceneTransition.trigger_turn_id == str(trigger_turn_id),
                SceneTransition.status.in_(("prepared", "applied")),
            )
            .order_by(SceneTransition.created_at)
            .limit(1)
        )
        row = result.scalar_one_or_none()
        if not row:
            return None

        action_sequence = None
        if row.detector == "compound_action_executor":
            from app.services.action_sequence_executor import ActionSequenceExecutor

            action_sequence = await ActionSequenceExecutor(
                self._session
            ).existing_for_turn(campaign_id, trigger_turn_id)

        scene = await self._scenes.get_by_id(UUID(row.target_scene_id))
        if not scene:
            return None
        if scene.status != "active":
            scene = (
                await SceneLifecycleService(self._session).activate(
                    campaign_id,
                    UUID(row.target_scene_id),
                )
            ).scene
        return self._to_applied(row, scene, action_sequence)

    async def authorize_destination(
        self,
        trigger_turn_id: UUID | None,
        destination: str | None,
    ) -> DestinationAuthorization:
        """Independently verify that the human selected this planner destination."""
        return await self._destination_authorizer.authorize(
            trigger_turn_id,
            destination,
        )

    async def apply(
        self,
        campaign_id: UUID,
        source_scene_id: UUID | None,
        trigger_turn_id: UUID | None,
        plan: SceneTransitionPlan,
        *,
        allow_route_discovery: bool | None = None,
        require_existing_route: bool = False,
        route_discovery_turn_id: UUID | None = None,
    ) -> AppliedSceneTransition | None:
        if not plan.required or plan.transition_type == "none":
            return None

        if trigger_turn_id:
            existing = await self.existing_for_turn(campaign_id, trigger_turn_id)
            if existing:
                return existing

        if plan.sequence_payload:
            if not trigger_turn_id:
                raise ValueError("Compound action sequence needs a trigger turn")
            return await self._apply_action_sequence(
                campaign_id,
                source_scene_id,
                trigger_turn_id,
                plan,
            )

        campaign = await self._session.get(Campaign, str(campaign_id))
        if not campaign:
            raise ValueError("Campaign not found")

        source_scene = None
        if source_scene_id:
            source_scene = await self._session.get(Scene, str(source_scene_id))
            if not source_scene or source_scene.campaign_id != str(campaign_id):
                raise ValueError("Source scene not found in campaign")

        source_location_id = (
            await self._scenes.get_location_id(source_scene_id)
            if source_scene_id
            else None
        )
        target_location_id = source_location_id
        destination_created = False
        if plan.transition_type == "location_transition" and plan.destination_location_id:
            # Identity is already bound. Still persist the approved physical route: skipping this
            # branch used to move the hero without recording any way back.
            target_location_id = plan.destination_location_id
            await self._state.ensure_destination(
                campaign_id, source_location_id, target_location_id,
                allow_discovery=bool(allow_route_discovery),
                source_turn_id=route_discovery_turn_id or trigger_turn_id,
            )
        elif plan.transition_type == "location_transition":
            destination = plan.destination_location or ""
            authorization = None
            if trigger_turn_id:
                authorization = await self.authorize_destination(
                    trigger_turn_id,
                    plan.destination_location,
                )
                if authorization.applicable and not authorization.authorized:
                    raise ValueError(
                        "Player destination is not authorized: "
                        f"{authorization.reason}"
                    )
                if authorization.authorized:
                    destination = authorization.destination
            existing_target = await self._resolve_existing_location(
                campaign_id,
                source_location_id,
                destination,
            )
            if (
                trigger_turn_id
                and authorization is not None
                and not authorization.applicable
            ):
                if existing_target is None and not _destination_profile(plan.bridge_summary):
                    raise ValueError(
                        "Player destination is unresolved; "
                        "a new location cannot be created"
                    )
                if existing_target is not None:
                    require_existing_route = True

            if existing_target is not None:
                target_location_id = existing_target.id
                destination_created = False
            else:
                target_location_id, destination_created = (
                    await self._resolve_or_create_location(
                        campaign_id,
                        destination,
                        plan.destination_parent_location,
                        profile=_destination_profile(plan.bridge_summary),
                        resident_role=plan.destination_resident_role,
                    )
                )
            target_row = await self._session.get(Entity, str(target_location_id))
            if target_row is not None and target_row.status == "inactive":
                target_row.status = "active"  # a redo of an undone trip re-catalogs the same place
            if allow_route_discovery is None:
                allow_route_discovery = bool(
                    _destination_profile(plan.bridge_summary)
                    or (
                        authorization
                        and authorization.applicable
                        and authorization.authorized
                    )
                )
            if require_existing_route:
                await self._require_existing_route(
                    campaign_id,
                    source_location_id,
                    target_location_id,
                )
            await self._state.ensure_destination(
                campaign_id,
                source_location_id,
                target_location_id,
                allow_discovery=destination_created or bool(allow_route_discovery),
                source_turn_id=route_discovery_turn_id or trigger_turn_id,
            )

        resolved_location = None
        campaign_locations = None
        if plan.transition_type == "location_transition" and target_location_id:
            resolved_location = await self._locations.get_by_id(target_location_id)
            campaign_locations = await self._locations.list_by_campaign(campaign_id)
        reused_id = await self._scene_at(campaign_id, source_scene_id, source_location_id, target_location_id)
        previous_time_label = None
        previous_time_order = None
        if reused_id:
            target_scene = await self._scenes.get_by_id(reused_id)
            before = await self._state.ensure_runtime_state(reused_id)
            previous_time_label = before.world_time_label
            previous_time_order = before.world_time_order
            await self._session.execute(delete(SceneParticipant).where(
                SceneParticipant.scene_id == str(reused_id),
                SceneParticipant.entity_id.in_(select(Character.entity_id).where(
                    Character.current_location_id.is_distinct_from(str(target_location_id)),
                    Character.entity_id != (campaign.player_character_id or ""),
                )),
            ))
        else:
            target_scene = await self._scenes.create(
                campaign_id,
                SceneCreate(
                    title=self._scene_title(source_scene, plan, resolved_location, campaign_locations),
                    location_id=target_location_id,
                    location_description=None,
                ),
            )
        await self._state.inherit_transition_state(
            source_scene_id,
            target_scene.id,
            time_after=plan.time_after,
        )

        carried_ids = await self._participants_to_carry(
            campaign_id,
            campaign.player_character_id,
            source_scene_id,
            plan,
            preserve_unlisted_focus=trigger_turn_id is not None,
        )
        for participant_id in carried_ids:
            await self._scenes.add_participant(
                target_scene.id,
                participant_id,
                allow_movement=True,
            )

        resident_ids = await self._known_residents_at_location(
            campaign_id,
            target_location_id,
        )
        for participant_id in resident_ids:
            if participant_id in carried_ids:
                continue
            await self._scenes.add_participant(
                target_scene.id,
                participant_id,
                allow_movement=False,
            )

        target_scene = (
            await SceneLifecycleService(self._session).activate(
                campaign_id,
                target_scene.id,
            )
        ).scene

        transition_id = uuid4()
        row = SceneTransition(
            id=str(transition_id),
            campaign_id=str(campaign_id),
            source_scene_id=(str(source_scene_id) if source_scene_id else None),
            target_scene_id=str(target_scene.id),
            trigger_turn_id=(str(trigger_turn_id) if trigger_turn_id else None),
            transition_type=plan.transition_type,
            status="prepared",
            source_location_id=(
                str(source_location_id) if source_location_id else None
            ),
            target_location_id=(
                str(target_location_id) if target_location_id else None
            ),
            elapsed_time=plan.elapsed_time,
            time_after=plan.time_after,
            reason=plan.reason,
            detector="turn_planner",
            target_reused=reused_id is not None,
            previous_time_label=previous_time_label,
            previous_time_order=previous_time_order,
        )
        self._session.add(row)
        await self._session.flush()
        await self._bridges.create_for_transition(
            campaign_id,
            transition_id,
            source_scene_id,
            target_scene.id,
            reason=plan.reason,
            requested_summary=plan.bridge_summary,
            carryover_goals=plan.carryover_goals,
            unresolved_threads=plan.unresolved_threads,
        )
        return self._to_applied(row, target_scene)

    async def _apply_action_sequence(
        self,
        campaign_id: UUID,
        source_scene_id: UUID | None,
        trigger_turn_id: UUID,
        plan: SceneTransitionPlan,
    ) -> AppliedSceneTransition:
        from app.services.action_sequence_executor import ActionSequenceExecutor

        sequence_plan = ActionSequencePlan.model_validate(plan.sequence_payload)
        sequence_plan = await self._collapse_unauthorized_route_media(
            sequence_plan,
            trigger_turn_id,
        )
        execution = await ActionSequenceExecutor(self._session).execute(
            campaign_id,
            source_scene_id,
            trigger_turn_id,
            sequence_plan,
            route_discovery_turn_id=trigger_turn_id,
        )
        if not execution.final_scene_id:
            raise ValueError("Compound action sequence has no final scene")
        target_scene = await self._scenes.get_by_id(execution.final_scene_id)
        if not target_scene:
            raise ValueError("Compound action final scene not found")

        source_location_id = (
            await self._scenes.get_location_id(source_scene_id)
            if source_scene_id
            else None
        )
        target_location_id = await self._scenes.get_location_id(
            execution.final_scene_id
        )
        row = SceneTransition(
            id=str(uuid4()),
            campaign_id=str(campaign_id),
            source_scene_id=(str(source_scene_id) if source_scene_id else None),
            target_scene_id=str(execution.final_scene_id),
            trigger_turn_id=str(trigger_turn_id),
            transition_type="action_sequence",
            status="prepared",
            source_location_id=(
                str(source_location_id) if source_location_id else None
            ),
            target_location_id=(
                str(target_location_id) if target_location_id else None
            ),
            elapsed_time=None,
            time_after=None,
            reason=sequence_plan.summary or "Ordered player action sequence",
            detector="compound_action_executor",
        )
        self._session.add(row)
        await self._session.flush()
        plan.execution_report = execution.model_dump(mode="json")
        return self._to_applied(row, target_scene, execution)

    async def _collapse_unauthorized_route_media(
        self,
        sequence_plan: ActionSequencePlan,
        trigger_turn_id: UUID,
    ) -> ActionSequencePlan:
        """Remove model-added path segments when the human authorized one final destination.

        A compound plan may describe stairs/corridors as extra movement steps even though the
        player committed to one destination. Compare every typed movement destination against the
        persisted human-input authorizer. Collapse only the unambiguous case of a movement-only
        sequence with exactly one authorized destination; explicit multi-destination plans and
        mixed action sequences remain untouched.
        """
        movement_indices = [
            index
            for index, step in enumerate(sequence_plan.steps)
            if step.action_type == "movement"
            and step.transition.required
            and step.transition.transition_type == "location_transition"
        ]
        if len(movement_indices) < 2 or len(movement_indices) != len(sequence_plan.steps):
            return sequence_plan

        # Missing actions and destination repair belong to semantic planning. Never infer
        # replacement endpoints here: a lexical mention may be an origin, an alias, or an
        # unrelated place. Reusing a step with another endpoint also invalidates its outcome,
        # preconditions and destination profile. This boundary can only filter route media.

        decisions = []
        for index in movement_indices:
            destination = sequence_plan.steps[index].transition.destination_location
            decisions.append(
                await self.authorize_destination(trigger_turn_id, destination)
            )
        authorized = [
            index
            for index, decision in zip(movement_indices, decisions)
            if decision.applicable and decision.authorized
        ]
        # A named destination that the player mentioned but is not allowed to reach
        # must remain in the sequence so the executor can record a blocked step. Only
        # discard destinations absent from the input altogether: those are the model's
        # route-media additions (corridor/stairs/etc.), not player commitments.
        unauthorized_named = [
            decision
            for decision in decisions
            if decision.applicable and not decision.authorized
        ]
        if len(authorized) != 1 or unauthorized_named:
            return sequence_plan

        keep_index = authorized[0]
        return sequence_plan.model_copy(
            update={"steps": [sequence_plan.steps[keep_index]]}
        )

    async def mark_applied(self, transition_id: UUID) -> bool:
        row = await self._session.get(SceneTransition, str(transition_id))
        if not row:
            return False
        if row.status == "prepared" and row.detector == "compound_action_executor":
            sequence = await self._sequence_for_transition(row)
            if not sequence:
                return False
            from app.services.action_sequence_executor import ActionSequenceExecutor

            if not await ActionSequenceExecutor(self._session).mark_applied(
                UUID(sequence.id)
            ):
                return False
        if row.status == "prepared":
            row.status = "applied"
            await self._bridges.mark_status(transition_id, "applied")
            await self._session.flush()
        return row.status == "applied"

    async def rollback_transition(self, transition_id: UUID) -> bool:
        """Compensate a prepared transition after failed/cancelled narration."""
        row = await self._session.get(SceneTransition, str(transition_id))
        if not row:
            return False
        if row.status in {"rolled_back", "undone"}:
            return True
        if row.status != "prepared":
            return False

        if row.detector == "compound_action_executor":
            sequence = await self._sequence_for_transition(row)
            if not sequence:
                return False
            from app.services.action_sequence_executor import ActionSequenceExecutor

            if not await ActionSequenceExecutor(self._session).rollback_prepared(
                UUID(sequence.id)
            ):
                return False
            row.status = "rolled_back"
            row.undone_at = datetime.utcnow()
            await self._session.flush()
            return True

        campaign_id = UUID(row.campaign_id)
        if row.source_scene_id:
            await self._restore_scene_participant_locations(
                UUID(row.source_scene_id)
            )
            await SceneLifecycleService(self._session).activate(
                campaign_id,
                UUID(row.source_scene_id),
            )
        else:
            campaign = await self._session.get(Campaign, row.campaign_id)
            if campaign:
                campaign.current_scene_id = None
                if campaign.player_character_id:
                    player = await self._session.get(
                        Character,
                        campaign.player_character_id,
                    )
                    if player:
                        player.current_location_id = None

        await release_transition_target(self._session, row)
        row.status = "rolled_back"
        row.undone_at = datetime.utcnow()
        await self._bridges.mark_status(transition_id, "rolled_back")
        await self._session.flush()
        return True

    async def _sequence_for_transition(
        self,
        transition: SceneTransition,
    ) -> ActionSequence | None:
        if not transition.trigger_turn_id:
            return None
        return (
            await self._session.execute(
                select(ActionSequence).where(
                    ActionSequence.campaign_id == transition.campaign_id,
                    ActionSequence.trigger_turn_id == transition.trigger_turn_id,
                )
            )
        ).scalar_one_or_none()

    async def _require_existing_route(
        self,
        campaign_id: UUID,
        source_location_id: UUID | None,
        target_location_id: UUID | None,
    ) -> None:
        if not source_location_id or not target_location_id:
            return
        if source_location_id == target_location_id:
            return
        exits = await self._state.list_exits(
            campaign_id,
            source_location_id,
            include_hidden=True,
        )
        if not exits:
            raise ValueError(
                "Player destination is unresolved; an existing route is required"
            )
        # When other exits exist, let SceneStateService report its normal
        # not-an-available-exit / inactive / undiscovered diagnostic. This keeps
        # structural blockers precise while still preventing empty-graph discovery.

    async def _resolve_existing_location(
        self,
        campaign_id: UUID,
        source_location_id: UUID | None,
        destination: str,
    ):
        """Resolve destination identity from structural routes before global text matching.

        A direct exit is stronger evidence than model-authored word order or number spelling. The
        route-local comparison is intentionally conservative and must resolve to exactly one target;
        it never performs campaign-global fuzzy merging.
        """
        clean_destination = " ".join(destination.split())
        if not clean_destination:
            return None
        display_destination = display_location_name(clean_destination)
        locations = await self._locations.list_by_campaign(campaign_id)
        by_id = {location.id: location for location in locations}

        if source_location_id:
            exits = await self._state.list_exits(
                campaign_id,
                source_location_id,
                include_hidden=True,
            )
            matched_ids: set[UUID] = set()
            other_exit_ids: set[UUID] = set()
            for exit_row in exits:
                target = by_id.get(exit_row.to_location_id)
                if target is None:
                    continue
                if target.id != source_location_id:
                    other_exit_ids.add(target.id)
                candidates = [
                    target.canonical_name,
                    *target.aliases,
                    exit_row.to_location_name,
                    exit_row.label,
                    display_location_name(target.canonical_name),
                ]
                if any(
                    same_location_reference(needle, candidate)
                    for needle in (clean_destination, display_destination)
                    for candidate in candidates
                    if candidate
                ):
                    matched_ids.add(target.id)
                # A control model may serialize an exit label together with the current
                # location, for example "Коридор, Комната Кая". The whole string is not a
                # canonical location name, but an individual route segment can be authoritative
                # when it matches this source scene's unique exit.
                # Commas are the model's route-list delimiter. An em dash is intentionally not
                # split here: it is also a legitimate hierarchy/description separator in a
                # canonical location name (e.g. an outside area with a nested street), and
                # treating its middle segment as an exit would collapse distinct locations.
                route_segments = [
                    segment.strip(" ,—-")
                    for segment in clean_destination.split(",")
                    if segment.strip(" ,—-")
                ]
                if len(route_segments) > 1 and any(
                    same_location_reference(segment, candidate)
                    for segment in route_segments
                    for candidate in candidates
                    if candidate
                ):
                    matched_ids.add(target.id)
            if len(matched_ids) == 1:
                matched = by_id[next(iter(matched_ids))]
                if matched.id != source_location_id:
                    return matched
            elif len(matched_ids) > 1:
                raise ValueError(
                    "Player destination matches multiple existing routes"
                )
            # Planner often names the current place (or a "label -> current" path) when the
            # player asked to return. One unique outbound exit is the only legal rewrite.
            if (
                len(other_exit_ids) == 1
                and is_route_labeled_location_name(clean_destination)
            ):
                current = by_id.get(source_location_id)
                current_names = [
                    getattr(current, "canonical_name", None),
                    display_location_name(getattr(current, "canonical_name", None)),
                    *list(getattr(current, "aliases", None) or []),
                ]
                refers_to_current = any(
                    same_location_reference(needle, candidate)
                    for needle in (clean_destination, display_destination)
                    for candidate in current_names
                    if candidate
                )
                if refers_to_current:
                    return by_id[next(iter(other_exit_ids))]

        return self._match_location(locations, display_destination) or self._match_location(
            locations,
            clean_destination,
        )

    async def _resolve_or_create_location(
        self,
        campaign_id: UUID,
        destination: str,
        parent_name: str | None,
        profile: str | None = None,
        resident_role: str | None = None,
    ) -> tuple[UUID, bool]:
        clean_destination = display_location_name(" ".join(destination.split()))
        if not clean_destination:
            raise ValueError("Destination location is empty")

        locations = await self._locations.list_by_campaign(campaign_id)
        match = self._match_location(locations, clean_destination)
        if match:
            return match.id, False

        parent_id = None
        if parent_name:
            parent = self._match_location(
                locations,
                " ".join(parent_name.split()),
            )
            if parent:
                parent_id = parent.id

        created = await self._locations.create(
            campaign_id,
            LocationCreate(
                canonical_name=clean_destination,
                description=profile,
                parent_location_id=parent_id,
                custom_fields={
                    "created_by": "turn_planner",
                    **({"profile_source": "turn_planner_destination_profile"} if profile else {}),
                    **({"resident_role": resident_role} if resident_role else {}),
                },
            ),
        )
        return created.id, True

    @staticmethod
    def _match_location(locations, name: str):
        needle = name.casefold()
        for location in locations:
            if location.canonical_name.casefold() == needle:
                return location
            if any(alias.casefold() == needle for alias in location.aliases):
                return location
        return None

    async def _scene_at(self, campaign_id, source_scene_id, source_location_id, target_location_id):
        """Keep the *current* scene for in-place time/focus transitions only.

        The physical Location is persistent, but every departure-and-return must
        have a fresh Scene: an old scene's participants, working-memory theses,
        title and world-time are a historical snapshot, NOT current reality.
        Reusing an old scene led to F-16 (QA-209): a book and an NPC both
        reappeared in a place they had left, without any event.
        """
        if target_location_id is None:
            return None
        return (
            source_scene_id
            if source_scene_id is not None and source_location_id == target_location_id
            else None
        )

    async def _participants_to_carry(
        self,
        campaign_id: UUID,
        player_character_id: str | None,
        source_scene_id: UUID | None,
        plan: SceneTransitionPlan,
        *,
        preserve_unlisted_focus: bool = False,
    ) -> list[UUID]:
        selected: list[UUID] = []
        if player_character_id:
            selected.append(UUID(player_character_id))
        if not source_scene_id:
            return selected

        result = await self._session.execute(
            select(Entity)
            .join(SceneParticipant, SceneParticipant.entity_id == Entity.id)
            .where(
                SceneParticipant.scene_id == str(source_scene_id),
                Entity.campaign_id == str(campaign_id),
                Entity.entity_type == "character",
            )
        )
        present = result.scalars().all()
        requested = {name.casefold() for name in plan.carry_participants}
        # A top-level focus transition may intentionally preserve the current
        # conversational roster.  Sequence steps are executed through this
        # same method with no trigger turn; treating their default focus
        # transition as "everyone follows" leaks unrelated NPCs across a
        # movement boundary.  The explicit trigger is the typed ownership
        # boundary between those two execution paths.
        carry_all = (
            preserve_unlisted_focus
            and plan.transition_type == "focus_transition"
            and not requested
        )
        for entity in present:
            entity_id = UUID(entity.id)
            if entity_id in selected:
                continue
            try:
                aliases = json.loads(entity.aliases or "[]")
            except (TypeError, json.JSONDecodeError):
                aliases = []
            names = {entity.canonical_name.casefold()}
            names.update(str(alias).casefold() for alias in aliases)
            if carry_all or names & requested:
                selected.append(entity_id)
        return selected

    async def _known_residents_at_location(
        self,
        campaign_id: UUID,
        location_id: UUID | None,
    ) -> list[UUID]:
        """Restore previously presented characters that still physically occupy the target.

        ``current_location_id`` alone is not enough: a character may exist in the world without
        ever having been presented to the player. Requiring a previous SceneParticipant row at the
        same physical location preserves revisit continuity without exposing hidden population.
        """
        if location_id is None:
            return []
        result = await self._session.execute(
            select(Entity.id)
            .join(Character, Character.entity_id == Entity.id)
            .join(SceneParticipant, SceneParticipant.entity_id == Entity.id)
            .join(
                SceneLocationLink,
                SceneLocationLink.scene_id == SceneParticipant.scene_id,
            )
            .where(
                Entity.campaign_id == str(campaign_id),
                Entity.entity_type == "character",
                Character.current_location_id == str(location_id),
                SceneLocationLink.location_id == str(location_id),
            )
            .distinct()
            .order_by(Entity.canonical_name)
        )
        return [UUID(value) for value in result.scalars().all()]

    async def _restore_scene_participant_locations(self, scene_id: UUID) -> None:
        location_id = await self._scenes.get_location_id(scene_id)
        if not location_id:
            return
        participant_ids = await self._scenes.get_participants(scene_id)
        for participant_id in participant_ids:
            character = await self._session.get(Character, str(participant_id))
            if character:
                character.current_location_id = str(location_id)
        await self._session.flush()

    @staticmethod
    def _scene_title(
        source_scene: Scene | None,
        plan: SceneTransitionPlan,
        resolved_location=None,
        campaign_locations=None,
    ) -> str:
        if plan.transition_type == "location_transition":
            resolved_name = ""
            if resolved_location is not None:
                resolved_name = (
                    display_location_name(resolved_location.canonical_name)
                    or resolved_location.canonical_name
                )
            if plan.scene_title:
                titled = display_location_name(plan.scene_title)
                if titled and resolved_location is not None and campaign_locations:
                    conflict = SceneTransitionExecutor._match_location(
                        campaign_locations,
                        titled,
                    )
                    if (
                        conflict is not None
                        and conflict.id != resolved_location.id
                    ):
                        return resolved_name or titled
                return titled
            return resolved_name or "Новая локация"
        if plan.scene_title:
            return display_location_name(plan.scene_title)
        source_title = source_scene.title if source_scene else "Сцена"
        if plan.transition_type == "time_transition":
            marker = plan.time_after or plan.elapsed_time or "позже"
            return f"{source_title} — {marker}"
        return f"{source_title} — новый фокус"

    @staticmethod
    def _to_applied(
        row: SceneTransition,
        scene: SceneRead,
        action_sequence: ActionSequenceExecution | None = None,
    ) -> AppliedSceneTransition:
        return AppliedSceneTransition(
            scene=scene,
            source_scene_id=(
                UUID(row.source_scene_id) if row.source_scene_id else None
            ),
            target_scene_id=UUID(row.target_scene_id),
            source_location_id=(
                UUID(row.source_location_id) if row.source_location_id else None
            ),
            target_location_id=(
                UUID(row.target_location_id) if row.target_location_id else None
            ),
            transition_id=UUID(row.id),
            status=row.status,
            action_sequence=action_sequence,
        )


async def release_transition_target(session: AsyncSession, transition: SceneTransition) -> None:
    """Undo abandons only a scene the transition created; a reused scene gets its clock back."""
    if transition.target_reused:
        runtime = await session.get(SceneRuntimeState, transition.target_scene_id)
        if runtime:
            runtime.world_time_label = transition.previous_time_label
            if transition.previous_time_order is not None:
                runtime.world_time_order = transition.previous_time_order
        return
    target = await session.get(Scene, transition.target_scene_id)
    if target:
        target.status = "abandoned"
