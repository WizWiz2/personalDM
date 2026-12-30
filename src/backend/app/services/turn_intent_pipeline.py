from __future__ import annotations

import json
from uuid import UUID, uuid4

from sqlalchemy import func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.repositories.campaign_setup_repo import CampaignSetupRepository
from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.location_repo import LocationRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.scene_location_table import SceneLocationLink
from app.db.tables import Campaign, Character, Entity, Item, Turn
from app.models.addressed_response import AddressedResponse
from app.models.player_intent import ActionOutcomeDecision, PlayerIntentContract, TurnOutcomeDecision
from app.models.turn import ChatMessage
from app.models.turn_authority import PhaseWindow, PlannedWorldMove
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.entity_identity import exact_identity_matches
from app.services.legacy_fact_migration import migrate_legacy_facts
from app.services.legacy_thesis_migration import migrate_legacy_theses
from app.services.outcome_fact_ledger import fact_slot_catalog
from app.services.relationship_ledger import relationship_catalog
from app.services.master_director import (
    apply_moves_to_narration_guidance,
    apply_moves_to_outcome_decision,
    outcome_master_block,
    select_director_moves,
)
from app.services.master_service import MasterService
from app.services.scene_state_service import SceneStateService
from app.services.planning_context import action_reference_catalog
from app.services.player_intent_interpreter import PlayerIntentInterpreter, is_mundane_contract
from app.services.presence_service import PresenceService
from app.services.provider_request_timing import local_span
from app.services.role_model_router import ModelRole, RoleModelRouter
from app.services.turn_authority_planner import CoordinatedTurnPlan
from app.services.turn_outcome_resolver import (
    TurnOutcomeResolver,
    is_pure_ordinary_travel,
    seeks_contact_or_presence,
    solo_physical_presence,
)
from app.services.turn_planner import ActionSequencePlan, PlanContractError, TurnPlanningError
from app.services.world_momentum_service import WorldMomentumService, initiative_input

_INSTALLED = False


def apply_due_deadline(
    decision: TurnOutcomeDecision,
    contract: PlayerIntentContract,
    momentum: dict,
) -> TurnOutcomeDecision:
    """A mutually established deadline expires deterministically at its phase.

    The outcome was frozen in session zero, so no model is authorized to revise
    the consequence. Never erase another successful user outcome to make room.
    """
    due = momentum.get("automatic_deadline")
    phase = next((a.time_after for a in reversed(contract.actions) if a.time_after),
                 contract.time_advance)
    if phase and "scheduled_deadlines" in momentum:
        # Propose a consequence for the requested phase. Authority still requires
        # the executor's actual clock, including a refusal to advance.
        due = next((d for d in momentum["scheduled_deadlines"]
                    if d["due_phase"] == phase), None)
    if contract.pending_player_choice or decision.resolution in {"failure", "uncertain"}:
        return decision
    if phase or due:
        ids = [d["deadline_id"] for d in momentum.get("scheduled_deadlines", ())
               if d.get("due_phase") and d.get("deadline_id")]
        if ids:
            decision = decision.model_copy(update={"phase_window": PhaseWindow(
                initial_phase=SceneStateService.normalize_day_part(momentum.get("world_time_label")),
                deadline_ids=ids,
            )})
    # Keep any independent development. Authority replays the actual clock after the steps.
    if decision.world_move or not isinstance(due, dict):
        return decision
    existing = list(decision.observable_consequences)
    consequence = due["outcome"]
    if consequence not in existing and len(existing) >= 4:
        return decision
    if consequence not in existing:
        existing.append(consequence)
    move = PlannedWorldMove.model_validate(due)
    return decision.model_copy(update={
        "world_move": move,
        "observable_consequences": existing,
        "allow_new_complication": True,
        "complication_source": due["source"],
    })


def _name_forms():
    from app.services.linguistic_intent_analyzer import LinguisticIntentAnalyzer
    pipeline = LinguisticIntentAnalyzer().pipeline
    return lambda name: [{token.text.casefold(), token.lemma_.casefold()} for token in pipeline(name)
                         if not token.is_punct]


class TurnIntentPlanningPipeline:
    """Production planning pipeline with one semantic owner per phase.

    Phase 1 freezes the player's voluntary authority. Phase 2 resolves external outcomes without
    changing that authority. Phase 3 compiles executable structure against world state. No phase may
    send a rejected executable plan back through an unconstrained full-plan rewrite loop.
    """

    def __init__(self, session, router: RoleModelRouter):
        self._session = session
        self._router = router
        self._intent = PlayerIntentInterpreter(router)
        self._outcomes = TurnOutcomeResolver(router)
        self._compiler = ActionPlanCompiler(session)

    async def _destination_cast(self, campaign_id, contract=None, *, roles=None) -> dict[str, dict[str, str]]:
        """Known occupants by location, optionally limited to a frozen route."""
        query = PresenceService.known_occupants(campaign_id)
        if contract is not None:
            targets = {str(a.destination_location_id) for a in contract.actions if a.destination_location_id}
            if not targets:
                return {}
            query = query.where(Character.current_location_id.in_(targets))
        rows = await self._session.execute(query.add_columns(
            func.json_extract(Entity.custom_fields, "$.role")))
        cast: dict[str, dict[str, str]] = {}
        for person, name, location_id, hero, role in rows:
            if person != hero:
                if roles is not None and isinstance(role, str) and role.strip():
                    roles.setdefault(location_id, {})[person] = role
                cast.setdefault(location_id, {})[person] = name
        return cast

    async def _uncast(self, campaign_id, names) -> tuple[str, ...]:
        """Personal names no character carries yet. Each word matches by surface or UD lemma, so
        a surname alone or an inflected form («Белова») is its bearer (replay16 k3, p2)."""
        if not names or not isinstance(self._session, AsyncSession):
            return ()
        forms = _name_forms()
        known = [forms(name) for name in (await self._session.execute(
            select(Entity.canonical_name).where(Entity.campaign_id == str(campaign_id),
                                                Entity.entity_type == "character"))).scalars()]

        def within(short, long):
            return bool(short) and all(any(word & other for other in long) for word in short)

        return tuple(name for name in names if not any(
            within(parts := forms(name), bearer) or within(bearer, parts) for bearer in known))

    async def _without_carried_offscreen(self, campaign_id, decision):
        """An offscreen person whose personal name a character already carries is that character."""
        named = [npc.canonical_name for npc in decision.npc_introductions if npc.sent_for and not npc.temporary_name]
        fresh = set(await self._uncast(campaign_id, named)) if isinstance(self._session, AsyncSession) else set(named)
        return decision.model_copy(update={"npc_introductions": [
            npc for npc in decision.npc_introductions
            if not npc.sent_for or npc.temporary_name or npc.canonical_name in fresh]})

    async def _location_catalog(self, campaign_id) -> tuple[dict[str, str], dict[str, dict]]:
        """Known places for destination binding; current marks where the player is now."""
        locations = [
            place for place in await LocationRepository(self._session).list_by_campaign(campaign_id)
            if place.status != "inactive"
        ]
        names = {str(location.id): location.canonical_name for location in locations}
        ranked_turns = (
            select(
                SceneLocationLink.location_id,
                Turn.id.label("turn_id"),
                func.row_number().over(
                    partition_by=SceneLocationLink.location_id,
                    order_by=(Turn.created_at.desc(), literal_column("turns.rowid").desc()),
                ).label("rank"),
            )
            .join(Turn, Turn.scene_id == SceneLocationLink.scene_id)
            .where(Turn.campaign_id == str(campaign_id), Turn.role == "assistant", Turn.status == "active")
            .subquery()
        )
        openings = dict((await self._session.execute(
            select(ranked_turns.c.location_id, func.substr(Turn.content, 1, 240))
            .join(Turn, Turn.id == ranked_turns.c.turn_id)
            .where(ranked_turns.c.rank == 1)
        )).all())
        current = await SceneRepository(self._session).current_location_id(campaign_id)
        here = str(current) if current else None
        roles = {}
        occupants = await self._destination_cast(campaign_id, roles=roles)
        # Only namesakes add role data to the intent prompt.
        from app.services.custody_identity import namesake_roles
        ambiguous = namesake_roles({k: n for loc in occupants.values() for k, n in loc.items()},
                                   {k: r for loc in roles.values() for k, r in loc.items()})
        roles = {loc: {k: r for k, r in rows.items() if k in ambiguous} for loc, rows in roles.items()}
        exit_labels: dict[str, list[str]] = {}
        if here:
            for route in await self._compiler._state.list_exits(campaign_id, UUID(here)):
                if route.active and route.discovered:
                    exit_labels.setdefault(str(route.to_location_id), []).append(route.label)
        return names, {
            key: {
                "name": location.canonical_name,
                "parent": names.get(str(location.parent_location_id)),
                "description": (location.description or "")[:240],
                "scene_opening": openings.get(key) or "",
                "current": key == here,
                **({"known_occupants": occupants[key]} if key in occupants else {}),
                **({"occupant_roles": roles[key]} if roles.get(key) else {}),
                "exit_labels_from_current": exit_labels.get(key, []),
            }
            for location in locations
            for key in [str(location.id)]
        }

    async def _dialogue_focus(self, campaign_id: UUID, scene_id: UUID, present: set[str]) -> str | None:
        """Offer a continuation, never force it. Ignore stale names and narrator prose."""
        if not present:
            return None
        snapshots = await self._session.execute(
            select(Turn.scene_id, Turn.context_snapshot)
            .where(Turn.campaign_id == str(campaign_id), Turn.role == "assistant",
                   Turn.status == "active")
            .order_by(Turn.created_at.desc(), literal_column("turns.rowid").desc()).limit(2)
        )
        for scene, raw in snapshots:
            if scene != str(scene_id):
                return None
            try:
                snapshot = json.loads(raw or "{}")
                authority = snapshot.get("turn_authority") or {}
                response = authority.get("addressed_response") or {}
                speaker = response.get("speaker_id") or authority.get("beat_owner_id")
                if speaker:
                    return speaker if speaker in present else None
                introduced = (snapshot.get("turn_materialization") or {}).get("introduced_character_ids")
                if introduced:
                    return introduced[0] if len(introduced) == 1 and introduced[0] in present else None
            except (ValueError, TypeError, AttributeError, KeyError):
                return None
        return None

    async def _recent_requests(self, campaign_id: UUID, scene_id: UUID, speaker_id: UUID) -> dict:
        """Only published, active answers from this speaker and scene can supply continuity."""
        request = aliased(Turn)
        rows = (await self._session.execute(
            select(Turn.id, Turn.context_snapshot, request.content)
            .join(request, Turn.parent_turn_id == request.id)
            .where(
                Turn.campaign_id == str(campaign_id), Turn.scene_id == str(scene_id),
                Turn.acting_character_id == str(speaker_id), Turn.role == "assistant", Turn.status == "active",
                request.campaign_id == str(campaign_id), request.role == "user", request.status == "active",
            )
            .order_by(Turn.created_at.desc(), literal_column("turns.rowid").desc()).limit(6)
        )).all()
        recent = {}
        for turn_id, snapshot, player_input in rows:
            try:
                authority = json.loads(snapshot or "{}").get("turn_authority") or {}
                response = AddressedResponse.model_validate(authority.get("addressed_response"))
            except (AttributeError, ValueError, TypeError):
                continue
            if response.speaker_id == speaker_id and response.request_outcome:
                consequences = authority.get("observable_consequences") or []
                recent[turn_id] = {
                    "request": player_input[:300],
                    "decision": response.request_outcome.decision,
                    **({"condition": response.request_outcome.condition}
                       if response.request_outcome.condition else {}),
                    "standalone": response.request_outcome.standalone,
                    "consequences": [line[:240] for line in consequences[:2] if isinstance(line, str)],
                }
        return recent

    async def plan(
        self,
        *,
        campaign_id: UUID,
        user_input: str,
        context_messages,
        selection,
    ) -> tuple[CoordinatedTurnPlan, dict]:
        with local_span("planning.location_catalog"):
            names, catalog = await self._location_catalog(campaign_id)
        empty_cast = solo_physical_presence(context_messages)
        master_service = MasterService(self._session)
        campaign = await self._session.get(Campaign, str(campaign_id)) if isinstance(self._session, AsyncSession) else None
        scene_id = UUID(campaign.current_scene_id) if campaign and campaign.current_scene_id else None
        momentum = None
        dialogue_master = ""
        if not empty_cast and scene_id:
            master = await master_service.get(campaign_id)
            momentum = await WorldMomentumService(self._session).snapshot(
                campaign_id, scene_id, patience=master.resolved.initiative.patience_turns,
            )
            if not (momentum.get("pressure_due") and momentum.get("sources")
                    or momentum.get("automatic_deadline")):
                # Contact seeking does not change the seeded director selection with a companion present.
                moves = select_director_moves(master.resolved, master.state.rhythm, campaign_id=str(campaign_id))
                dialogue_master = outcome_master_block(master.resolved, list(moves.moves))
        present_ids = set(action_reference_catalog(
            [m for m in context_messages if m.role == "system"], "Physically present characters:",
        ))
        focus = await self._dialogue_focus(
            campaign_id, scene_id, present_ids - {str(campaign.player_character_id)},
        ) if scene_id and not empty_cast else None
        contract = await self._intent.interpret(
            selection,
            context_messages,
            user_input,
            location_references=names,
            location_catalog=catalog,
            dialogue_master=dialogue_master,
            dialogue_focus=focus,
        )
        targets = {str(a.destination_location_id) for a in contract.actions if a.destination_location_id}
        destination_cast = {
            key: place["known_occupants"] for key, place in catalog.items()
            if key in targets and place.get("known_occupants")
        }
        known_cast = None
        addressee_id = None
        fact_slots = None
        relations = None
        if isinstance(self._session, AsyncSession):
            await migrate_legacy_facts(self._session, campaign_id)  # once per campaign
            await migrate_legacy_theses(self._session, campaign_id)  # once per campaign
            fact_slots = await fact_slot_catalog(self._session, campaign_id)
            relations = await relationship_catalog(self._session, campaign_id, set(action_reference_catalog(
                context_messages, "Physically present characters:")))
            cast = [entity for entity in await EntityRepository(self._session).list_by_campaign(
                campaign_id, entity_type="character",
            ) if entity.status != "inactive"]
            known_cast = {str(entity.id): entity.canonical_name for entity in cast}
            request_actor_id = contract.addressed_character_id or contract.npc_request_addressee_id
            if request_actor_id is None and len(contract.actions) == 1:
                request_actor_id = contract.actions[0].requested_actor_id
            if request_actor_id is not None:
                matches = [entity for entity in cast if entity.id == request_actor_id]
            else:
                matches = exact_identity_matches(cast, contract.addressed_character_name)
            if len(matches) == 1:
                addressee_id = matches[0].id
                contract = contract.model_copy(update={"addressed_character_name": matches[0].canonical_name})
        persona, director, rhythm_before = await master_service.select_moves_for_turn(
            campaign_id,
            seek_contact=seeks_contact_or_presence(contract),
            empty_companion_cast=empty_cast,
            persist_rhythm=False,
        )

        # A deterministic pacing signal and verified actor goals are fed into
        # the *outcome* resolver. Narrator prose alone cannot move the world.
        if momentum is None:
            momentum = await WorldMomentumService(self._session).snapshot(
                campaign_id, scene_id, patience=persona.initiative.patience_turns,
            ) if isinstance(self._session, AsyncSession) else {
                "sources": [], "pressure_due": False, "quiet_turns": 0,
            }
        world_context = context_messages
        if isinstance(self._session, AsyncSession) and world_context:
            setup = await CampaignSetupRepository(self._session).get(campaign_id)
            if setup and setup.status == "completed":
                agreements = json.dumps({"starting_situation": setup.starting_situation,
                                         "world_summary": setup.world_summary}, ensure_ascii=False)
                first = world_context[0]
                world_context = [ChatMessage(role=first.role, content=first.content
                    + "\n[SESSION AGREEMENTS — standing conditions, not current positions]\n"
                    + agreements
                    + "\nEvaluate promised conditions using current knowledge/input. A refusal on an "
                      "earlier request does not erase these terms. Actual inventory and later "
                      "grounded changes remain authoritative; never reset physical state to the opening."),
                    *world_context[1:]]
        # Outcome resolution must know existing NPC-held item identities, or
        # a legitimate handoff cannot produce a verified giver/item receipt.
        # Only physically co-located characters are eligible to give objects.
        if isinstance(self._session, AsyncSession) and scene_id and context_messages:
            location_id = await SceneRepository(self._session).get_location_id(scene_id)
            if location_id:
                held = (await self._session.execute(
                    select(Entity.id, Entity.canonical_name, Item.current_owner_id)
                    .join(Item, Item.entity_id == Entity.id)
                    .join(Character, Character.entity_id == Item.current_owner_id)
                    .where(
                        Entity.campaign_id == str(campaign_id),
                        Entity.status != "destroyed",
                        Character.current_location_id == str(location_id),
                        Item.current_owner_id != str(campaign.player_character_id or ""),
                    )
                )).all()
                if held:
                    giver_ids = {owner_id for _, _, owner_id in held}
                    giver_names = dict((await self._session.execute(
                        select(Entity.id, Entity.canonical_name).where(Entity.id.in_(giver_ids))
                    )).all())
                    evidence = "\n".join(
                        f"- {name} [id={item_id}]; NPC holder: "
                        f"{giver_names.get(owner_id, 'unknown')} [id={owner_id}]"
                        for item_id, name, owner_id in held
                    )
                    first = world_context[0]
                    world_context = [
                        ChatMessage(role=first.role, content=first.content
                            + "\n[NPC-HELD REGISTERED ITEMS — confirmed physical inventory]\n"
                            + evidence
                            + "\nUse these exact ids only after the actual NPC agrees to a handoff."),
                        *world_context[1:],
                    ]
        if momentum["sources"] and world_context:
            first = world_context[0]
            source_context = (
                "\n[PERSISTED WORLD THREAD CANDIDATES — revalidate current conditions]\n"
                + json.dumps(initiative_input(momentum), ensure_ascii=False, separators=(",", ":"))
                + "\nA world_move names one of these threads by thread_id; its source "
                  "and actor come from the thread. Old goals are candidates, never proof that a "
                  "condition remains unmet. Review each against current state first. An absent NPC acts only at their "
                  "real location; never bring them into this scene without a "
                  "typed transition. When due_phase is specified, compare it "
                  "with the authoritative world_time_label. A quiet beat may "
                  "still be appropriate where the world has no lawful move."
            )
            world_context = [
                ChatMessage(role=first.role, content=first.content + source_context),
                *world_context[1:],
            ]

        resident_slots = None

        async def outcome_slots():
            nonlocal resident_slots
            if resident_slots is None:
                resident_slots = await self._compiler.resident_slots(campaign_id, contract)
            return resident_slots

        # A due world initiative rides the outcome call even on known-route travel.
        world_due = bool(momentum.get("pressure_due") and momentum.get("sources"))
        decision = None
        beat = self._intent.dialogue_beat
        outcome_owner = "external_resolver"
        # Without an authored action there is no result for a second model
        # to invent. The compiler forwards the pending choice to narration.
        if contract.pending_player_choice and not (
            contract.inquiries or contract.relationship_claims or contract.actions
            or contract.spoken_contributions or contract.spoken_identity_evidence
            or contract.addressed_response_requested or contract.addressed_character_name
            or contract.npc_request_addressee_id or contract.named_absent_people
            or contract.identity_reveal_requested or contract.world_state_question
            or contract.time_advance or world_due or momentum.get("automatic_deadline")
            or director.forced_introduce_contact
        ):
            decision = TurnOutcomeDecision(resolution="uncertain")
            outcome_owner = "pending_choice"
        if (beat and not contract.inquiries and not contract.relationship_claims
                and contract.addressed_response_requested and contract.addressed_character_name
                and not (contract.actions or contract.time_advance or contract.pending_player_choice
                         or contract.named_absent_people or contract.identity_reveal_requested
                         or contract.world_state_question or contract.npc_request_addressee_id or world_due
                         or momentum.get("automatic_deadline") or director.forced_introduce_contact)):
            speaker_id = str(beat.speaker_id)
            present = action_reference_catalog(
                [message for message in context_messages if message.role == "system"],
                "Physically present characters:",
            )
            if speaker_id in present and speaker_id == str(addressee_id):
                decision = TurnOutcomeDecision(
                    addressed_response=AddressedResponse(
                        speaker_id=beat.speaker_id, speaker_name=contract.addressed_character_name,
                    ),
                    observable_consequences=[f"Реплика обращена к персонажу «{contract.addressed_character_name}»."],
                    narration_guidance=[{
                        "cooperate": "Адресат готов говорить на эту тему.",
                        "hesitate": "Адресат отвечает с оговорками.",
                        "decline": "Адресат не хочет обсуждать эту тему.",
                    }[beat.reaction]],
                )
                outcome_owner = "combined_dialogue"
        mundane = self._intent.mundane_result
        if decision is None and mundane and is_mundane_contract(contract) and not (
            world_due or momentum.get("automatic_deadline") or director.forced_introduce_contact
        ):
            # P2 fast path: the intent call already typed the certain result of one ordinary act.
            decision = TurnOutcomeDecision(
                action_outcomes=[ActionOutcomeDecision(
                    action_index=0, resolution="auto_success", safe_mundane=True,
                    observable_outcome=mundane.observable_outcome,
                )],
                observable_consequences=[mundane.observable_outcome],
            )
            outcome_owner = "combined_mundane"
        if decision is None and not world_due:
            decision = await self._compiler.resolve_known_travel(campaign_id, contract)
            if decision is not None:
                outcome_owner = "route_graph"
        request_scope = {}
        single_npc_action = (
            len(contract.actions) == 1 and addressee_id is not None
            and contract.actions[0].requested_actor_id == addressee_id
        )
        # Independent player acts do not erase an explicit request. Multiple NPC actions
        # retain their own indexed replies rather than sharing a single speech decision.
        separate_request = contract.npc_request_addressee_id == addressee_id and not any(
            a.requested_actor_id for a in contract.actions
        )
        if decision is None and scene_id and addressee_id and contract.addressed_response_requested and (
            not contract.actions or single_npc_action or separate_request
        ) and not (
            contract.pending_player_choice or contract.identity_reveal_requested
            or contract.time_advance or contract.world_state_question
        ):
            present = action_reference_catalog(context_messages, "Physically present characters:")
            if str(addressee_id) in present and str(addressee_id) != str(campaign.player_character_id):
                request_scope = {
                    "request_speaker_id": addressee_id,
                    "recent_requests": await self._recent_requests(campaign_id, scene_id, addressee_id),
                }
        if decision is None:
            decision = await self._outcomes.resolve(
                selection,
                world_context,
                user_input,
                contract,
                force_introduce_contact=director.forced_introduce_contact,
                resident_slots=await outcome_slots(),
                initiative=(persona.initiative, momentum),
                master_block=outcome_master_block(persona, list(director.moves)),
                destination_cast=destination_cast,
                known_places=names,
                known_cast=known_cast,
                fact_slots=fact_slots,
                relations=relations,
                required_absent=await self._uncast(campaign_id, contract.named_absent_people),
                **request_scope,
            )
        elif director.forced_introduce_contact and not decision.npc_introductions:
            # Route-graph travel decisions skip the LLM outcome path; re-enter the resolver so
            # forced contact-seeking gets its (optional) chance at a typed introduction.
            decision = await self._outcomes.resolve(
                selection,
                world_context,
                user_input,
                contract,
                force_introduce_contact=True,
                resident_slots=await outcome_slots(),
                known_cast=known_cast,
                fact_slots=fact_slots,
                relations=relations,
            )
            outcome_owner = "external_resolver_forced_intro"
        missing = await self._compiler.missing_destination_profiles(
            campaign_id,
            contract,
            decision,
        )
        if missing:
            decision = await self._outcomes.enrich_destination_profiles(
                selection,
                user_input,
                decision,
                missing,
            )

        # Primary: structural authority levers. Secondary: narration_guidance seasoning.
        committed_travel = is_pure_ordinary_travel(contract) or any(
            action.action_type == "movement" for action in contract.actions
        )
        decision = apply_moves_to_outcome_decision(decision, director)
        guidance = apply_moves_to_narration_guidance(
            list(decision.narration_guidance),
            director,
            substance_active=committed_travel,
        )
        decision = decision.model_copy(update={"narration_guidance": guidance})
        decision = apply_due_deadline(decision, contract, momentum)
        decision = await self._without_carried_offscreen(campaign_id, decision)

        initial_owner = outcome_owner
        for attempt in range(2):
            try:
                plan = await self._compiler.compile(campaign_id, contract, decision, player_input=user_input)
                break
            except PlanContractError as exc:
                if attempt:
                    raise
                outcome_owner = "external_resolver_repair"
                # No execution has started. Repair the model's decision, keeping
                # the human's frozen acts and the authoritative world unchanged.
                decision = await self._outcomes.resolve(
                    selection, world_context, user_input, contract,
                    resident_slots=await outcome_slots(),
                    initiative=(persona.initiative, momentum),
                    master_block=outcome_master_block(persona, list(director.moves)),
                    destination_cast=destination_cast,
                    known_places=names,
                    known_cast=known_cast,
                    fact_slots=fact_slots,
                    relations=relations,
                    required_absent=await self._uncast(campaign_id, contract.named_absent_people),
                    repair_feedback=str(exc) + "\nPrevious decision:\n" + decision.model_dump_json(),
                    **request_scope,
                )
                decision = apply_due_deadline(apply_moves_to_outcome_decision(decision, director), contract, momentum)
                decision = await self._without_carried_offscreen(campaign_id, decision)
                missing = await self._compiler.missing_destination_profiles(campaign_id, contract, decision)
                if missing:
                    decision = await self._outcomes.enrich_destination_profiles(selection, user_input, decision, missing)
        return plan, {
            "architecture": "frozen_player_intent_v1",
            "outcome_owner": outcome_owner,
            "initial_outcome_owner": initial_owner,
            "world_momentum": momentum,
            # Step-coverage telemetry: the compiler is 1:1 with the frozen contract, so any
            # gap between what the player committed and what is planned was created upstream
            # (ownership speech filter, information-request wipe, extraction cap). Surfacing
            # it per turn separates "planner dropped it" from "intent never had it"
            # (playtest 2026-10-12: silent multi-action truncation).
            "action_coverage": {
                "requested_actions": len(contract.actions),
                "planned_steps": len(plan.action_sequence.steps),
            },
            "dialogue_focus_id": focus,
            "intent_contract": contract.model_dump(mode="json"),
            "outcome_decision": decision.model_dump(mode="json"),
            "intent_audit": list(self._intent.audit),
            "outcome_audit": list(self._outcomes.audit),
            "game_master": {
                "id": persona.id,
                "display_name": persona.display_name,
                "moves": list(director.moves),
                "forced_introduce_contact": director.forced_introduce_contact,
                "committed_travel": committed_travel,
                "rhythm_pending": True,
                "rhythm_before": rhythm_before.model_dump(mode="json"),
            },
        }


def install() -> None:
    """Install the new production owner while legacy Planner remains available for compatibility.

    This is migration wiring, not another semantic guard. Once the old planner contracts have been
    retired, TurnSaga can depend on TurnIntentPlanningPipeline directly and this installer disappears.
    """
    global _INSTALLED
    if _INSTALLED:
        return

    from app.db.scene_transition_table import SceneTransition
    from app.services.action_sequence_executor import ActionSequenceExecutor
    from app.services.scene_transition_executor import SceneTransitionExecutor
    from app.services.turn_saga import TurnSaga

    original_plan = TurnSaga._plan
    original_apply_action_sequence = SceneTransitionExecutor._apply_action_sequence

    async def intent_ir_plan(
        self,
        *,
        campaign_id,
        user_input,
        messages,
        role_router,
        primary_config,
    ):
        selection = await role_router.resolve(
            campaign_id,
            ModelRole.PLANNER,
            primary_config,
        )
        if selection is None:
            return await original_plan(
                self,
                campaign_id=campaign_id,
                user_input=user_input,
                messages=messages,
                role_router=role_router,
                primary_config=primary_config,
            )
        pipeline = TurnIntentPlanningPipeline(self._session, role_router)
        try:
            plan, audit = await pipeline.plan(
                campaign_id=campaign_id,
                user_input=user_input,
                context_messages=messages,
                selection=selection,
            )
            # The strangler install replaces TurnSaga._plan after compatibility guards were
            # installed. Re-assert the gameplay-only location-card invariant at the new production
            # boundary so a malformed/precompiled plan still cannot create a label-only Location.
            # Keep this above SceneTransitionExecutor: admin/replay callers intentionally retain
            # their low-level semantics.
            from app.services.location_profile_guard import _require_gameplay_profiles

            await _require_gameplay_profiles(self._session, campaign_id, plan)
            return plan, {
                "status": "completed",
                "model_name": selection.config.model_name,
                "model_source": selection.source,
                "plan": plan.model_dump(mode="json"),
                "telemetry": audit,
            }
        except TurnPlanningError as exc:
            # Do not convert a failed typed pipeline into an empty conservative plan. The strangler
            # installer replaced the older dead-turn wrapper around TurnSaga._plan, so returning a
            # fallback here used to hide the original control-plane defect until TurnAuthority and
            # every live-model case reported the same generic "no concrete typed outcome" error.
            # Preserve fail-closed semantics by surfacing the phase error at the actual boundary.
            error = TurnPlanningError(f"frozen intent pipeline failed: {exc}")
            error.telemetry = getattr(exc, "telemetry", {})
            raise error from exc

    async def compiled_apply_action_sequence(
        self,
        campaign_id,
        source_scene_id,
        trigger_turn_id,
        plan,
    ):
        raw = plan.sequence_payload if isinstance(plan.sequence_payload, dict) else {}
        if raw.get("_authority_source") != "player_intent_compiler":
            return await original_apply_action_sequence(
                self,
                campaign_id,
                source_scene_id,
                trigger_turn_id,
                plan,
            )

        # Reserved compiler metadata is read before ActionSequencePlan intentionally ignores unknown
        # fields. Existing routes need no second NLP pass. Raw human text is consulted only when an
        # explicit unknown destination is about to create new topology, as an independent provenance
        # safety gate rather than a route interpreter.
        discovery_steps = {
            int(value)
            for value in (raw.get("_route_discovery_steps") or [])
            if isinstance(value, int) or str(value).isdigit()
        }
        sequence_plan = ActionSequencePlan.model_validate(raw)
        route_discovery_turn_id = trigger_turn_id if discovery_steps else None
        execution = await ActionSequenceExecutor(self._session).execute(
            campaign_id,
            source_scene_id,
            trigger_turn_id,
            sequence_plan,
            route_discovery_turn_id=route_discovery_turn_id,
            reserve_inventory=bool(raw.get("_deferred_inventory")),
        )
        if not execution.final_scene_id:
            raise ValueError("Compiled action sequence has no final scene")
        target_scene = await self._scenes.get_by_id(execution.final_scene_id)
        if not target_scene:
            raise ValueError("Compiled action sequence final scene not found")

        source_location_id = (
            await self._scenes.get_location_id(source_scene_id) if source_scene_id else None
        )
        target_location_id = await self._scenes.get_location_id(execution.final_scene_id)
        row = SceneTransition(
            id=str(uuid4()),
            campaign_id=str(campaign_id),
            source_scene_id=(str(source_scene_id) if source_scene_id else None),
            target_scene_id=str(execution.final_scene_id),
            trigger_turn_id=str(trigger_turn_id),
            transition_type="action_sequence",
            status="prepared",
            source_location_id=(str(source_location_id) if source_location_id else None),
            target_location_id=(str(target_location_id) if target_location_id else None),
            elapsed_time=None,
            time_after=None,
            reason=sequence_plan.summary or "Frozen player intent action sequence",
            detector="compound_action_executor",
        )
        self._session.add(row)
        await self._session.flush()
        plan.execution_report = execution.model_dump(mode="json")
        return self._to_applied(row, target_scene, execution)

    TurnSaga._plan = intent_ir_plan
    SceneTransitionExecutor._apply_action_sequence = compiled_apply_action_sequence
    _INSTALLED = True


__all__ = ["TurnIntentPlanningPipeline", "install"]
