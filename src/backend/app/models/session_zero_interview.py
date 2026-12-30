from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


StarterSlot = Annotated[int, Field(ge=0, le=5)]
LocationLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class SessionZeroStarterNPC(BaseModel):
    """NPC explicitly established by Session Zero as physically present at game start.

    This is a presence contract, not a generic cast list. Characters who merely exist in the
    premise, must be found later, or are only mentioned as background must not be included.
    """

    model_config = ConfigDict(json_schema_extra={"required": ["role", "name", "name_kind"]})
    role: str = Field(min_length=1, max_length=160)
    name: str | None = Field(default=None, max_length=160)
    name_kind: Literal["personal", "provisional"] | None = Field(
        default=None, description="personal for a supplied personal name; provisional for unknown/role labels."
    )
    description: str | None = Field(default=None, max_length=600)
    reason: str | None = Field(default=None, max_length=400)
    current_goal: str | None = Field(default=None, max_length=500)
    present_at_start: bool = True

    @model_validator(mode="after")
    def preserve_typed_name(self) -> SessionZeroStarterNPC:
        # Name binding belongs to the semantic control model, never prose patterns.
        if self.name_kind == "provisional":
            self.name = None
        return self


class ScheduledWorldEvent(BaseModel):
    """A public milestone, distinct from a character's movement between scenes."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["arrival", "departure", "route_change", "other"]
    outcome: str = Field(min_length=4, max_length=300)


class SessionZeroDeadline(BaseModel):
    """Publicly agreed story deadline with an explicit consequence."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=8, max_length=1000)
    due_phase: Literal["dawn", "morning", "day", "evening", "night"] | None = None
    due_event: ScheduledWorldEvent | None = None
    consequence: str = Field(min_length=12, max_length=1000)
    dispatch_items: list[StarterSlot] = Field(default_factory=list, max_length=6, description=(
        "Zero-based starter_items slots this agreed occurrence physically removes "
        "from the mapped world. No optional future handoffs or mere references."))

    @model_validator(mode="after")
    def one_condition(self):
        if (self.due_phase is None) == (self.due_event is None):
            raise ValueError("Specify either a day phase or a world event")
        return self


class SessionZeroStarterItem(BaseModel):
    """Unique, physically present opening prop explicitly established in Session Zero.

    A future clue, a rumour, or an item merely desired by the player is not here.
    """

    model_config = ConfigDict(extra="forbid")
    canonical_name: str = Field(min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=800)
    written_content: str | None = Field(default=None, min_length=1, max_length=2500, description=(
        "The exact inscription agreed during setup, not physical description or a synopsis. "
        "Preserve the original spelling, order and line breaks. Null when the wording is unknown."))
    location_at: StarterSlot | None = Field(default=None, description=(
        "Index in starter_locations for an established remote item, null for the hero's "
        "starting scene or a carried item. Not a shelf/placement detail."))
    initial_placement: str | None = Field(default=None, max_length=300)
    dispatch_at: int | None = Field(default=None, ge=0, le=3)
    held_by_player: bool = False
    responsible_at: StarterSlot | None = Field(default=None, description=(
        "Present NPC slot explicitly accountable for this item, not necessarily its physical holder."))
    keeper_at: StarterSlot | None = Field(default=None, description=(
        "Index of the physically present holder in starter_npcs. Use this instead of a name."))
    held_by_npc: str | None = Field(
        default=None, min_length=1, max_length=160,
        description="Legacy name only. New interviews select keeper_at, not a name.",
    )
    present_at_start: bool = True
    quantity: int | None = Field(default=None, ge=1, le=100000, description=(
        "Countable units it holds (coins in a purse, arrows in a quiver); null when not countable."))

    @model_validator(mode="after")
    def single_holder(self):
        if sum((self.held_by_player, self.held_by_npc is not None, self.keeper_at is not None)) > 1:
            raise ValueError("A starter item cannot have two holders")
        return self


class SessionZeroWorldDraft(BaseModel):
    setting_name: str | None = None
    genre: str | None = None
    premise: str | None = None
    tone: str | None = None
    themes: list[str] = Field(default_factory=list)
    boundaries: list[str] = Field(default_factory=list)
    boundaries_confirmed: bool = False
    rules_system: str | None = None
    world_summary: str | None = None
    play_style: str | None = None
    narrative_style: str | None = None
    content_rating: str | None = None
    starting_location_name: str | None = None
    starting_situation: str | None = None
    starting_day_part: Literal["dawn", "morning", "day", "evening", "night"] | None = None
    scheduled_deadlines: list[SessionZeroDeadline] = Field(default_factory=list, max_length=4)
    starting_scene_title: str | None = None
    starter_npcs: list[SessionZeroStarterNPC] = Field(
        default_factory=list,
        max_length=6,
        description=(
            "Complete list of NPCs physically present in the opening scene. Exclude missing, future, "
            "background-only or merely mentioned people."
        ),
    )
    starter_presence_confirmed: bool = False
    starter_locations: list[LocationLabel] = Field(default_factory=list, max_length=6, description=(
        "Named opening locations other than the hero's starting place, in stable slot order."))
    starter_items: list[SessionZeroStarterItem] = Field(default_factory=list, max_length=6)
    starting_exit_allowed: bool = Field(
        default=False,
        description="The agreed opening establishes an ordinary accessible route outside. False for sealed, trapped or unknown starts.",
    )


class SessionZeroCharacterDraft(BaseModel):
    name: str | None = None
    description: str | None = None
    appearance: str | None = None
    personality: str | None = None
    values: list[str] = Field(default_factory=list)
    fears: list[str] = Field(default_factory=list)
    desires: list[str] = Field(default_factory=list)
    voice: str | None = None
    speech_patterns: str | None = None
    biography: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    first_goal: str | None = None


class SessionZeroInterviewDraft(BaseModel):
    world: SessionZeroWorldDraft = Field(default_factory=SessionZeroWorldDraft)
    character: SessionZeroCharacterDraft = Field(
        default_factory=SessionZeroCharacterDraft
    )


class SessionZeroWorldPatch(BaseModel):
    setting_name: str | None = None
    genre: str | None = None
    premise: str | None = None
    tone: str | None = None
    themes: list[str] | None = None
    boundaries: list[str] | None = None
    boundaries_confirmed: bool | None = None
    rules_system: str | None = None
    world_summary: str | None = None
    play_style: str | None = None
    narrative_style: str | None = None
    content_rating: str | None = None
    starting_location_name: str | None = None
    starting_situation: str | None = None
    starting_day_part: Literal["dawn", "morning", "day", "evening", "night"] | None = None
    scheduled_deadlines: list[SessionZeroDeadline] | None = None
    starting_scene_title: str | None = None
    starter_npcs: list[SessionZeroStarterNPC] | None = Field(default=None, max_length=6, description=(
        "Full cast in stable slot order. Append new people; keep separate homonyms; mark absences in place."))
    starter_presence_confirmed: bool | None = None
    starter_locations: list[LocationLabel] | None = Field(default=None, max_length=6)
    starter_items: list[SessionZeroStarterItem] | None = None
    starting_exit_allowed: bool | None = None


class SessionZeroCharacterPatch(BaseModel):
    name: str | None = None
    description: str | None = None
    appearance: str | None = None
    personality: str | None = None
    values: list[str] | None = None
    fears: list[str] | None = None
    desires: list[str] | None = None
    voice: str | None = None
    speech_patterns: str | None = None
    biography: str | None = None
    capabilities: list[str] | None = None
    limitations: list[str] | None = None
    first_goal: str | None = None


class SessionZeroInterviewPatch(BaseModel):
    world: SessionZeroWorldPatch = Field(default_factory=SessionZeroWorldPatch)
    character: SessionZeroCharacterPatch = Field(
        default_factory=SessionZeroCharacterPatch
    )


class SessionZeroAgentToolCall(BaseModel):
    """Provider-neutral tool call emitted by the Session Zero agent."""

    name: Literal["update_session_zero", "finalize_session_zero"]
    patch: SessionZeroInterviewPatch | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_tool_shape(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        converted = dict(value)
        name = str(converted.get("name") or converted.get("tool") or "")
        aliases = {
            "update": "update_session_zero",
            "update_session": "update_session_zero",
            "save_session_zero": "update_session_zero",
            "finalize": "finalize_session_zero",
            "complete_session_zero": "finalize_session_zero",
        }
        converted["name"] = aliases.get(name, name)
        arguments = converted.get("arguments")
        if converted.get("patch") is None and isinstance(arguments, dict):
            nested = arguments.get("patch")
            converted["patch"] = nested if isinstance(nested, dict) else arguments
        return converted

    @model_validator(mode="after")
    def ensure_update_patch(self) -> SessionZeroAgentToolCall:
        if self.name == "update_session_zero" and self.patch is None:
            self.patch = SessionZeroInterviewPatch()
        return self


class SessionZeroInterviewModelDecision(BaseModel):
    """One natural agent reply plus hidden state-management tool calls."""

    assistant_message: str = Field(min_length=1)
    conversation_disposition: Literal["continue", "start_game"] = Field(
        description=(
            "Semantic handoff decision for this turn. Use start_game whenever the player "
            "meaningfully asks to begin now, regardless of exact wording, or when the session "
            "zero is already creatively sufficient. Use continue only when another conversational "
            "turn is genuinely useful."
        )
    )
    tool_calls: list[SessionZeroAgentToolCall] = Field(default_factory=list)
    question_topics: list[str] = Field(default_factory=list)
    player_delegates: bool = False
    explicit_correction: bool = False
    summary: str | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_provider_shape(cls, value: Any) -> Any:
        """Accept older patch snapshots and common provider aliases."""
        if not isinstance(value, dict):
            return value

        converted = dict(value)
        assistant_message = converted.get("assistant_message")
        if not isinstance(assistant_message, str) or not assistant_message.strip():
            for alias in (
                "question",
                "next_question",
                "message",
                "reply",
                "assistant_response",
                "response",
            ):
                candidate = converted.get(alias)
                if isinstance(candidate, str) and candidate.strip():
                    converted["assistant_message"] = candidate.strip()
                    break
        elif assistant_message.strip() != assistant_message:
            converted["assistant_message"] = assistant_message.strip()

        calls = list(converted.get("tool_calls") or converted.get("actions") or [])
        legacy_patch = converted.get("patch")
        if not isinstance(legacy_patch, dict) and isinstance(converted.get("draft"), dict):
            legacy_patch = converted.get("draft")
        if isinstance(legacy_patch, dict):
            calls.append({"name": "update_session_zero", "patch": legacy_patch})
        if converted.get("ready_to_finalize"):
            calls.append({"name": "finalize_session_zero"})

        finalize_present = any(
            isinstance(item, dict)
            and (item.get("name") or item.get("tool"))
            in {"finalize_session_zero", "finalize", "complete_session_zero"}
            for item in calls
        )
        if "conversation_disposition" not in converted:
            # Legacy fixtures/providers had no explicit semantic handoff field. Preserve their
            # behavior without making free text a source of authority.
            converted["conversation_disposition"] = (
                "start_game" if finalize_present else "continue"
            )
        elif converted.get("conversation_disposition") == "start_game" and not finalize_present:
            # The semantic decision is authoritative. Tool syntax is merely the execution detail.
            calls.append({"name": "finalize_session_zero"})
            finalize_present = True
        converted["tool_calls"] = calls

        normalized_message = converted.get("assistant_message")
        if not isinstance(normalized_message, str) or not normalized_message.strip():
            converted["assistant_message"] = (
                "Основа кампании собрана. Переходим к первой сцене."
                if converted.get("conversation_disposition") == "start_game"
                else (
                    "Я сохранил твой ответ. Что тебе хочется определить дальше — "
                    "героя, мир или стартовую ситуацию?"
                )
            )
        return converted

    @property
    def patch(self) -> SessionZeroInterviewPatch:
        """Compatibility view for older callers and fixtures."""
        for call in self.tool_calls:
            if call.name == "update_session_zero" and call.patch is not None:
                return call.patch
        return SessionZeroInterviewPatch()

    @property
    def ready_to_finalize(self) -> bool:
        """Compatibility view for older callers and fixtures."""
        return any(call.name == "finalize_session_zero" for call in self.tool_calls)


class SessionZeroInterviewDecision(BaseModel):
    """Public decision returned by the service with the accumulated full card."""

    assistant_message: str = Field(min_length=1)
    ready_to_finalize: bool = False
    draft: SessionZeroInterviewDraft = Field(
        default_factory=SessionZeroInterviewDraft
    )
    missing_topics: list[str] = Field(default_factory=list)
    question_topics: list[str] = Field(default_factory=list)
    summary: str | None = None


class SessionZeroInterviewState(BaseModel):
    version: int = 9
    response_language: str = "ru"
    messages: list[dict[str, str]] = Field(default_factory=list)
    draft: SessionZeroInterviewDraft = Field(
        default_factory=SessionZeroInterviewDraft
    )
    pending_user_message: str | None = None
    last_summary: str | None = None
    last_question_topics: list[str] = Field(default_factory=list)
    narrow_question_streak: int = 0
    delegated_fields: list[str] = Field(default_factory=list)
