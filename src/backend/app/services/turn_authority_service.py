from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.db.truth_engine_table import TruthEventRecord, WorldThread
from app.models.truth_engine import CLOSED_THREAD_STATUSES

from app.db.repositories.campaign_repo import CampaignRepository
from app.db.repositories.campaign_setup_repo import CampaignSetupRepository
from app.db.repositories.entity_repo import EntityRepository
from app.models.turn_authority import CastPerson, ExistingNpcArrival, PlannedWorldMove, TurnAuthority
from app.db.tables import Entity, Location
from app.services.entity_identity import identity_key
from app.services.scene_state_service import SceneStateService
from app.services.canon_view import build_canon_view
from app.services.turn_authority_planner import CoordinatedTurnPlan
from app.services.world_momentum_service import WorldMomentumService
from app.services.turn_authority_resolvers import (
    ActorResolver,
    AuthorityResolutionError,
    NpcIntroductionResolver,
)


class TurnAuthorityError(ValueError):
    """The planned turn cannot be represented as one coherent authority object."""


class TurnAuthorityService:
    """Assemble the sole narrator/validator authority from structured state plus the plan.

    Resolution policies for selected actors and NPC introductions live in dedicated collaborators;
    this service owns composition of the final TurnAuthority and its cross-cutting disposition rules.
    """

    def __init__(self, session: AsyncSession):
        self._session = session
        self._campaigns = CampaignRepository(session)
        self._setups = CampaignSetupRepository(session)
        self._entities = EntityRepository(session)
        self._scene_state = SceneStateService(session)
        self._actors = ActorResolver(session)
        self._npc_introductions = NpcIntroductionResolver(session)

    async def _place_frame(self, campaign_id: UUID, location_id: str | None) -> dict:
        """Where the scene stands, from typed containment and exits only (replay15: Ладога from Молога)."""
        if not location_id or not isinstance(self._session, AsyncSession):
            return {}
        chain, cursor = [], location_id
        while cursor and len(chain) < 6:
            row = (await self._session.execute(
                select(Entity.canonical_name, Entity.description, Location.geography, Location.parent_location_id)
                .join(Location, Location.entity_id == Entity.id).where(Entity.id == cursor))).first()
            if row is None:
                break
            chain.insert(0, {"name": row[0], "profile": (row[2] or row[1] or "")[:300]})
            cursor = row[3]
        exits = await self._scene_state.list_exits(campaign_id, UUID(location_id))
        return {"location_id": location_id, "here_inside_out": chain,
                "reachable_from_here": sorted({e.to_location_name for e in exits})}

    async def build(
        self,
        *,
        campaign_id: UUID,
        trigger_turn_id: UUID,
        player_input: str,
        source_scene_id: UUID | None,
        target_scene_id: UUID | None,
        plan: CoordinatedTurnPlan | None,
        acting_character_id: UUID | None,
    ) -> TurnAuthority:
        campaign = await self._campaigns.get_by_id(campaign_id)
        if not campaign:
            raise TurnAuthorityError("Campaign not found while building turn authority")

        player = (
            await self._entities.get_character(campaign.player_character_id)
            if campaign.player_character_id
            else None
        )
        # Focused contract tests construct the assembler with __new__ and inject repository doubles.
        # Keep collaborators lazily composable without putting their policy back into this service.
        actor_resolver = getattr(self, "_actors", None) or ActorResolver(self._session)
        selected_actor_id = await actor_resolver.resolve_id(
            trigger_turn_id,
            acting_character_id,
        )
        selected_actor = (
            await self._entities.get_character(selected_actor_id) if selected_actor_id else None
        )

        effective_scene_id = target_scene_id or source_scene_id
        target_state = (
            await self._scene_state.get(campaign_id, effective_scene_id) if effective_scene_id else None
        )
        source_state = target_state if source_scene_id == effective_scene_id else (
            await self._scene_state.get(campaign_id, source_scene_id, physical_only=True)
            if source_scene_id else None
        )

        plot_source = getattr(target_state, "active_conflict", None)
        if (
            not plot_source and effective_scene_id and plan
            and callable(getattr(getattr(self, "_session", None), "execute", None))
        ):
            # The scene's latest open TE2 thread, by id and event order, never by note priority text.
            plot_source = await self._session.scalar(
                select(WorldThread.summary)
                .join(TruthEventRecord, TruthEventRecord.event_id == WorldThread.opened_by_event_id)
                .where(WorldThread.campaign_id == str(campaign_id),
                       WorldThread.scene_id == str(effective_scene_id),
                       WorldThread.status.not_in(CLOSED_THREAD_STATUSES))
                .order_by(TruthEventRecord.sequence.desc())
                .limit(1)
            )

        world_move = None
        deadlines = []
        momentum = WorldMomentumService(self._session)
        window = plan.phase_window if plan else None
        schedule = []
        if plan and effective_scene_id and (
            window or plan.reviewed_deadlines or (plan.world_move and plan.world_move.deadline_id)
        ):
            schedule = await momentum.scheduled_deadlines(campaign_id)
        if (window and target_state and plan.resolution not in {"failure", "uncertain"}
                and not plan.narration_policy.pending_player_choice):
            steps = (plan.scene_transition.execution_report or {}).get("steps", [])
            deadlines = await momentum.reached_deadlines(
                campaign_id, trigger_turn_id, window, target_state.world_time_label, schedule,
                multiple_steps=sum(bool(step.get("transition_id")) for step in steps) > 1,
            )
        if plan and plan.world_move and effective_scene_id:
            candidate = plan.world_move
            if candidate.deadline_id:
                matches = [
                    d for d in schedule
                    if d["deadline_id"] == str(candidate.deadline_id)
                    and candidate.kind == "deadline" and not candidate.actor_id
                    and candidate.source == d["source"] and candidate.outcome == d["outcome"]
                    and candidate.dispatches == PlannedWorldMove(**d).dispatches
                    and candidate.due_phase == d["due_phase"]
                    and (candidate.due_event.model_dump() if candidate.due_event else None) == d.get("due_event")
                ]
            else:
                matches = [
                    source for source in await momentum.threads(campaign_id, effective_scene_id)
                    if not source.get("deadline_id") and not source.get("waiting_for_deadline_id")
                    and (source.get("te2_thread_id") == str(candidate.thread_id)
                         if candidate.thread_id else
                         not source.get("meeting_location_id")
                         and source["source"].casefold().strip() == candidate.source.casefold().strip())
                    and str(source["actor_id"] or "") == str(candidate.actor_id or "")
                ]
            meeting = matches[0].get("meeting_location_id") if matches else None
            if meeting and candidate.kind in {"arrival", "npc_move"}:
                # An arrival at the agreed place uses the same typed movement and undo as a departure.
                destination = (target_state.location_id if target_state else None) if (
                    candidate.kind == "arrival") else candidate.destination_location_id
                candidate = candidate.model_copy(update={
                    "kind": "npc_move", "origin_location_id": UUID(matches[0]["actor_location_id"]),
                    "destination_location_id": destination,
                })
            # Only an NPC kind acts through the thread's actor; other kinds move nobody.
            actor_ok = (
                candidate.actor_id is not None
                if candidate.kind in {"npc_action", "npc_move"}
                else candidate.destination_location_id is None
            )
            route_ok = candidate.kind != "npc_move"
            if candidate.kind == "npc_move" and candidate.destination_location_id:
                route_ok = any(
                    str(candidate.destination_location_id) == edge["destination_location_id"]
                    for match in matches
                    for edge in match.get("available_destinations", [])
                ) and (
                    target_state is not None
                    and (meeting is not None or candidate.destination_location_id != target_state.location_id)
                    and (plan.world_move.kind != "arrival" or str(candidate.destination_location_id) == meeting)
                )
            event_due = candidate.deadline_id is not None and candidate.due_event is not None
            clock_ok = (
                candidate.kind != "deadline" or event_due or (
                    candidate.due_phase is not None
                    and target_state is not None
                    and SceneStateService.normalize_day_part(
                        target_state.world_time_label
                    ) == candidate.due_phase
                )
            )
            previously_fired = (
                await momentum.deadline_already_triggered(
                    campaign_id, candidate.source,
                )
                if matches and candidate.kind == "deadline" and not candidate.deadline_id and clock_ok
                else False
            )
            if (
                matches and actor_ok and route_ok and clock_ok and not previously_fired
                and (event_due or candidate.outcome in plan.observable_consequences)
                and plan.resolution not in {"failure", "uncertain"}
                and not plan.narration_policy.pending_player_choice
            ):
                world_move = candidate

        # A clock proposal is advisory. Only executed phases supply the ordered receipts.
        if window and world_move and world_move.deadline_id and world_move.due_phase:
            world_move = None

        present_names = list(target_state.participant_names) if target_state else []
        present_keys = {identity_key(value) for value in present_names}

        actor = selected_actor
        effective_actor_id = selected_actor_id
        # The protagonist is controlled by the human. A routed /talk target or
        # stale actor provenance must never grant the protagonist an NPC beat:
        # beat validation expects third-person NPC prose, while the protagonist
        # is narrated in second person and cannot take autonomous actions.
        if actor and actor.id == campaign.player_character_id:
            actor = None
            effective_actor_id = None
        if actor and target_state and actor.id not in target_state.participant_ids:
            actor = None
            effective_actor_id = None

        executed_steps = (
            (plan.scene_transition.execution_report or {}).get("steps", []) if plan else []
        )
        _, completed_indices = TurnAuthority.action_coverage(executed_steps)

        if (plan and plan.reviewed_deadlines and not plan.narration_policy.pending_player_choice
                and plan.resolution not in {"failure", "uncertain"}):
            # Match the whole frozen agreement, including the trigger and consequence.
            # A schedule slot may have changed or fired since intent resolution.
            pending = {d["deadline_id"]: d for d in schedule if d.get("due_event")}
            for reviewed in plan.reviewed_deadlines:
                due = pending.get(str(reviewed.deadline_id))
                if (due and reviewed.trigger_actions and completed_indices.issuperset(reviewed.trigger_actions)
                        and (not world_move or world_move.deadline_id != reviewed.deadline_id)
                        and reviewed == PlannedWorldMove(**due, trigger_actions=reviewed.trigger_actions)):
                    deadlines.append(reviewed)
                    del pending[str(reviewed.deadline_id)]

        def prerequisite_completed(effect) -> bool:
            return effect.after_action_index is None or effect.after_action_index in completed_indices

        introductions = [
            npc for npc in (plan.npc_introductions if plan else [])
            if prerequisite_completed(npc)
        ]
        planned_response = plan.addressed_response if plan else None
        if planned_response and not prerequisite_completed(planned_response):
            planned_response = None
        # Always resolved: an unfilled resident slot authorizes its keeper even when the plan
        # introduces nobody (B9 T4: the post office's clerk spoke as an absent character).
        npc_resolver = getattr(self, "_npc_introductions", None) or NpcIntroductionResolver(self._session)
        try:
            npc_resolution = await npc_resolver.resolve(
                campaign_id=campaign_id,
                introductions=introductions,
                present_names=present_names,
                target_location_id=(target_state.location_id if target_state else None),
                addressee=(planned_response.speaker_name
                           if planned_response and not planned_response.speaker_id else None),
            )
        except AuthorityResolutionError as exc:
            raise TurnAuthorityError(str(exc)) from exc

        present_names = list(npc_resolution.present_names)
        if world_move and world_move.kind == "arrival" and not world_move.actor_id and not any(
            npc.arrives for npc in npc_resolution.new_introductions
        ):
            world_move = None  # A stranger walks in only as a typed newcomer, never as prose alone.
        if world_move is None and deadlines:
            world_move = deadlines.pop(0)
        if world_move and world_move.kind == "arrival" and world_move.actor_id:
            # The thread's own person (e.g. the one sent for) is who the world brings here.
            arriving = await self._session.get(Entity, str(world_move.actor_id))
            if (arriving and world_move.actor_id not in getattr(target_state, "participant_ids", ())
                    and not any(a.entity_id == world_move.actor_id for a in npc_resolution.existing_arrivals)):
                npc_resolution.existing_arrivals.append(ExistingNpcArrival(
                    entity_id=world_move.actor_id, canonical_name=arriving.canonical_name,
                    reason=world_move.source[:500]))
                present_names.append(arriving.canonical_name)
        if (world_move and world_move.kind == "npc_move" and target_state
                and world_move.destination_location_id == target_state.location_id):
            present_names.append(matches[0]["actor_name"])
        present_keys = {identity_key(value) for value in present_names}
        # A typed trip leaves people at its source: they share the steps before departure.
        departure_cast = {}
        if source_state and target_state and source_state.location_id != target_state.location_id:
            departure_cast = {
                ref: name for ref, name in zip(source_state.participant_ids, source_state.participant_names)
                if ref not in target_state.participant_ids
            }
        left_behind = list(departure_cast.values())
        all_characters = await self._entities.list_by_campaign(
            campaign_id,
            entity_type="character",
        )
        all_characters = [entity for entity in all_characters
                          if getattr(entity, "status", "active") != "inactive"]
        absent_names = [
            entity.canonical_name
            for entity in all_characters
            if identity_key(entity.canonical_name) not in present_keys
            and entity.canonical_name not in left_behind
        ]

        # They have no entity row until materialization but are already known
        # to be absent in this turn's narrator and validator frames.
        absent_names.extend(npc.canonical_name for npc in npc_resolution.new_introductions if npc.offscreen)

        # The answer stays with its original speaker. No destination beat or arrival is granted.
        findings = list(plan.information_results) if plan else []
        if (plan and plan.speech_before_travel and planned_response
                and planned_response.after_action_index is None
                and planned_response.speaker_id in departure_cast):
            speaker = planned_response.speaker_id
            findings = [
                r.model_copy(update={"before_departure": True, "speaker_name": departure_cast[speaker]})
                if r.source == "witness" and r.speaker_id == speaker else r
                for r in findings
            ]

        if plan and plan.speech_before_travel:
            findings = [
                r.model_copy(update={"before_departure": True})
                if r.source == "witness" and r.witness_actor is not None
                and r.speaker_id in departure_cast else r
                for r in findings
            ]

        planned_disposition = plan.scene_disposition if plan else "stay"
        disposition = (
            "actor_turn"
            if actor is not None and planned_disposition == "stay"
            else planned_disposition
        )
        transition_type = "none"
        if plan and plan.scene_transition.required:
            transition_type = plan.scene_transition.transition_type
        if plan and disposition == "sequence":
            transition_type = "action_sequence"

        executed_sequence = None
        if plan and plan.scene_transition.execution_report:
            executed_sequence = dict(plan.scene_transition.execution_report)
        elif plan and plan.action_sequence.steps:
            executed_sequence = {
                "status": "planned_not_executed",
                "planned": plan.action_sequence.model_dump(mode="json"),
            }

        current_location_id = str(target_state.location_id) if target_state and target_state.location_id else None
        ids = set(getattr(target_state, "participant_ids", ()))
        ids.update(a.entity_id for a in npc_resolution.existing_arrivals)
        if (world_move and world_move.kind == "npc_move" and target_state
                and world_move.destination_location_id == target_state.location_id):
            ids.add(world_move.actor_id)
        cast = [CastPerson.from_entity(e, before_departure=e.id not in ids)
                for e in all_characters if e.id in ids or e.id in departure_cast]
        authority = TurnAuthority(
            physical_cast=cast if target_state else None,
            place_frame=await self._place_frame(campaign_id, current_location_id),
            campaign_id=campaign_id,
            trigger_turn_id=trigger_turn_id,
            player_character_id=campaign.player_character_id,
            player_character_name=(player.canonical_name if player else None),
            acting_character_id=effective_actor_id,
            acting_character_name=(actor.canonical_name if actor else None),
            player_input=player_input,
            narrative_person=await self._setups.narrative_person(campaign_id),
            source_scene_id=source_scene_id,
            target_scene_id=effective_scene_id,
            scene_disposition=disposition,
            transition_type=transition_type,
            source_location_id=source_state.location_id if source_state else None,
            source_location_path=(list(source_state.location_path) if source_state else []),
            target_location_path=(list(target_state.location_path) if target_state else []),
            scene_time=getattr(target_state, "world_time_label", None),
            present_character_names=present_names,
            character_aliases={
                entity.canonical_name: entity.aliases for entity in all_characters
                if getattr(entity, "aliases", None)
                and (identity_key(entity.canonical_name) in present_keys or entity.canonical_name in left_behind)
            },
            known_absent_character_names=absent_names,
            present_before_departure=left_behind,
            allowed_new_npcs=npc_resolution.new_introductions,
            allowed_new_items=(
                [
                    item for item in plan.item_introductions
                    if item.after_action_index in completed_indices
                    or (item.after_action_index is None and not (
                        plan.resolution in {"failure", "uncertain"}
                        or (executed_steps and not completed_indices)
                    ))
                ] if plan else []
            ),
            allowed_existing_npc_arrivals=npc_resolution.existing_arrivals,
            allowed_new_places=(list(plan.place_introductions)
                                if plan and plan.resolution not in {"failure", "uncertain"} else []),
            object_names=(list(target_state.object_names) if target_state else []),
            world_move=world_move,
            additional_deadlines=deadlines,
            resolution=(plan.resolution if plan else "conversation"),
            identity_reveal_requested=(
                bool(plan and (plan.personal_name_revealed or plan.identity_reveal_requested))
            ),
            dramatic_mode=(plan.narration_policy.dramatic_mode if plan else "calm"),
            observable_consequences=(
                [
                    value for value in plan.observable_consequences
                    if not (plan.world_move and plan.world_move != world_move and value == plan.world_move.outcome)
                ] if plan else []
            ),
            information_results=findings,
            character_beats=(list(plan.character_beats) if plan else []),
            addressed_response=(
                planned_response.model_copy(deep=True)
                if planned_response
                else None
            ),
            narration_guidance=(list(plan.narration_guidance) if plan else []),
            protected_player_decisions=(
                list(plan.narration_policy.protected_player_decisions) if plan else []
            ),
            pending_player_choice=(plan.narration_policy.pending_player_choice if plan else None),
            # Independent developments are permitted ONLY from an established
            # conflict. The narrator still cannot materialize a new NPC/item.
            allow_new_complication=bool(
                plan and (
                    world_move is not None
                    or plan.narration_policy.allow_new_complication
                    or (
                        plot_source
                        and plan.resolution not in {"failure", "uncertain"}
                        and not plan.narration_policy.pending_player_choice
                    )
                )
            ),
            complication_source=(
                world_move.source
                if world_move else plan.narration_policy.complication_source
                if plan and plan.narration_policy.allow_new_complication
                else plot_source
                if plan and plot_source and plan.resolution not in {"failure", "uncertain"}
                and not plan.narration_policy.pending_player_choice
                else None
            ),
            action_sequence=executed_sequence,
            world_thread_closures=await WorldMomentumService(self._session).grounded_closures(
                campaign_id, effective_scene_id, plan.world_thread_closures,
            ) if plan and plan.world_thread_closures else [],
            opened_threads=list(plan.opened_threads) if plan else [],
            established_facts=list(plan.established_facts) if plan else [],
            relationship_changes=list(plan.relationship_changes) if plan else [],
            relationship_claims=list(plan.relationship_claims) if plan else [],
            newcomer_item_handoffs=[h for h in plan.newcomer_item_handoffs if prerequisite_completed(h)] if plan else [],
        )

        authority.retain_executed_effects()

        # The beat grant is the single source of NPC response: the /talk listener, else, when the
        # plan marks the player's line as addressed, the addressee the binding step resolved, else
        # the sole present NPC. A new introduction receives its ID when it is materialized.
        npcs = [
            name for name in present_names
            if identity_key(name) != identity_key(authority.player_character_name or "")
        ]
        sole = npcs[0] if len(npcs) == 1 else None
        addressed = bool(plan and plan.addressed_response_requested)
        bound_id = planned_response.speaker_id if planned_response else None
        if actor:
            owner, owner_name = actor, actor.canonical_name
        elif bound_id:
            # The frozen ID may have left during this action sequence. Never
            # move their reply or name reveal to the only remaining bystander.
            eligible = set(getattr(target_state, "participant_ids", ()))
            eligible.update(arrival.entity_id for arrival in npc_resolution.existing_arrivals)
            eligible.discard(campaign.player_character_id)
            owner = next((e for e in all_characters
                          if addressed and e.id == bound_id and e.id in eligible), None)
            owner_name = owner.canonical_name if owner else None
        else:
            owner_name = (npc_resolution.addressee or sole) if addressed else None
            matching = [entity for entity in all_characters
                        if owner_name and entity.id in ids and entity.id != campaign.player_character_id
                        and identity_key(entity.canonical_name) == identity_key(owner_name)]
            owner = matching[0] if len(matching) == 1 else None
            # A not-yet-materialized introduction can keep its designation; only its actual
            # materialization grants the ID. An ambiguous/external label grants no beat.
            if not owner and (matching or not any(
                owner_name and not npc.offscreen and identity_key(npc.canonical_name) == identity_key(owner_name)
                for npc in npc_resolution.new_introductions
            )):
                owner_name = None
        response = authority.addressed_response if owner_name else None
        if bound_id and (not owner or owner.id != bound_id):
            response = None
        update = {
            "beat_owner_id": owner.id if owner else None,
            "beat_owner_name": owner_name,
            "acting_character_id": owner.id if owner else None,
            "acting_character_name": owner_name,
            "addressed_response": (
                response.model_copy(update={
                    "speaker_name": owner_name, "speaker_id": owner.id if owner else None,
                    "request_outcome": response.request_outcome
                    if owner and owner.id == response.speaker_id else None,
                }) if response else None
            ),
        }
        authority = authority.model_copy(update=update)

        if effective_scene_id and callable(getattr(getattr(self, "_session", None), "execute", None)):
            # Graph focus, not recency: who and what is here, plus what this turn's effects touch.
            focus = {str(entity_id) for entity_id in getattr(target_state, "participant_ids", None) or []}
            focus |= {str(item) for item in (current_location_id, campaign.player_character_id) if item}
            focus |= {str(fact.subject_entity_id) for fact in authority.established_facts}
            view = await build_canon_view(self._session, campaign_id, effective_scene_id, focus)
            if view.entries:
                authority = authority.model_copy(update={"canon": view.entries})

        return authority
