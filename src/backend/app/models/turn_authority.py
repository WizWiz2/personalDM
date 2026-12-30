from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.turn_information import InformationResult, skipped_action_lines
from app.models.addressed_response import AddressedResponse, request_lines
from app.models.game_master import WorldMoveKind
from app.models.item_state import ItemStateSnapshot
from app.models.session_zero_interview import ScheduledWorldEvent
from app.models.session_zero import NARRATIVE_PERSON, NarrativePerson


LocalNpcRef = Literal["newcomer", "npc:1", "npc:2", "npc:3", "npc:4"]


class CastPerson(BaseModel):
    """A materialized physical participant. Names and roles are attributes, not identity keys."""
    id: UUID
    name: str
    role: str | None = None
    aliases: list[str] = Field(default_factory=list)
    before_departure: bool = False

    @classmethod
    def from_entity(cls, entity, *, before_departure=False):
        fields = getattr(entity, "custom_fields", None) or {}
        return cls(id=entity.id, name=entity.canonical_name, role=fields.get("role"),
                   aliases=getattr(entity, "aliases", None) or [], before_departure=before_departure)


class PlannedNpcIntroduction(BaseModel):
    """One previously unknown NPC that this turn is allowed to introduce."""

    model_config = ConfigDict(extra="ignore")

    canonical_name: str = Field(min_length=2, max_length=120)
    # Preserve a proposed existing name before temporary-role normalization.
    identity_reference: str | None = Field(default=None, max_length=120)
    existing_entity_id: UUID | None = None
    local_ref: LocalNpcRef | None = None
    role: str | None = Field(default=None, max_length=200)
    current_goal: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=800)
    appearance: str | None = Field(default=None, max_length=800)
    voice: str | None = Field(default=None, max_length=400)
    temporary_name: bool = False
    personal_name_evidence: str | None = Field(default=None, max_length=500)
    reason: str = Field(min_length=2, max_length=500)
    after_action_index: int | None = Field(default=None, ge=0, le=7)
    # Typed resident slot (a location ID) this person keeps; one holder per slot.
    resident_slot: str | None = Field(default=None, max_length=64)
    # Brought here by a step's result, not found at the place: never a resident keeper.
    arrives: bool = False
    # Offscreen: an errand's target or a named person spoken of; only an arrival brings them.
    sent_for: bool = False
    observed_location_id: UUID | None = None

    @property
    def offscreen(self) -> bool:
        return self.sent_for or self.observed_location_id is not None


class PlannedPlaceIntroduction(BaseModel):
    """A place the world reveals inside a known place; it becomes a travel reference."""

    canonical_name: str = Field(min_length=2, max_length=80)
    profile: str = Field(min_length=32, max_length=600)
    parent_location_id: UUID


class PlannedItemIntroduction(BaseModel):
    """A significant physical object, justified by an approved current-turn outcome."""

    model_config = ConfigDict(extra="ignore")

    canonical_name: str = Field(min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=800)
    evidence: str = Field(min_length=5, max_length=500)
    owned_by_player: bool = False
    placement_detail: str | None = Field(default=None, max_length=300)
    after_action_index: int | None = Field(default=None, ge=0, le=7)
    copy_of_item_id: UUID | None = None
    written_content: str | None = Field(default=None, min_length=1, max_length=2500,
        description="Complete literal text of a newly written artifact, never a description of writing; null for non-documents.")
    reserved_item_id: UUID | None = None  # allocated by compiler, never by a model
    quantity: int | None = Field(default=None, ge=1, le=100000,
        description="Countable units this new item holds (coins, arrows); null when not countable.")
    taken_from_item_id: UUID | None = Field(default=None,
        description="Existing item these units are taken out of (coins from a purse); its count decreases.")
    source_quantity_before: int | None = Field(default=None, ge=1, le=100000,
        description="Only when the source has no typed quantity yet: how many units it held before.")

    @model_validator(mode="after")
    def split_has_a_count(self):
        if self.taken_from_item_id is not None and self.quantity is None:
            raise ValueError("Units taken from an item require their typed quantity")
        return self


class PhaseWindow(BaseModel):
    """Clock and pending schedule identities frozen before execution."""

    initial_phase: Literal["dawn", "morning", "day", "evening", "night"] | None
    deadline_ids: list[UUID] = Field(min_length=1, max_length=4)


class ScheduledDispatch(BaseModel):
    """An opening item leaves mapped custody. No invented recipient or location."""
    item_id: UUID
    origin_id: UUID
    keeper_id: UUID | None = None


class PlannedWorldMove(BaseModel):
    """A sourced, nonphysical independent development of an existing story thread.

    Physical moves, NPC introductions and item custody remain owned by their
    respective structured executors; a story beat alone cannot mutate them.
    """

    model_config = ConfigDict(extra="ignore")

    kind: WorldMoveKind  # arrival: the thread is fulfilled by a typed npc_introduction
    source: str = Field(min_length=8, max_length=1000)
    outcome: str = Field(min_length=12, max_length=1301)
    # NPC autonomous action must be grounded in one persisted CharacterGoal.
    actor_id: UUID | None = None
    origin_location_id: UUID | None = None  # verified by authority, checked again at publication
    destination_location_id: UUID | None = None  # NPC movement: exactly one known graph hop
    thread_id: UUID | None = None  # durable TE2 ID, never the request-local selector
    deadline_id: UUID | None = None
    dispatches: list[ScheduledDispatch] = Field(default_factory=list, max_length=6)
    due_event: ScheduledWorldEvent | None = None
    # Only a milestone confirmed by current action results depends on executor receipts.
    trigger_actions: list[int] | None = Field(default=None, min_length=1, max_length=8)
    # Explicit clock phase for a scheduled deadline. Non-deadline beats leave it null.
    due_phase: Literal["dawn", "morning", "day", "evening", "night"] | None = None


class ActionEffect(BaseModel):
    """Frozen action indices. [] means independent, None preserves conservative legacy behaviour."""
    requires: list[int] | None = Field(default=None, max_length=8)


class WorldThreadClosure(ActionEffect):
    """A resolved/superseded agenda. A TE2 thread is bound by ``thread_id``; legacy sources by text."""
    source: str
    actor_id: UUID | None = None
    thread_id: UUID | None = None
    status: Literal["resolved", "superseded"]
    evidence: str = Field(min_length=1, max_length=1000)


class MeetingCommitment(BaseModel):
    """An NPC agreed to meet the player at an existing place. No travel is implied."""
    model_config = ConfigDict(extra="forbid")
    actor_id: UUID
    location_id: UUID
    after_deadline_id: UUID | None = None


class NewPlaceMeeting(BaseModel):
    """Planning only. The sole introduction of this turn must produce a fresh location ID."""
    model_config = ConfigDict(extra="forbid")
    actor_id: UUID
    location_id: Literal["new_place"]
    after_deadline_id: UUID | None = None


class RouteMeeting(BaseModel):
    """Planning only. A movement receipt, not the name of a destination, supplies the ID."""
    model_config = ConfigDict(extra="forbid")
    actor_id: UUID
    destination_action_index: int = Field(ge=0)
    after_deadline_id: UUID | None = None


class OpenedThread(ActionEffect):
    """A new directorial thread this outcome leaves open. Not a world fact: prose cannot contradict it."""
    summary: str = Field(min_length=12, max_length=300)
    related_entity_ids: list[UUID] = Field(default_factory=list, max_length=4)
    meeting: MeetingCommitment | NewPlaceMeeting | RouteMeeting | None = None


class FactSlotDefinition(BaseModel):
    """A world-state slot the campaign catalog does not have yet; it gets a TE2 semantic type ID."""
    label: str = Field(min_length=2, max_length=120)
    description: str = Field(min_length=8, max_length=400)
    cardinality: Literal["single", "multi"] = "single"


class FactClaim(ActionEffect):
    """A world fact this outcome establishes. Identity is (subject_entity_id, slot ID), never text."""
    subject_entity_id: UUID
    subject_name: str = Field(min_length=1, max_length=255)
    semantic_type_id: UUID | None = None
    new_slot: FactSlotDefinition | None = None
    slot_label: str = Field(min_length=1, max_length=255)
    value: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def one_slot_identity(self):
        if (self.semantic_type_id is None) == (self.new_slot is None):
            raise ValueError("a fact claim names exactly one existing slot ID or one new slot")
        return self


class NewcomerItemHandoff(BaseModel):
    """A player's item accepted by the person met this turn: given once that person has an ID."""
    item_id: UUID
    newcomer_ref: LocalNpcRef
    evidence: str = Field(min_length=5, max_length=500)
    after_action_index: int | None = Field(default=None, ge=0, le=7)


class RelationshipChange(ActionEffect):
    """A relationship (incl. a debt) this outcome starts, revises or ends; an existing one by row ID."""
    claim_index: int | None = Field(default=None, ge=0, le=3)
    op: Literal["new", "revise", "end"]
    relationship_id: UUID | None = None
    # None only for this turn's newcomer, who receives an ID when materialized.
    subject_id: UUID | None = None
    object_id: UUID | None = None
    newcomer_ref: LocalNpcRef | None = None
    relation_type: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def existing_by_id(self):
        if (self.op == "new") != (self.relationship_id is None):
            raise ValueError("revise/end name an existing relationship ID; new names none")
        unbound = (self.subject_id is None) + (self.object_id is None)
        if unbound != (1 if self.newcomer_ref and self.op == "new" else 0):
            raise ValueError("only one side of a new relationship may be this turn's newcomer")
        return self

    def bind_newcomer(self, entity_id: UUID) -> "RelationshipChange":
        side = "subject_id" if self.subject_id is None else "object_id"
        return self.model_copy(update={side: entity_id, "newcomer_ref": None})


class CanonEntry(BaseModel):
    """One citable canon line of the turn's CanonView: ``F<n>`` is a TE2 fact, ``N<n>`` a legacy note."""
    ref: str
    text: str
    subject_entity_id: UUID | None = None
    semantic_type_id: UUID | None = None
    fact_id: UUID | None = None  # the legacy row behind an N note


class ExistingNpcArrival(BaseModel):
    """A known character that may become present without being recreated as a new entity."""

    model_config = ConfigDict(extra="ignore")

    entity_id: UUID
    canonical_name: str = Field(min_length=2, max_length=120)
    reason: str = Field(min_length=2, max_length=500)


def _item_ref_text(state: ItemStateSnapshot) -> str:
    where = (f"у {state.owner_name}" if state.owner_name
             else ", ".join(part for part in (state.location_name, state.placement_detail) if part))
    return f"{state.name} — {where}" if where else state.name


class TurnAuthority(BaseModel):
    """Single machine-readable source of truth shared by narrator and validator."""

    model_config = ConfigDict(extra="ignore")

    version: Literal[1] = 1
    campaign_id: UUID
    trigger_turn_id: UUID
    player_character_id: UUID | None = None
    player_character_name: str | None = None
    acting_character_id: UUID | None = None
    acting_character_name: str | None = None
    player_input: str
    narrative_person: NarrativePerson = "second_singular"

    source_scene_id: UUID | None = None
    target_scene_id: UUID | None = None
    scene_disposition: Literal[
        "stay",
        "location_transition",
        "time_transition",
        "focus_transition",
        "sequence",
        "actor_turn",
    ] = "stay"
    transition_type: str = "none"
    source_location_id: UUID | None = None
    source_location_path: list[str] = Field(default_factory=list)
    target_location_path: list[str] = Field(default_factory=list)
    # Typed containment chain (outermost first, with stored profiles) and exit destinations of the scene.
    place_frame: dict = Field(default_factory=dict)
    scene_time: str | None = None

    physical_cast: list[CastPerson] | None = None  # Absent on historical name-only contracts.
    present_character_names: list[str] = Field(default_factory=list)
    character_aliases: dict[str, list[str]] = Field(default_factory=dict)
    known_absent_character_names: list[str] = Field(default_factory=list)
    present_before_departure: list[str] = Field(default_factory=list)
    allowed_new_npcs: list[PlannedNpcIntroduction] = Field(default_factory=list)
    allowed_new_items: list[PlannedItemIntroduction] = Field(default_factory=list)
    allowed_new_places: list[PlannedPlaceIntroduction] = Field(default_factory=list)
    world_move: PlannedWorldMove | None = None
    additional_deadlines: list[PlannedWorldMove] = Field(default_factory=list, max_length=4)

    world_thread_closures: list[WorldThreadClosure] = Field(default_factory=list, max_length=12)
    opened_threads: list[OpenedThread] = Field(default_factory=list, max_length=1)
    established_facts: list[FactClaim] = Field(default_factory=list, max_length=4)
    relationship_changes: list[RelationshipChange] = Field(default_factory=list, max_length=4)
    relationship_claims: list[str] = Field(default_factory=list, max_length=4)
    newcomer_item_handoffs: list[NewcomerItemHandoff] = Field(default_factory=list, max_length=4)
    allowed_existing_npc_arrivals: list[ExistingNpcArrival] = Field(default_factory=list)
    object_names: list[str] = Field(default_factory=list)
    item_states: list[ItemStateSnapshot] = Field(default_factory=list)
    # Empty authoritative inventory differs from an older/incomplete frame.
    item_states_loaded: bool = False
    # Registered objects not physically available to the player.
    unavailable_item_names: list[str] = Field(default_factory=list)

    resolution: str = "conversation"
    identity_reveal_requested: bool = False
    addressed_response: AddressedResponse | None = None
    information_results: list[InformationResult] = Field(default_factory=list)
    # Typed grant, the single source of NPC response: this cast member owns the beat.
    beat_owner_id: UUID | None = None
    beat_owner_name: str | None = None
    dramatic_mode: str = "calm"
    observable_consequences: list[str] = Field(default_factory=list)
    character_beats: list[str] = Field(default_factory=list)
    # One CanonView per turn: the planner context, the narrator and the validator see the same refs.
    canon: list[CanonEntry] = Field(default_factory=list)
    narration_guidance: list[str] = Field(default_factory=list)
    protected_player_decisions: list[str] = Field(default_factory=list)
    pending_player_choice: str | None = None
    allow_new_complication: bool = False
    complication_source: str | None = None
    action_sequence: dict | None = None

    @staticmethod
    def _public_blocked_outcome(step: dict) -> str:
        """Only the public result is prose evidence; raw execution diagnostics stay in audit."""
        return str(step.get("public_blocking_reason") or "").strip() or (
            "Действие не удалось завершить; нужно уточнить следующий шаг."
        )

    def deadline_moves(self) -> list[PlannedWorldMove]:
        primary = [self.world_move] if self.world_move and self.world_move.kind == "deadline" else []
        return [*primary, *self.additional_deadlines]

    @model_validator(mode="after")
    def executed_sequence_owns_outcomes(self):
        """Executed steps, never Planner prose, own the observable surface of a sequence."""
        sequence = self.action_sequence or {}
        steps = sequence.get("steps")
        if not isinstance(steps, list) or not steps:
            for move in self.deadline_moves():
                if move.outcome not in self.observable_consequences:
                    self.observable_consequences.append(move.outcome)
            return self

        # A custody failure can skip only dependent receipts. Use the same
        # executed subset as the preview and validator, even after a refusal.
        receipts = self.executed_steps()
        executed = list(dict.fromkeys(step["outcome"] for step in receipts if step["outcome"]))
        for move in self.deadline_moves():
            if move.outcome not in executed:
                executed.append(move.outcome)
        self.observable_consequences = executed

        if any(step["status"] == "blocked" for step in receipts):
            self.character_beats = []
            self.allow_new_complication = False
            self.complication_source = None
            self.narration_guidance = [
                "Заблокированный и последующие пропущенные шаги не произошли; опиши только "
                "завершённые шаги и фактическое препятствие без технических статусов движка."
            ]
            return self

        if not executed and self.acting_character_id is None:
            self.character_beats = []
            self.allow_new_complication = False
            self.complication_source = None
            self.narration_guidance = [
                "Структурное действие завершено без подтверждённого observable outcome. Опиши только "
                "само действие в текущей физической локации; не добавляй новые находки, факты, "
                "перемещение или сведения о другом месте."
            ]
        return self

    @property
    def onscreen_introductions(self) -> list[PlannedNpcIntroduction]:
        """Reserving an offscreen identity does not authorize its presence."""
        return [item for item in self.allowed_new_npcs if not item.offscreen]

    @property
    def allowed_new_npc_names(self) -> list[str]:
        return [item.canonical_name for item in self.onscreen_introductions]

    @property
    def allowed_existing_npc_arrival_names(self) -> list[str]:
        return [item.canonical_name for item in self.allowed_existing_npc_arrivals]

    def trace_summary(self) -> dict:
        """Failure-diagnosis view of the frozen authority, recorded once per run; no prompt text."""
        steps = (self.action_sequence or {}).get("steps")
        return {
            "resolution": self.resolution,
            "scene_disposition": self.scene_disposition,
            "present_characters": self.present_character_names,
            "acting_character": self.acting_character_name,
            "beat_owner": self.beat_owner_name,
            "action_steps": [
                {"type": step.get("action_type"), "status": step.get("status")}
                for step in (steps if isinstance(steps, list) else [])
                if isinstance(step, dict)
            ],
            "canon_refs": [entry.ref for entry in self.canon],
            "observable_consequence_count": len(self.observable_consequences),
        }

    def relationship_lines(self) -> dict[str, str]:
        """Derive again after delayed steps, so a failed transfer cannot leave a positive verdict."""
        applied = {c.claim_index: c for c in self.relationship_changes
                   if c.claim_index is not None and c.subject_id and c.object_id}
        labels = {"new": "Связь установлена", "revise": "Связь изменена", "end": "Связь прекращена"}
        return {
            f"B{i}": (f"{labels[applied[i].op]} — {applied[i].description}" if i in applied
                      else f"Изменение не подтверждено — «{quote}»")
            for i, quote in enumerate(self.relationship_claims)
        }

    def canon_lines(self) -> dict[str, str]:
        """Canon facts and notes plus this turn's established facts (``E<n>``)."""
        return {
            **{entry.ref: entry.text for entry in self.canon},
            **self.relationship_lines(),
            **{f"E{index}": " — ".join((fact.subject_name, fact.slot_label, fact.value))
               for index, fact in enumerate(self.established_facts, start=1)},
        }

    def citable_refs(self) -> dict[str, str]:
        """Everything a canon_conflict may cite: canon, executed steps, item states, time, request."""
        refs = self.canon_lines()
        refs |= {f"A{index}": step["outcome"] or f"{step['action_type']}: {step['status']}"
                 for index, step in enumerate(self.executed_steps())}
        # An item ref states custody, the only thing prose can contradict about it: a bare name
        # made every sentence about the item read as a conflict (QA-411 A-5).
        refs |= {f"I{index}": _item_ref_text(state) for index, state in enumerate(self.item_states)}
        if self.scene_time:
            refs["scene_time"] = self.scene_time
        if self.addressed_response and self.addressed_response.request_outcome:
            refs["request_outcome"] = self.addressed_response.request_outcome.decision
        return refs

    @staticmethod
    def action_coverage(steps: list[dict]) -> tuple[set[int], set[int]]:
        """An action is complete only if every receipt for its source index succeeded."""
        attempted, failed = set(), set()
        for index, step in enumerate(steps):
            source = step.get("source_action_index")
            if source is None:
                source = step.get("step_index", index)
            attempted.add(source)
            if step.get("status") != "completed":
                failed.add(source)
        return attempted, attempted - failed

    def retain_executed_effects(self) -> None:
        """Recheck after deferred inventory steps. One action may produce several receipts."""
        attempted, completed = self.action_coverage((self.action_sequence or {}).get("steps", []))

        def supported(effect: ActionEffect) -> bool:
            required = attempted if effect.requires is None else effect.requires
            return completed.issuperset(required)

        # A late handoff can add a blocked receipt to an otherwise completed action.
        unsupported = [m for m in self.deadline_moves()
                       if m.trigger_actions and not completed.issuperset(m.trigger_actions)]
        if unsupported:
            self.additional_deadlines = [m for m in self.additional_deadlines if m not in unsupported]
            if self.world_move in unsupported:
                self.world_move = self.additional_deadlines.pop(0) if self.additional_deadlines else None
            self.executed_sequence_owns_outcomes()

        self.world_thread_closures = list(filter(supported, self.world_thread_closures))
        self.opened_threads = list(filter(supported, self.opened_threads))
        self.established_facts = list(filter(supported, self.established_facts))
        self.relationship_changes = list(filter(supported, self.relationship_changes))

    def bind_information(self) -> None:
        """Resolve provenance only after execution, including new NPC IDs and late receipts."""
        if not self.information_results:
            return
        steps = (self.action_sequence or {}).get("steps", [])
        _, completed = self.action_coverage(steps)
        response = self.addressed_response
        contents = {item.item_id: item.revealed_content for item in self.item_states}

        def bind(result: InformationResult) -> InformationResult:
            if result.source == "witness":
                if result.witness_actor is not None:
                    if (result.status == "unavailable" and result.speaker_id is None):
                        return result
                    actor = result.witness_actor
                    person = next((p for p in self.physical_cast or [] if p.id == actor), None)
                    if (not person or person.id == self.player_character_id
                            or result.speaker_id != actor
                            or person.before_departure != result.before_departure
                            or (not result.before_departure and any(
                                step.get("status") in {"blocked", "skipped"}
                                and step.get("action_type") == "movement" for step in steps))):
                        return result.unavailable("Получить ответ от указанного собеседника не удалось.")
                    return result.model_copy(update={"speaker_id": person.id, "speaker_name": person.name,
                                                     "speaker_role": person.role})
                if result.before_departure and result.speaker_id and result.speaker_name:
                    return result
                if (not response or not response.speaker_id or response.speaker_id != self.beat_owner_id
                        or (result.speaker_id and result.speaker_id != response.speaker_id)
                        or (response.after_action_index is not None and response.after_action_index not in completed)):
                    return result.unavailable("Получить ответ от собеседника не удалось.")
                return result.model_copy(update={"speaker_id": response.speaker_id,
                                                 "speaker_name": response.speaker_name})
            if result.source == "state":
                return result
            if result.action_index not in completed:
                return result.unavailable("Проверку не удалось завершить.")
            if result.source == "document" and result.item_id is None:
                return result.unavailable("Источник текста не установлен.")
            if result.item_id and result.status == "answered":
                content = contents.get(result.item_id)
                if not content:
                    return result.unavailable("Содержание документа недоступно.")
                # The disclosure owns the text. A short extract is valid only verbatim.
                if result.detail not in content:
                    return result.model_copy(update={"detail": content})
            return result

        self.information_results = [bind(result) for result in self.information_results]

    def information_lines(self) -> list[str]:
        return [result.line() for result in self.information_results] + request_lines(self.addressed_response)

    def outcome_preview(self) -> list[str]:
        """What the player may know before the prose: executed results and observable consequences."""
        lines = [step["outcome"] for step in self.executed_steps() if step["outcome"]]
        lines += [line for line in self.observable_consequences if line]
        preview = list(dict.fromkeys(" ".join(line.split()) for line in lines))[:6]
        # The six-line preview budget cannot hide a committed deadline behind a long action.
        for move in self.deadline_moves():
            outcome = " ".join(move.outcome.split())
            if outcome not in preview:
                preview.append(outcome)
        skipped = skipped_action_lines((self.action_sequence or {}).get("steps"))
        return [*preview, *self.information_lines(), *self.relationship_lines().values(), *skipped]

    def executed_steps(self) -> list[dict]:
        """Public view of what the executor did: the only step results prose must not overwrite."""
        steps = (self.action_sequence or {}).get("steps")
        result = []
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict) or step.get("status") not in {"completed", "blocked"}:
                continue
            outcome = (
                self._public_blocked_outcome(step)
                if step.get("status") == "blocked"
                else " ".join(str(step.get("observable_outcome") or "").split())
            )
            origin = step.get("source_location_id")
            local = (step.get("action_type") == "local_movement" and step["status"] == "completed"
                     and origin and origin == step.get("target_location_id"))
            result.append(
                {
                    "action_type": step.get("action_type"),
                    "status": step.get("status"),
                    **({"within_location_id": origin} if local else {}),
                    "outcome": outcome or None,
                    "item_property_changes": step.get("item_property_changes") or [],
                    "step_index": step.get("step_index"),
                    "source_location_id": step.get("source_location_id"),
                    "target_location_id": step.get("target_location_id"),
                }
            )
        return result

    def inventory_receipts(self) -> list[dict]:
        """Executed physical transitions, including their actual before/after states."""
        steps = (self.action_sequence or {}).get("steps") or []
        keys = (
            "item_id", "item_name", "item_operation", "item_previous_owner_id",
            "item_previous_location_id", "item_previous_placement_detail",
            "item_result_owner_id", "item_result_location_id", "item_result_placement_detail",
        )
        receipts = []
        for index, step in enumerate(steps):
            if not isinstance(step, dict) or step.get("status") != "completed":
                continue
            frame = {"step_index": step.get("step_index", index),
                     "source_location_id": step.get("source_location_id"),
                     "target_location_id": step.get("target_location_id")}
            if step.get("action_type") == "inventory":
                receipts.append({**frame, **{key: step.get(key) for key in keys}})
            receipts.extend({**frame, **created} for created in step.get("created_items", []))
        return receipts

    def has_location_change_authority(self) -> bool:
        """Whether this turn provides any authority for a change of physical location."""
        target_location_id = self.place_frame.get("location_id")
        return bool(
            (self.transition_type == "location_transition" and self.source_location_id
             and target_location_id and str(self.source_location_id) != str(target_location_id))
            or self.allowed_existing_npc_arrivals
            or any(npc.arrives for npc in self.onscreen_introductions)
            or (self.world_move and self.world_move.kind in {"arrival", "npc_move"})
            or any(
                step["action_type"] == "movement" and step["status"] == "completed"
                and step["target_location_id"] and step["target_location_id"] != step["source_location_id"]
                for step in self.executed_steps()
            )
        )

    def cast_catalog(self) -> dict[str, dict]:
        return {f"C{i}": member.model_dump(mode="json", exclude_defaults=True)
                for i, member in enumerate(self.physical_cast or [])}

    def custody_identity_catalog(self) -> dict[str, dict]:
        """Which member of a same-name cast gave/received each executed transfer."""
        from app.services.custody_identity import namesake_roles
        cast = self.cast_catalog()
        peers = namesake_roles({key: p["name"] for key, p in cast.items()},
                               {key: p.get("role") for key, p in cast.items()})
        refs = {cast[key]["id"]: key for key in peers}
        result = {}
        for index, receipt in enumerate(self.inventory_receipts()):
            operation = receipt.get("item_operation")
            sides = (("giver", "item_previous_owner_id"), ("recipient", "item_result_owner_id"))
            if operation not in {"give", "receive"}:
                continue
            for side, field in sides:
                who = refs.get(str(receipt.get(field)))
                if who:
                    result[f"T{len(result)}"] = {"receipt_index":index, "item":receipt.get("item_name"),
                                                  "side":side, "cast_ref":who}
        return result

    def information_catalog(self) -> dict[str, dict]:
        """Stable turn-local inquiry references; names are not speaker identities."""
        return {f"Q{i}": result.model_dump(mode="json", exclude_defaults=True)
                for i, result in enumerate(self.information_results)}

    def validator_payload(self) -> dict:
        """Typed facts the four bans are judged against, and nothing else."""
        return {
            **({"information_results": self.information_catalog()}
               if self.information_results else {}),
            "player_character": self.player_character_name,
            "player_input": self.player_input,
            **({"physical_cast": self.cast_catalog()} if self.physical_cast is not None else {}),
            "present_characters": self.present_character_names,
            "allowed_new_npcs": [
                {"canonical_name": item.canonical_name, "role": item.role}
                for item in self.onscreen_introductions
            ],
            "allowed_existing_npc_arrivals": self.allowed_existing_npc_arrival_names,
            **({"character_aliases": self.character_aliases} if self.character_aliases else {}),
            "known_absent_characters": self.known_absent_character_names,
            "observed_elsewhere": [
                {"canonical_name": npc.canonical_name, "location_id": str(npc.observed_location_id),
                 "action_index": npc.after_action_index}
                for npc in self.allowed_new_npcs if npc.observed_location_id
            ],
            "present_before_departure": self.present_before_departure,
            "canon": self.canon_lines(),
            "scene_time": self.scene_time,
            "allowed_new_items": [item.canonical_name for item in self.allowed_new_items],
            "objects_here": self.object_names,
            "item_states": [{"ref": f"I{index}", **state.model_dump(mode="json")}
                            for index, state in enumerate(self.item_states)],
            "inventory_receipts": self.inventory_receipts(),
            **({"custody_identities": custody} if (custody := self.custody_identity_catalog()) else {}),
            "unavailable_items": [
                f"I{index}" for index, state in enumerate(self.item_states)
                if (state.owner_id and state.owner_id != self.player_character_id)
                or (not state.owner_id and (not state.location_id
                    or str(state.location_id) != str(self.place_frame.get("location_id"))))
            ] if self.item_states_loaded or self.item_states else self.unavailable_item_names,
            **({"request_outcome": {
                **self.addressed_response.request_outcome.model_dump(mode="json"),
                "speaker": self.addressed_response.speaker_name,
                "consequences": self.observable_consequences,
            }} if self.addressed_response and self.addressed_response.request_outcome else {}),
            **({"additional_deadlines": [d.model_dump(mode="json") for d in self.additional_deadlines]}
               if self.additional_deadlines else {}),
            "approved_world_move": (
                self.world_move.model_dump(mode="json") if self.world_move else None
            ),
            "executed_steps": [{"ref": f"A{index}", **step} for index, step in enumerate(self.executed_steps())],
            "location_change_authorized": self.has_location_change_authority(),
            "scene_disposition": self.scene_disposition,
            "transition_type": self.transition_type,
            "source_location": self.source_location_path,
            "target_location": self.target_location_path,
        }

    def repair_payload(self) -> dict:
        """Rendering invariants shared by the narrator and its sentence/full repairs."""
        return {**self.validator_payload(), "narrative_person": NARRATIVE_PERSON[self.narrative_person]}

    def narrator_payload(self) -> dict:
        """Four-bans facts plus optional rendering context. Nothing here is an obligation."""
        from app.services.item_prompt_scope import prompt_item_states

        payload = {
            **self.repair_payload(),
            "item_states": [
                {"ref": f"I{index}", **state}
                for index, state in enumerate(prompt_item_states(
                    self.item_states, location_id=self.place_frame.get("location_id"),
                    participant_ids=[self.player_character_id],
                    query=" ".join([self.player_input, *self.observable_consequences,
                                    *[str(receipt) for receipt in self.inventory_receipts()]]),
                ))
            ],
            "allowed_new_npcs": [
                {
                    key: value
                    for key, value in item.model_dump(mode="json").items()
                    if key in {"canonical_name", "role", "description", "appearance", "voice"}
                }
                for item in self.onscreen_introductions
            ],
            "beat_owner": (
                {"id": str(self.beat_owner_id), "name": self.beat_owner_name}
                if self.beat_owner_id else None
            ),
            "name_revealed": (
                {
                    "character": self.addressed_response.speaker_name,
                    "new_name": self.addressed_response.revealed_name,
                }
                if self.addressed_response and self.addressed_response.revealed_name
                else None
            ),
            "place_frame": self.place_frame,
            "objects_here": self.object_names,
            "new_objects": [item.model_dump(mode="json") for item in self.allowed_new_items],
            "new_places": [place.canonical_name for place in self.allowed_new_places],
            "approved_world_move": (
                self.world_move.model_dump(mode="json") if self.world_move else None
            ),
            "resolution": self.resolution,
            "observable_consequences": self.observable_consequences,
            "character_beats": self.character_beats,
            "narration_guidance": self.narration_guidance,
            "dramatic_mode": self.dramatic_mode,
            "pending_player_choice": self.pending_player_choice,
            "allow_new_complication": self.allow_new_complication,
            "complication_source": self.complication_source,
        }
        return {key: value for key, value in payload.items() if value not in (None, "", [], {})}


__all__ = ["CanonEntry", "RelationshipChange", "ExistingNpcArrival", "FactClaim", "FactSlotDefinition", "NewcomerItemHandoff", "PlannedItemIntroduction", "PlannedNpcIntroduction", "PlannedWorldMove", "TurnAuthority"]
