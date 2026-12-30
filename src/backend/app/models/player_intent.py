from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.turn_information import InformationResult, Inquiry
from app.models.addressed_response import AddressedResponse
from app.models.item_state import (
    ItemContentRevelation,
    ItemPropertyChange,
    NpcItemPlacement,
    RequestedInventoryAction,
)
from app.models.turn_authority import (
    FactClaim,
    LocalNpcRef,
    OpenedThread,
    RelationshipChange,
    PlannedItemIntroduction,
    PlannedPlaceIntroduction,
    PhaseWindow,
    PlannedWorldMove,
    WorldThreadClosure,
)

# Scene clock authority: a typed part of day, never a phrase copied from the player.
DayPart = Literal["dawn", "morning", "day", "evening", "night"]

IntentActionType = Literal[
    "service",
    "movement",
    "rest",
    "wait",
    "interaction",
    "observation",
    "inventory",
    "other",
]


class PlayerActionIntent(BaseModel):
    """One atomic action the human actually committed to in the latest turn.

    This is player authority, not a world result. It intentionally contains no success/failure,
    route policy or executable scene transition. Those belong to later phases.
    """

    model_config = ConfigDict(extra="forbid")

    action_type: IntentActionType
    intent: str = Field(min_length=2, max_length=500)
    subject_item_id: UUID | None = None
    requested_inventory: RequestedInventoryAction | None = None
    requested_actor_id: UUID | None = None
    expected_effect: Literal["ordinary", "item_creation", "item_pickup", "item_change", "item_read", "presence_check", "fetch_person"] = "ordinary"

    # A local action can presuppose a place without authorizing a trip.
    required_location_id: UUID | None = None
    required_arrival_index: int | None = Field(default=None, ge=0, le=7)
    observed_location_id: UUID | None = None

    # Movement authority is only the human-selected endpoint, never a route/path policy.
    destination_location: str | None = Field(default=None, max_length=255)
    # Bound identity of a known place; None means the player selected a new place.
    destination_location_id: UUID | None = None
    # Source of an earlier movement in THIS input; the compiler owns its actual location.
    return_to_action_index: int | None = Field(default=None, ge=0, le=7)
    # The known place a new (uncatalogued) destination lies in: a building's town, a room's house.
    destination_parent_location_id: UUID | None = None
    movement_method: Literal["ordinary", "special"] = "ordinary"
    requested_companions: list[str] = Field(default_factory=list, max_length=8)

    # Inventory authority is identity based. IDs must come from authoritative context.
    item_id: UUID | None = None
    produced_item_action_index: int | None = Field(default=None, ge=0, le=7)
    produced_item_ordinal: int | None = Field(default=None, ge=0, le=3)
    inventory_operation: Literal["take", "drop", "give", "place", "reposition", "store"] | None = None
    inventory_target_id: UUID | LocalNpcRef | Literal["unresolved"] | None = None
    inventory_target_role: str | None = Field(default=None, max_length=500)
    item_placement_detail: str | None = Field(default=None, max_length=300)

    # Time authority. These fields describe what the player committed to waiting/resting through;
    # the compiler later turns them into a time transition when the outcome permits it.
    elapsed_time: str | None = Field(default=None, max_length=255)
    time_after: DayPart | None = None

    @model_validator(mode="after")
    def validate_domain_fields(self):
        if self.expected_effect == "item_pickup" and (
            self.action_type != "interaction" or self.subject_item_id is not None or self.requested_actor_id
        ):
            raise ValueError("First pickup requires an unregistered object and the player as actor")
        if self.observed_location_id and self.action_type != "observation":
            raise ValueError("Only an observation can select a distant location")
        if self.expected_effect in {"item_change", "item_read"} and self.subject_item_id is None and self.item_id is None:
            raise ValueError("a requested physical property change requires its registered subject")
        if self.requested_actor_id is not None and self.action_type != "service":
            raise ValueError("an addressed actor belongs to a service action")
        if self.requested_inventory is not None and self.action_type != "service":
            raise ValueError("an addressed inventory request belongs to a service action")
        if self.required_arrival_index is not None and self.required_location_id is not None:
            raise ValueError("A local action can select only one location premise")
        if self.action_type == "movement":
            if self.required_location_id is not None or self.required_arrival_index is not None:
                raise ValueError("a movement binds a destination, not a local action site")
            if not self.destination_location and self.return_to_action_index is None:
                raise ValueError("movement intent requires destination_location")
        elif any(value is not None for value in (
            self.destination_location, self.destination_location_id, self.destination_parent_location_id, self.return_to_action_index,
        )):
            raise ValueError("only movement intent may carry destination authority")
        if self.requested_companions and self.action_type != "movement":
            raise ValueError("only movement intent may request companions")

        inventory_values = (
            self.item_id,
            self.produced_item_action_index,
            self.produced_item_ordinal,
            self.inventory_operation,
            self.inventory_target_id,
            self.item_placement_detail,
        )
        if self.action_type == "inventory":
            if self.produced_item_ordinal is not None and self.produced_item_action_index is None:
                raise ValueError("a produced ordinal requires its creation action")
            if (self.item_id is None and self.produced_item_action_index is None) or self.inventory_operation is None:
                raise ValueError("inventory intent requires item_id and inventory_operation")
            if self.item_id is not None and self.produced_item_action_index is not None:
                raise ValueError("inventory intent must select one existing or produced identity")
            if self.item_placement_detail and self.inventory_operation not in {"place", "reposition", "store"}:
                raise ValueError("placement detail requires place or reposition intent")
            if self.inventory_operation == "reposition" and not self.item_placement_detail:
                raise ValueError("reposition requires exact placement detail")
            if isinstance(self.inventory_target_id, str) and (
                self.inventory_operation != "give" or self.item_id is None
            ):
                raise ValueError("a local recipient requires a registered gift")
            if self.inventory_operation == "give" and self.inventory_target_id is None:
                raise ValueError("give intent requires inventory_target_id")
        elif any(value is not None for value in inventory_values):
            raise ValueError("only inventory intent may carry inventory fields")

        if self.action_type not in {"rest", "wait"} and (
            self.elapsed_time is not None or self.time_after is not None
        ):
            raise ValueError("only rest/wait intent may carry time fields")
        return self


class RelationshipClaim(BaseModel):
    """A player's assertion, never itself evidence of a change."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal["recognize", "settle"]
    counterparty_id: UUID | None = None
    evidence: str = Field(min_length=1, max_length=300)


class PlayerIntentContract(BaseModel):
    """Frozen semantic authority extracted from exactly one human turn."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=2, max_length=500)
    spoken_identity_evidence: str | None = Field(default=None, max_length=500)
    inquiries: list[Inquiry] = Field(default_factory=list, max_length=12)
    relationship_claims: list[RelationshipClaim] = Field(default_factory=list, max_length=4)
    spoken_contributions: list[str] = Field(default_factory=list, max_length=8)
    actions: list[PlayerActionIntent] = Field(default_factory=list, max_length=8)

    # Speech/response ownership is separate from executable world actions.
    speech_before_travel: bool = False
    addressed_response_requested: bool = False
    addressed_character_name: str | None = Field(default=None, max_length=120)
    addressed_character_id: UUID | None = None
    npc_request_addressee_id: UUID | None = None
    identity_reveal_requested: bool = False
    world_state_question: bool = False

    # Player-agency boundaries that remain unresolved after this input.
    pending_player_choice: str | None = Field(default=None, max_length=1000)
    protected_player_decisions: list[str] = Field(default_factory=list, max_length=8)
    # The moment the player skips to before acting; the compiler moves the scene clock to it.
    time_advance: DayPart | None = None
    # People the human names who are not here: each becomes typed offscreen canon this turn.
    named_absent_people: list[str] = Field(default_factory=list, max_length=2)

    @property
    def new_destination_indices(self) -> tuple[int, ...]:
        """Only explicit new destinations need a profile. A return reuses a departure ID."""
        return tuple(i for i, action in enumerate(self.actions)
                     if action.action_type == "movement" and action.destination_location_id is None
                     and action.return_to_action_index is None)

    def outcome_input_json(self) -> str:
        """Compact transport to the resolver. Keep full snapshots for audit and replay."""
        return self.model_dump_json(exclude_defaults=True)

    def required_artifact_counts(self) -> dict[int, int]:
        counts = {}
        for action in self.actions:
            reference = action.requested_inventory or action
            source = reference.produced_item_action_index
            if source is not None:
                counts[source] = max(counts.get(source, 0), (reference.produced_item_ordinal or 0) + 1)
        return counts

    @model_validator(mode="after")
    def validate_response_target(self):
        last_movement = None
        for index, action in enumerate(self.actions):
            if action.required_arrival_index is not None and action.required_arrival_index != last_movement:
                raise ValueError("Arrival must refer to the most recent preceding movement")
            if action.action_type == "movement":
                last_movement = index
            source = action.return_to_action_index
            if source is not None and (source >= index or self.actions[source].action_type != "movement"):
                raise ValueError("A return must reference an earlier movement in this input")
        if not self.addressed_response_requested:
            self.addressed_character_name = None
            self.addressed_character_id = None
        return self


class PlayerIntentReview(BaseModel):
    """Narrow review of input -> intent IR fidelity only.

    World feasibility, route topology, success/failure and NPC reactions are deliberately outside
    this schema so the reviewer cannot rewrite execution semantics.
    """

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["pass", "repair_required"]
    issues: list[str] = Field(default_factory=list, max_length=8)
    summary: str = Field(default="", max_length=800)


ActionResolution = Literal["auto_success", "requires_choice", "blocked"]
TurnResolution = Literal[
    "success",
    "partial_success",
    "failure",
    "uncertain",
    "conversation",
    "observation",
    "transition",
    "sequence",
]
DramaticMode = Literal["calm", "routine", "tense", "dangerous"]


class DestinationProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=2, max_length=120, description="The place's own nominative name.")
    # The place's typed resident slot (its ID is the location ID); role of who keeps it, or null.
    resident_role: str | None = Field(
        default=None, max_length=60, description="Role of the person who keeps this public place, or null."
    )
    profile: str = Field(min_length=80, max_length=1000)


class DestinationProfilePatch(DestinationProfile):
    action_index: int = Field(ge=0, le=7)


class ActionOutcomeDecision(BaseModel):
    """External/current-world result for one frozen action index."""

    model_config = ConfigDict(extra="forbid")

    action_index: int = Field(ge=0, le=7)
    resolution: ActionResolution
    custody_roles_confirmed: bool | None = None
    safe_mundane: bool = False
    npc_response: Literal["accepted", "refused", "not_applicable"] = "not_applicable"
    observable_outcome: str | None = Field(default=None, max_length=1000)
    blocking_reason: str | None = Field(default=None, max_length=1000)
    # A new place's name, containment and resident slot come from its generated profile.
    destination: DestinationProfilePatch | None = None
    carry_participants: list[str] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def validate_result(self):
        if self.resolution == "blocked":
            if not self.blocking_reason:
                raise ValueError("blocked outcome requires blocking_reason")
            self.safe_mundane = False
        elif self.blocking_reason:
            raise ValueError("non-blocked outcome cannot carry blocking_reason")
        if self.safe_mundane and self.resolution != "auto_success":
            raise ValueError("safe_mundane requires auto_success")
        return self


class OutcomeNpcIntroduction(BaseModel):
    """One newly materialized person authorized by the external outcome resolver."""

    model_config = ConfigDict(extra="forbid")

    canonical_name: str = Field(min_length=2, max_length=120)
    identity_reference: str | None = Field(default=None, max_length=120)
    existing_entity_id: UUID | None = None
    local_ref: LocalNpcRef | None = None
    role: str = Field(min_length=2, max_length=200)
    current_goal: str | None = Field(default=None, max_length=500)
    description: str = Field(min_length=32, max_length=800)
    appearance: str = Field(min_length=32, max_length=800)
    voice: str | None = Field(default=None, max_length=400)
    temporary_name: bool = True
    personal_name_evidence: str | None = Field(default=None, max_length=500)
    reason: str = Field(min_length=2, max_length=500)
    after_action_index: int | None = Field(default=None, ge=0, le=7)
    resident_slot: str | None = Field(default=None, max_length=64)
    arrives: bool = False
    sent_for: bool = False  # offscreen (errand target or named absent person); arrives by a world move

    @model_validator(mode="after")
    def stable_name_requires_evidence(self):
        if not self.temporary_name and not self.personal_name_evidence:
            raise ValueError("stable NPC identity requires personal_name_evidence")
        return self


class NpcItemHandoff(BaseModel):
    """Verified physical NPC-to-player handoff after external outcome resolution."""

    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    giver_id: UUID
    evidence: str = Field(min_length=5, max_length=500)
    after_action_index: int | None = Field(default=None, ge=0, le=7)


class PlayerItemHandoff(BaseModel):
    """A voluntary player offer accepted by a present NPC in the resolved outcome."""

    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    # None only for the person met this turn (newcomer_ref), who has no ID until materialized.
    recipient_id: UUID | None = None
    newcomer_ref: LocalNpcRef | None = None
    offer_evidence: str = Field(min_length=5, max_length=500)
    evidence: str = Field(min_length=5, max_length=500)
    after_action_index: int | None = Field(default=None, ge=0, le=7)

    @model_validator(mode="after")
    def one_recipient(self):
        if (self.recipient_id is None) == (self.newcomer_ref is None):
            raise ValueError("a handoff has a cast recipient or this turn's newcomer, not both")
        return self


class TurnOutcomeDecision(BaseModel):
    """World-facing semantics after player intent has been frozen."""

    model_config = ConfigDict(extra="forbid")

    action_outcomes: list[ActionOutcomeDecision] = Field(default_factory=list, max_length=8)
    npc_introductions: list[OutcomeNpcIntroduction] = Field(default_factory=list, max_length=4)
    item_introductions: list[PlannedItemIntroduction] = Field(default_factory=list, max_length=4)
    place_introductions: list[PlannedPlaceIntroduction] = Field(default_factory=list, max_length=1)
    npc_item_placements: list[NpcItemPlacement] = Field(default_factory=list, max_length=8)
    npc_item_handoffs: list[NpcItemHandoff] = Field(default_factory=list, max_length=4)
    player_item_handoffs: list[PlayerItemHandoff] = Field(default_factory=list, max_length=4)
    item_revelations: list[ItemContentRevelation] = Field(default_factory=list, max_length=4)
    item_property_changes: list[ItemPropertyChange] = Field(default_factory=list, max_length=8)
    world_move: PlannedWorldMove | None = None
    phase_window: PhaseWindow | None = None
    reviewed_deadlines: list[PlannedWorldMove] = Field(default_factory=list, max_length=4)
    world_thread_closures: list[WorldThreadClosure] = Field(default_factory=list, max_length=12)
    opened_threads: list[OpenedThread] = Field(default_factory=list, max_length=1)
    established_facts: list[FactClaim] = Field(default_factory=list, max_length=4)
    relationship_changes: list[RelationshipChange] = Field(default_factory=list, max_length=4)

    # These fields constrain narration/external consequences only; they cannot add player actions.
    resolution: TurnResolution = "success"
    observable_consequences: list[str] = Field(default_factory=list, max_length=4)
    character_beats: list[str] = Field(default_factory=list, max_length=6)
    addressed_response: AddressedResponse | None = None
    information_results: list[InformationResult] = Field(default_factory=list)
    narration_guidance: list[str] = Field(default_factory=list, max_length=6)
    dramatic_mode: DramaticMode = "calm"
    allow_new_complication: bool = False
    complication_source: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_complication(self):
        if self.allow_new_complication and not self.complication_source:
            raise ValueError("new complication requires complication_source")
        if not self.allow_new_complication:
            self.complication_source = None
        return self


class DestinationProfilePatchSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    patches: list[DestinationProfilePatch] = Field(default_factory=list, max_length=4)


__all__ = [
    "ActionOutcomeDecision",
    "DestinationProfilePatch",
    "DestinationProfilePatchSet",
    "NpcItemHandoff",
    "OutcomeNpcIntroduction",
    "PlayerActionIntent",
    "PlayerIntentContract",
    "PlayerIntentReview",
    "TurnOutcomeDecision",
]
