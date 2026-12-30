from __future__ import annotations

import json
from functools import reduce
from operator import or_
from typing import Annotated, Any, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PrivateAttr, create_model, model_validator

from pydantic.json_schema import SkipJsonSchema
from typing_extensions import TypeAliasType

from app.config import settings
from app.models.turn_information import Inquiry
from app.models.item_state import RequestedInventoryAction
from app.models.player_intent import DayPart, IntentActionType, PlayerIntentContract, RelationshipClaim
from app.models.turn import ChatMessage
from app.models.turn_authority import LocalNpcRef
from app.providers.llm_provider import LLMProvider, LLMProviderError
from app.services.entity_identity import identity_key
from app.services.linguistic_intent_analyzer import (
    LinguisticIntentAnalyzer,
    LinguisticParserUnavailable,
)
from app.services.planning_context import (
    action_reference_catalog,
    controlled_id as _controlled_id,
    intent_item_catalog,
    intent_reference_context,
)
from app.services.provider_request_timing import local_span, measured_local, model_schema_json
from app.services.role_model_router import RoleModelRouter, RoleModelSelection
from app.services.turn_performance import reason_scope
from app.services.turn_planner import TurnPlanningError

_INTENT_PROMPT = """[PLAYER INTENT INTERPRETER]
Freeze only the human's voluntary contribution, in Russian. Return PlayerIntentContractDraft.
Never decide feasibility, outcomes, NPC reactions, routes, emotions or next player choices.
summary is a short paraphrase (at most 500 characters); actions is required, ordered, maximum 8.

relationship_claims: for each bond or debt of the hero explicitly claimed or sought, give
a short verbatim evidence span and recognize (establish/acknowledge) or settle (reduce/end).
Set counterparty_id to the present other party when known. A transfer alone, future errand or general conversation is not such a claim. Otherwise [].

inquiries: one short question per distinct piece of information sought, even alongside actions.
Use witness for addressed factual questions, state for questions to the narrator (both action_index=null).
For EACH witness question select witness_actor by the exact present ID and role in Present witness roles,
not merely the name. Two namesakes may answer different questions. Choose unresolved if ambiguous or
absent; do not borrow another person's identity. Null only for a new contact or other sources.
The single dialogue_target is not authority over every inquiry.
For inspection and document reading give the zero-based index in actions BEFORE speech is removed.
Registered documents require item_read and subject_item_id. Use [] for greetings, orders and acts
without an information goal. Do not supply answers.

Speech is NOT an executable action, even in imperative form: "назовись", "объясни, откуда знаешь
меня", "ответь на вопрос" request information. For dialogue-only input use actions=[],
information_request_only=true, addressed_response_requested=true and the current addressee's
designation (or null for unspecified people). A name question also sets identity_reveal_requested.
Do not invent service/interaction/observation actions for asking, speaking or listening to a reply.
spoken_identity_evidence is a verbatim fragment where the human actually introduces the protagonist
to another character now ("Я Ирма Вейс"). Otherwise null: private thoughts, hypothetical, negative,
quoted third-party speech or mere mentions of a name are not an introduction.
Questions to the narrator about existing state use actions=[], information_request_only=true,
world_state_question=true, addressed_response_requested=false; they do not execute the queried event.
A request for a present NPC to do or allow something, or a check addressed to that NPC about
their own earlier decision, is NPC dialogue even in question form. Choose that person's ID
in npc_request_addressee_id. Leave it null for factual questions, greetings and unclear addressees.

Extract actual affirmative world acts only. Negative boundaries and staying put are not acts.
An explicit physical inspection IS observation. Mixed action + dialogue keeps both the real actions
and response flags. Preserve alternatives/conditions in pending_player_choice/protected_player_decisions.
Also preserve every explicit negative action boundary there (e.g. inspect without touching): a
sensory description is not permission to perform a prohibited voluntary action.
Every utterance or act is one entry. Fill evidence_quote first (verbatim span of THIS entry's
predicate). Use contribution_kind for speech or delegation: speech = asking, answering, telling, greeting,
naming oneself, even in imperative form; future_commitment = promising or describing a future
act in speech, never permission to execute it now. Use action_type for a physical attempt now (travel,
inspection, manipulation, inventory, rest), kept even when it may fail; delegated = the player
asks the master to invent the hero's own act, words or choice instead of stating it ("придумай,
что я отвечу", "опиши, что я делаю — выдумывай"). Only the player authors the hero: a delegated
entry is never executed and returns the choice to the player. When present, actor_id = the controlled
character's ID for their own act, or the ID of the present person asked to perform it.
Direction and actor are distinct: "Марта, отдай письмо" asks Марта to give it to the player.
For travel pick place from LOCATION REFERENCES by meaning, not spelling (a spot where an earlier
scene took place has that location's ID; an inn in a known town is new_in:<the town's ID>).
An addressee's physical act is a request, not the speaker's inventory. Preserve its exact
item/operation/target/placement fields and actor_role=addressee; mark the expected response.

movement is the intention to reach another location, even when blocked. Keep the selected endpoint,
never substitute a known place or classify a failed move as interaction. Two committed endpoints
mean two moves; stairs/corridors describing the path to one endpoint are not extra moves.
The compiler resolves routes and discovery. movement_method=ordinary for walking/trying to walk;
requested_companions lists exactly those people the input says move together on this hop, including
a guide the protagonist follows. This is a request, not NPC consent. Do not include bystanders.
teleportation/force/stealth/ability only for explicitly chosen means, never inferred from an obstacle.
An unsuccessful attempted move is still a committed act. Example: "Иду в A, затем пытаюсь пройти
в B; прямого прохода в B нет" => two movement actions, destination_location=A then B, both ordinary.
Keep the second attempt; do not encode the missing passage by deleting its action or changing its type.
Explicitly sequenced commitments all survive: N distinct world acts stated by the human become N
ordered actions of their own types — never collapse "запишу X, потом выйду к причалу" into one step
and never drop the later act because an earlier act dominates the sentence. Connectives alone are
not proof of multiplicity; a commitment the human actually stated is.
Success and blockers are resolved only AFTER this extraction, including for known impossible attempts.
Inventory: use the same catalog reference throughout. Transfer to a person is give with
inventory_target_id, including after an earlier take of that item. A known_occupants ID is a possible
recipient only after reaching that place. Never take again just to give. Drop leaves it at the location.
The catalog tracks individual objects, not all possible supplies. Preparing fresh objects is
item_creation followed by produced_item_action_index and ordinal, even if older examples exist.
For a recipient first met in this input, choose give with npc:1 through npc:4 in order of
introduction. Placement detail describes a physical surface, never a recipient.
For an observation, reading or interaction with one existing item, bind subject_item_id to its
catalogued ID. This identifies the subject without changing custody; do not mix similar documents.
Classify expected_effect by the committed act: item_creation produces a distinct persistent
artifact; item_change physically alters an existing item's properties or a component; ordinary
otherwise. Bind subject_item_id for item_change. Reading alone is not a property change: expected_effect=item_read and subject_item_id identifies
EACH registered document whose contents/fields are requested, including a spoken request for an NPC
to read or dictate it. Such a request is a service world_action, not discarded ordinary speech.
Use one read action per document. A question unrelated to reading remains ordinary speech.
For a view of ANOTHER known place, use observation and observed_location_id for the distant
place. Keep required_location_id for the observer's position only. A sighting is not travel.
A physical inspection of WHO IS HERE after a move is expected_effect=presence_check; the engine
fills its result from current occupants, not old location descriptions, scene goals or history.
Inventory IDs designate WHOLE registered objects. Taking one sheet from a stack, cutting a piece
from fabric or producing a written note is item_creation, never taking/rewriting the whole supply.
The creation intent includes the requested artifact's text/form; source material stays a separate
registered object. Later transfers use produced_item_action_index, never the source material ID.
fetch_person: the human asks someone here to fetch, find or send for a person who is not here.
named_absent_people: the nominative personal name of each person the input speaks of by name
who is not among the physically present characters; [] when none.
Retain every committed return journey, including one expressed by the final placement of an
object back in the original room. It is a separate travel action, not permission for remote placement.
For the first physical pickup of a single unregistered object use item_pickup. A sighting
alone is not a pickup. For a registered object always use inventory take by ID.
For a later inventory action on an object picked up this way or created earlier in THIS input, use
produced_item_action_index of its creation action, with item_id=null. Select produced_item_ordinal
(zero-based) to distinguish the first/second/etc. artifact of that action, in creation order.
An item made on an earlier turn is an existing registered item: use its item_id, never produced_*.
Never substitute the
materials or an older similar artifact. This local reference is bound by the compiler after
the creation is resolved; it does not claim the artifact already exists.
drop releases the item into the place; place deliberately positions it on/in a named surface/container.
For place or reposition, copy the explicitly requested exact destination surface into item_placement_detail.
Reposition changes position within the same room without transferring ownership.
store takes or retains custody while placing an accessible item in the actor's safekeeping.
Unlike place/drop, it does not release custody to the room. Record the requested storage detail.
Do not guess a surface. If no surface was specified leave null.
Other actions carry no inventory fields. rest/wait carry time only when supplied by the human.
Seeking local people sets addressed_response_requested=true, retaining any real movement;
use null when their designation is unknown. Never invent the addressee's future personal name.
"""

_ACTION_TYPES = {
    "service",
    "movement",
    "rest",
    "wait",
    "interaction",
    "observation",
    "inventory",
    "other",
}
_INVENTORY_OPERATIONS = {"take", "drop", "give", "place", "reposition", "store"}


class PlayerActionIntentDraft(BaseModel):
    """LLM-facing draft deliberately avoids cross-field validators.

    Ollama JSON-schema decoding can satisfy field shapes but cannot enforce our semantic conditional
    invariants reliably. Those invariants are normalized deterministically before the public frozen IR
    is constructed. The two semantic anchors are required so native structured decoding cannot satisfy
    this schema with an empty action object.
    """

    model_config = ConfigDict(extra="ignore")

    evidence_quote: str = ""
    contribution_kind: Literal["world_action", "speech", "future_commitment", "delegated"] = "world_action"
    actor_id: str | None = None
    action_type: IntentActionType = "other"
    actor_role: Literal["speaker", "addressee"] = "speaker"
    requested_actor_id: str | None = None
    expected_effect: Literal["ordinary", "item_creation", "item_pickup", "item_change", "item_read", "presence_check", "fetch_person"] = "ordinary"
    intent: str = Field(min_length=2, max_length=500)
    destination_location: str | None = None
    return_to_action_index: int | None = Field(default=None, ge=0, le=7)
    place: str | None = None
    required_location_id: str | None = None
    observed_location_id: str | None = None
    requested_companions: list[str] = Field(default_factory=list, max_length=8)
    movement_method: Literal[
        "ordinary", "special", "teleportation", "force", "stealth", "ability"
    ] = "ordinary"
    item_id: str | None = None
    produced_item_action_index: int | None = Field(default=None, ge=0, le=7)
    produced_item_ordinal: int | None = Field(default=None, ge=0, le=3)
    inventory_operation: str | None = None
    inventory_target_id: str | None = None
    inventory_target_role: str | None = None
    inventory_actor_role: str | None = None
    item_placement_detail: str | None = None
    subject_item_id: str | None = None
    elapsed_time: str | None = None
    time_after: DayPart | None = None


class PlayerIntentContractDraft(BaseModel):
    """Model-facing shape whose structural anchors are mandatory but semantics remain permissive.

    ``summary`` and ``actions`` intentionally have no defaults. With Ollama native JSON-schema
    decoding, defaulted fields are optional in the generated schema; the previous version therefore
    made ``{}`` a fully valid intent response and silently normalized it into an empty turn.
    """

    model_config = ConfigDict(extra="ignore")

    summary: str = Field(min_length=2, max_length=500)
    spoken_identity_evidence: str | None = Field(default=None, max_length=500)
    _speech_before_travel: bool = PrivateAttr(default=False)
    inquiries: list[Inquiry] = Field(default_factory=list, max_length=12)
    relationship_claims: list[RelationshipClaim] = Field(default_factory=list, max_length=4)
    spoken_contributions: list[str] = Field(default_factory=list, max_length=8)
    actions: list[PlayerActionIntentDraft] = Field(max_length=8)
    addressed_response_requested: bool = False
    addressed_character_name: str | None = None
    npc_request_addressee_id: UUID | None = None
    identity_reveal_requested: bool = False
    information_request_only: bool = False
    world_state_question: bool = False
    pending_player_choice: str | None = None
    protected_player_decisions: list[str] = Field(default_factory=list, max_length=8)
    time_advance: DayPart | None = Field(
        default=None, description="The later part of day the player skips to before acting, else null.",
    )
    named_absent_people: list[str] = Field(default_factory=list, max_length=2)


_ActorId = Annotated[str, Field(
    description="ID of who performs it: the controlled character, or the person asked to do it."
)]


class _EntryWire(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_quote: str = Field(
        max_length=500, description="Shortest exact verbatim span of the human input for this entry."
    )


class _ActionWire(_EntryWire):
    # Commit to the act before choosing its performer, including in constrained decoding.
    action_type: IntentActionType
    # Physical variants already carry action_type. Keep accepting older explicit
    # constants, but do not spend output tokens generating a second discriminator.
    contribution_kind: SkipJsonSchema[Literal["world_action"]] = "world_action"
    actor_id: _ActorId
    intent: str = Field(
        min_length=2,
        max_length=500,
        description="Only the voluntary attempted act, without success, failure or obstacles.",
    )


class _MovementWire(_ActionWire):
    action_type: Literal["movement"] = Field(
        description="Intended travel to another location, including attempts that cannot succeed."
    )
    spatial_effect: SkipJsonSchema[Literal["travel"]] = "travel"
    destination_location: str = Field(min_length=1, max_length=255)
    returns_to_earlier_scene: bool = Field(default=False, description=(
        "true when the hero goes back to where an earlier scene took place (a reference with a "
        "scene_opening); place is then that reference's own ID."))
    place: str = Field(description=(
        "Same known place ID (also a spot within earshot of those present, current=true; an "
        "established exit's destination even when the input adds detail); new_in:<ID> for a new "
        "place one leaves earshot to reach, inside that known place; new for one inside none of "
        "them; unresolved when the endpoint is unclear."))
    movement_method: Literal["ordinary", "teleportation", "force", "stealth", "ability"]
    requested_companions: list[str] = Field(default_factory=list, max_length=8)


class _SequenceReturnWire(_ActionWire):
    action_type: Literal["movement"]
    return_to_action_index: int = Field(ge=0, le=7, description=(
        "Return to the SOURCE of this earlier movement in the same input. For A→B→C→A, "
        "the final return references action 0. No destination name or catalog choice is needed."))
    movement_method: Literal["ordinary", "teleportation", "force", "stealth", "ability"]
    requested_companions: list[str] = Field(default_factory=list, max_length=8)


class _InventoryWire(_ActionWire):
    model_config = ConfigDict(extra="forbid", json_schema_extra=lambda schema: schema.setdefault("required", []).append("whole_registered_item"))
    action_type: Literal["inventory"]
    whole_registered_item: Literal[True] = Field(default=True, description="This act concerns the whole registered object, not a portion or new artifact made from it.")
    item_id: UUID
    inventory_operation: Literal["take", "drop", "place", "reposition", "store"]
    item_placement_detail: str | None = Field(default=None, max_length=300)


class _GiveWire(_ActionWire):
    model_config = ConfigDict(extra="forbid", json_schema_extra=lambda schema: schema.setdefault("required", []).append("whole_registered_item"))
    action_type: Literal["inventory"]
    whole_registered_item: Literal[True] = Field(default=True, description="This act concerns the whole registered object, not a portion or new artifact made from it.")
    item_id: UUID
    inventory_operation: Literal["give"]
    inventory_target_id: UUID


class _ProducedInventoryWire(_ActionWire):
    action_type: Literal["inventory"]
    item_id: None = None
    produced_item_action_index: int = Field(ge=0, le=7)
    produced_item_ordinal: int = Field(ge=0, le=3)
    inventory_operation: Literal["take", "drop", "give", "place", "reposition", "store"]
    inventory_target_id: UUID | None = None
    item_placement_detail: str | None = Field(default=None, max_length=300)


class _TimeWire(_ActionWire):
    action_type: Literal["rest", "wait"]
    elapsed_time: str | None = None
    time_after: DayPart | None = None


class _LocalActionWire(_ActionWire):
    action_type: Literal["service", "interaction", "observation", "other"]
    spatial_effect: Literal["local", "none"]
    subject_item_id: UUID | None = None
    expected_effect: Literal["ordinary", "item_creation", "presence_check", "fetch_person"]


class _PickupWire(_ActionWire):
    """First acquisition, before an object has an item ID. Never a registered transfer."""
    action_type: Literal["interaction"]
    spatial_effect: SkipJsonSchema[Literal["local"]] = "local"
    expected_effect: Literal["item_pickup"]
    subject_item_id: None = None


class _PropertyActionWire(_LocalActionWire):
    """Changing or reading an item is an act on that existing item: its ID is required by schema."""
    subject_item_id: UUID
    expected_effect: Literal["item_change", "item_read"]


class _DelegatedWire(_EntryWire):
    contribution_kind: Literal["delegated"]
    actor_id: _ActorId
    intent: str = Field(min_length=2, max_length=500,
                        description="What the player asks the master to invent for the hero.")


class _SpeechWire(_EntryWire):
    contribution_kind: Literal["speech", "future_commitment"]
    actor_id: _ActorId
    intent: str = Field(min_length=2, max_length=500, description="What is said, paraphrased.")
    expected_effect: Literal["ordinary", "item_read", "presence_check", "fetch_person"]
    subject_item_id: UUID | None = None


class _IntentWire(PlayerIntentContractDraft):
    # The verified speech entries own these quotes; _apply_ownership derives the public list.
    spoken_contributions: SkipJsonSchema[list[str]] = Field(default_factory=list, max_length=8)
    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={
            "additionalProperties": False,
            "required": [
                "summary", "actions", "inquiries", "relationship_claims", "protected_player_decisions",
                "addressed_response_requested", "addressed_character_name",
                "identity_reveal_requested", "information_request_only", "world_state_question",
                "time_advance",
                "spoken_identity_evidence", "named_absent_people",
            ],
        },
    )
    # Conditional requirements belong in the model-facing schema: a movement needs a destination,
    # and a transfer needs an item and recipient. Keep the permissive draft for legacy normalization.
    actions: list[_MovementWire | _SequenceReturnWire | _InventoryWire | _GiveWire | _ProducedInventoryWire | _TimeWire | _LocalActionWire
                  | _PickupWire | _PropertyActionWire | _SpeechWire | _DelegatedWire] = (
        Field(max_length=8)
    )

    @model_validator(mode="after")
    def validate_produced_sources(self):
        has_destination = False
        for index, action in enumerate(self.actions):
            if getattr(action, "required_location_id", None) == "arrival" and not has_destination:
                raise ValueError("Arrival requires a preceding movement with a selected destination")
            if getattr(action, "action_type", None) == "movement":
                has_destination = getattr(action, "place", None) != "unresolved"
            departure = getattr(action, "return_to_action_index", None)
            if departure is not None and (
                departure >= index or getattr(self.actions[departure], "action_type", None) != "movement"
            ):
                raise ValueError("A return must reference an earlier movement in this input")
            source = getattr(action, "produced_item_action_index", None)
            if source is None:
                continue
            effect = getattr(self.actions[source], "expected_effect", None) if source < index else None
            if effect not in {"item_creation", "item_pickup"}:
                raise ValueError("A produced item needs an earlier creation or first pickup in THIS input; "
                                 "use the registered item_id for artifacts from previous turns")
            if effect == "item_pickup" and action.produced_item_ordinal != 0:
                raise ValueError("A first pickup identifies a single object")
        return self


_IntentWire.__name__ = "PlayerIntentContractDraft"


def stated_act_wire(wire, acts: tuple[str, ...]):
    """Every stated own act names its covering entry; the schema makes that entry exist."""
    entries = create_model("StatedActEntries", __config__=ConfigDict(extra="forbid"), **{
        f"act_{i}": (int, Field(ge=0, le=len(acts) - 1, description=f"Index of the entry covering: {act}"))
        for i, act in enumerate(acts)})
    actions = wire.model_fields["actions"].annotation
    return create_model("PlayerIntentContractDraft", __base__=wire, stated_act_entries=(entries, ...),
                        actions=(actions, Field(min_length=len(acts), max_length=8)))


def _place_ids(references):
    """Short choices live for one request. Only the underlying IDs leave the decoder."""
    return {f"L{i}": key for i, key in enumerate(references or ())}


def _place_choice(choices):
    return Annotated[Literal[tuple(choices.values())], BeforeValidator(
        lambda value: choices.get(str(value), value), json_schema_input_type=Literal[tuple(choices)],
    )]


@measured_local("schema.intent")
def _intent_wire_model(context_messages: list[ChatMessage], references: dict[str, str] | None = None,
                       visited: tuple[str, ...] = (), *, location_catalog: dict | None = None):
    people = action_reference_catalog(context_messages, "Physically present characters:")
    controlled_id = _controlled_id(context_messages)
    catalog = intent_item_catalog(context_messages)
    if catalog is None:
        # Older contexts only have UUID lists.
        owned = set(action_reference_catalog(context_messages, "Player-owned items:"))
        objects = set(action_reference_catalog(context_messages, "Registered items:"))
        objects.update(action_reference_catalog(context_messages, "Objects physically here:"))
    else:
        owned = {str(item.item_id) for item in catalog.values() if item.owner_id and str(item.owner_id) == controlled_id}
        objects = {str(item.item_id) for item in catalog.values()} - owned

    def item_choice(ids):
        # Expose compact, scoped labels to the model. The frozen contract
        # always receives a verified UUID, including for legacy responses.
        allowed = Literal[tuple(sorted(ids))]
        if not catalog:
            return allowed
        lookup = {ref: str(item.item_id) for ref, item in catalog.items() if str(item.item_id) in ids}
        return Annotated[allowed, BeforeValidator(
            lambda value: lookup.get(str(value), value), json_schema_input_type=Literal[tuple(lookup)],
        )]

    controlled_name = people.get(controlled_id)
    # Legacy/unit contexts may omit catalogs. Production always publishes these sections.
    if catalog is None and not owned and not objects and not people and not references:
        return _IntentWire
    refs = _place_ids(references)
    destinations = {
        **refs, **{f"new_in:{ref}": f"new_in:{key}" for ref, key in refs.items()},
        "new": "new", "unresolved": "unresolved",
    }
    movement = create_model("ReferencedMovement", __base__=_MovementWire,
                            place=(_place_choice(destinations), ...))
    items = item_choice(owned | objects) if owned or objects else None
    speech, local = _SpeechWire, _LocalActionWire
    if items or catalog is not None:
        subject = items | None if items else type(None)
        local = create_model("ReferencedLocalAction", __base__=local, subject_item_id=(subject, None))
        if catalog is not None:
            speech = create_model("ReferencedSpeech", __base__=speech, subject_item_id=(subject, None))
    timed = _TimeWire
    if refs:
        # A premise of a local act is not a travel destination.
        premise = (_place_choice({**refs, "arrival": "arrival"}) | None, Field(default=None, description=(
            "Use arrival ONLY after an earlier movement entry in THIS input with a selected "
            "destination (known ID, new_in, new, or a numbered return). No earlier movement "
            "or an unresolved destination means arrival is invalid. Waiting, observing, "
            "speaking or an earlier turn are not movements. Use a known ID for an independently "
            "required place. Null for an unspecified position, a place only mentioned, or a distant target.")))
        local = create_model("LocatedLocalAction", __base__=local, required_location_id=premise,
                             observed_location_id=(_place_choice(refs) | None, Field(default=None,
                                 description="Distant place seen from here. Null for local acts.")))
        timed = create_model("LocatedTimeAction", __base__=timed, required_location_id=premise)
    variants = [movement, _SequenceReturnWire, timed, _ProducedInventoryWire, speech, _DelegatedWire, local]
    if visited:
        # Going back is a choice among places that already had a scene, never a new twin (replay15 r10).
        variants[:1] = [
            create_model("ReturnMovement", __base__=movement, returns_to_earlier_scene=(Literal[True], ...),
                         place=(_place_choice({ref: key for ref, key in refs.items() if key in visited}), ...)),
            create_model("OnwardMovement", __base__=movement, returns_to_earlier_scene=(Literal[False], ...)),
        ]
    if items:
        variants.append(create_model("ReferencedPropertyAction", __base__=_PropertyActionWire,
                                     subject_item_id=(items, ...)))
        variants.append(create_model(
            "ReferencedInventoryAction", __base__=_InventoryWire,
            item_id=(items, ...),
        ))
    recipients = people.keys() - {controlled_id}
    # Known occupants elsewhere are possible transfer targets, not actors in the origin scene.
    destination_by_person = {
        person: place for place, details in (location_catalog or {}).items() if place in (references or {})
        for person in details.get("known_occupants", {}) if person not in people and person != controlled_id
    }
    solo = controlled_id is not None and set(people) == {controlled_id}
    if controlled_id:
        player_actor = ((SkipJsonSchema[Literal[controlled_id]], controlled_id)
                        if solo else (Literal[controlled_id], ...))
    # Names alone never distinguish recipients. The model binds the intended role
    # from the original player input separately from the physical candidate ID.
    from app.services.custody_identity import namesake_roles
    all_names = {key: value for place in (location_catalog or {}).values()
                 for key, value in place.get("known_occupants", {}).items()} | people
    all_roles = {key: role for place in (location_catalog or {}).values()
                 for key, role in place.get("occupant_roles", {}).items()}
    ambiguous = namesake_roles(all_names, all_roles)
    role_choices = tuple(sorted({role for role in ambiguous.values() if role}))
    extra = ({"inventory_target_role": (Literal[role_choices] | None if role_choices else type(None),
                Field(default=None, description="For a namesake choose the unique registered occupation "
                      "meant by the HUMAN in this act; null if not specified or ambiguous. Do not infer "
                      "it from the selected ID. A bare name cannot authorize a transfer."))}
             if ambiguous else {})
    actor_role = ({"inventory_actor_role": (Literal[role_choices] | None if role_choices else type(None),
                       Field(default=None, description="For a requested inventory act, the unique catalog "
                             "occupation of the namesake asked to PERFORM it, as specified by the human. "
                             "Null for ambiguous/unspecified performer, player, or unique name."))}
                  if ambiguous else {})
    if ambiguous:
        for i, variant in enumerate(variants):
            if issubclass(variant, (_InventoryWire, _ProducedInventoryWire)):
                fields = {**actor_role, **(extra if issubclass(variant, _ProducedInventoryWire) else {})}
                variants[i] = create_model(variant.__name__, __base__=variant, **fields)
    if items and controlled_id:
        variants.append(create_model(
            "ReferencedGiveAction", __base__=_GiveWire,
            actor_id=player_actor,
            item_id=(items, ...),
            inventory_target_id=(Literal[(*sorted(recipients | destination_by_person.keys()), *get_args(LocalNpcRef), *(("unresolved",) if ambiguous else ()))], ...),
            **extra,
        ))
    # Share one closed enum across action variants, scoped to this request.
    present_actor = TypeAliasType("PresentActor", Literal[tuple(sorted(people))]) if people else None
    if objects and recipients:
        variants.append(create_model(
            "ReferencedRequestedGiveAction", __base__=_GiveWire,
            actor_id=(Literal[tuple(sorted(recipients))], ...),
            item_id=(item_choice(objects), ...),
            inventory_target_id=(present_actor, ...), **extra, **actor_role,
        ))
    if people:
        # The actor is a choice among those physically present; nobody else can act.
        # When only the controlled character is present the provider has no
        # decision to make. Validate explicit IDs from older/local responses too.
        actor = player_actor if solo else (present_actor, ...)
        variants = [v if "Give" in v.__name__ else create_model(v.__name__, __base__=v, actor_id=actor)
                    for v in variants]
    if controlled_id:
        variants.append(create_model("PlayerPickup", __base__=_PickupWire, actor_id=player_actor))
    action_model = reduce(or_, variants)

    others = tuple(sorted(name for key, name in people.items() if key != controlled_id))
    request_addressee = Annotated[
        Literal[tuple(sorted(recipients))] | None if recipients else type(None),
        BeforeValidator(lambda value: str(value) if str(value) in recipients else None),
    ]

    claim_model = create_model("PresentBondClaim", __base__=RelationshipClaim,
                               counterparty_id=(request_addressee, None))

    witness_choice = (Literal[(*sorted(recipients), "unresolved")] | None
                      if controlled_id and recipients else Literal["unresolved"] | None)
    inquiry_model = create_model("ReferencedInquiry", __base__=Inquiry,
        witness_actor=(witness_choice, Field(default=None, description=(
            "For a witness question: the exact present speaker ID, or unresolved. "
            "Null only for a new contact or non-witness source."))))

    class ReferencedIntentWire(_IntentWire):
        inquiries: list[inquiry_model] = Field(default_factory=list, max_length=12)
        relationship_claims: list[claim_model] = Field(default_factory=list, max_length=4)
        actions: list[action_model] = Field(max_length=8)
        npc_request_addressee_id: request_addressee = None
        # Present people are a choice; a not-yet-registered designation stays free text.
        addressed_character_name: (Literal[others] | str | None) if others else str | None = None

        @model_validator(mode="after")
        def validate_player_give_sources(self):
            # Intent can reference an earlier acquisition. Only execution proves it succeeded.
            sources = set(owned)
            location = None
            origins = {}
            for index, act in enumerate(self.actions):
                if act.actor_id != controlled_id:
                    continue
                if isinstance(act, (_MovementWire, _SequenceReturnWire)):
                    origins[index] = location
                    location = (origins.get(act.return_to_action_index) if isinstance(act, _SequenceReturnWire)
                                else act.place)
                elif isinstance(act, _InventoryWire) and act.inventory_operation in {"take", "store"}:
                    sources.add(act.item_id)
                elif isinstance(act, _GiveWire):
                    if act.item_id not in sources:
                        raise ValueError("Give requires a held item or an earlier acquisition of the same item")
                    target = destination_by_person.get(act.inventory_target_id)
                    if target is not None and target != location:
                        raise ValueError("A destination recipient needs a preceding move to their location")
            return self

        @model_validator(mode="after")
        def drop_self_address(self):
            # The protagonist is never their own addressee: that is no addressee, not a retry.
            if controlled_name and _compact(self.addressed_character_name).casefold() == controlled_name.casefold():
                self.addressed_character_name = None
            return self

    ReferencedIntentWire.__name__ = "PlayerIntentContractDraft"
    return ReferencedIntentWire


def _compact(value) -> str:
    return " ".join(str(value or "").split())


def _inventory_operation(action: PlayerActionIntentDraft) -> str | None:
    supplied = _compact(action.inventory_operation).casefold()
    if supplied in _INVENTORY_OPERATIONS:
        return supplied
    return None


def _normalized_action(
    player_input: str,
    action: PlayerActionIntentDraft,
    *,
    fallback_intent: str,
) -> dict[str, Any]:
    action_type = _compact(action.action_type).casefold()
    if action_type not in _ACTION_TYPES:
        action_type = "other"

    operation = _inventory_operation(action)
    item_id = _compact(action.item_id) or None
    produced_index = action.produced_item_action_index
    inventory_target_id = _compact(action.inventory_target_id) or None

    # An explicit item identity plus an inventory verb is stronger evidence than a noisy action_type
    # label emitted by the model (for example it occasionally called "put the key on the floor" a
    # movement). Conversely, merely mentioning an entity/item ID must not turn an ordinary switch
    # interaction into inventory manipulation.
    if (item_id or produced_index is not None) and operation:
        action_type = "inventory"

    intent = _compact(action.intent) or fallback_intent
    payload: dict[str, Any] = {
        "action_type": action_type,
        "intent": intent,
        "subject_item_id": action.subject_item_id,
        "required_location_id": action.required_location_id,
        "observed_location_id": action.observed_location_id if action_type == "observation" else None,
        "requested_actor_id": action.requested_actor_id if action_type == "service" else None,
        "expected_effect": action.expected_effect,
        "destination_location": None,
        "item_id": None,
        "produced_item_action_index": None,
        "inventory_operation": None,
        "inventory_target_id": None,
        "item_placement_detail": None,
        "elapsed_time": None,
        "time_after": None,
    }

    destination = _compact(action.destination_location)
    if action_type == "movement" and not destination and action.return_to_action_index is None:
        # No selected place, no trip (ban 4): a local step, not a failed turn.
        action_type = "interaction"
    if action_type == "inventory" and not (
        (item_id or produced_index is not None) and operation and (operation != "give" or inventory_target_id)
    ):
        # Without a catalogued item/operation/recipient nothing changes hands; the act stays local.
        action_type = "interaction"
    if action_type == "inventory" and operation == "reposition" and not _compact(
        action.item_placement_detail
    ):
        # A gesture with no specified surface cannot authorize a placement. Keep a
        # read-only act instead of failing the entire turn or inventing a destination.
        action_type = "observation"
        payload["intent"] = f"Уточнить текущее положение предмета без перемещения: {intent}"[:500]
    payload["action_type"] = action_type

    if action_type == "movement":
        payload["destination_location"] = destination or None
        payload["return_to_action_index"] = action.return_to_action_index
        reference = action.place or ""
        if reference.startswith("new_in:"):
            payload["destination_parent_location_id"] = reference.removeprefix("new_in:")
        elif reference not in ("", "new", "unresolved"):
            payload["destination_location_id"] = reference
        payload["requested_companions"] = list(dict.fromkeys(action.requested_companions))
        payload["movement_method"] = (
            "ordinary" if action.movement_method == "ordinary" else "special"
        )
    elif action_type == "inventory":
        payload.update(
            {
                "item_id": item_id,
                "produced_item_action_index": produced_index,
                "produced_item_ordinal": action.produced_item_ordinal,
                "inventory_operation": operation,
                "inventory_target_id": inventory_target_id if operation == "give" else None,
                "inventory_target_role": action.inventory_target_role if operation == "give" else None,
                "item_placement_detail": (
                    _compact(action.item_placement_detail)[:300] or None
                    if operation in {"place", "reposition", "store"} else None
                ),
            }
        )
    elif action_type in {"rest", "wait"}:
        payload["elapsed_time"] = _compact(action.elapsed_time) or None
        payload["time_after"] = _compact(action.time_after) or None

    if (action.expected_effect in {"item_change", "item_read"}
            and payload["subject_item_id"] is None and payload["item_id"] is None):
        # An unbound effect cannot read or mutate an object. Keep the underlying attempt.
        payload["expected_effect"] = "ordinary"
    return payload


def _inquiries(draft: PlayerIntentContractDraft, actions: list[dict]) -> list[Inquiry]:
    """Keep specific questions, with one source per inspection even if the summary omitted it."""
    result = []
    covered = set()
    for request in draft.inquiries:
        index = request.action_index
        if request.source in {"state", "witness"}:
            request = request.model_copy(update={"action_index": None})
        elif index is not None and index < len(actions):
            covered.add(index)
            if actions[index]["expected_effect"] == "item_read":
                request = request.model_copy(update={"source": "document"})
        result.append(request)
    for index, action in enumerate(actions):
        if index in covered or len(result) >= 12:
            continue
        read = action["expected_effect"] == "item_read"
        if read or action["observed_location_id"] or (
            action["action_type"] == "observation" and action["expected_effect"] == "ordinary"
        ):
            result.append(Inquiry(source="document" if read else "inspection",
                                  action_index=index, question=action["intent"][:200]))
    if not result and draft.world_state_question:
        result.append(Inquiry(source="state", question=draft.summary[:200]))
    return result


def normalize_intent_draft(
    draft: PlayerIntentContractDraft,
    player_input: str,
) -> PlayerIntentContract:
    """Convert permissive model output into strict immutable player authority.

    This boundary is deterministic: irrelevant conditional fields are discarded, typed inventory
    operations are preserved only with authoritative item identity, and the final public model still
    enforces every semantic invariant before anything reaches world-state compilation.
    """

    fallback = _compact(player_input)
    summary = _compact(draft.summary) or fallback
    # A typed errand is a request with a world result, never a mere question (replay16 k2).
    errand = any(action.expected_effect in {"fetch_person", "item_creation", "item_pickup", "item_change", "item_read"}
                 for action in draft.actions)
    source_actions = [] if draft.information_request_only and not errand else list(draft.actions)
    requests = {}
    addressee_owned = False
    for index, action in enumerate(source_actions):
        if action.actor_role == "addressee":
            # The machine owns the role. An addressed act is service for that person,
            # never an inventory mutation by the speaker, even if the human also refused
            # to do it themselves.
            if action.requested_actor_id and (action.item_id or action.produced_item_action_index is not None) and action.inventory_operation:
                requests[index] = RequestedInventoryAction(
                    actor_id=action.requested_actor_id, item_id=action.item_id,
                    produced_item_action_index=action.produced_item_action_index,
                    produced_item_ordinal=action.produced_item_ordinal,
                    operation=action.inventory_operation, target_id=action.inventory_target_id,
                    actor_role=action.inventory_actor_role, target_role=action.inventory_target_role,
                    placement_detail=action.item_placement_detail,
                )
            action.action_type = "service"
            action.item_id = None
            action.produced_item_action_index = None
            action.produced_item_ordinal = None
            action.inventory_operation = None
            action.inventory_target_id = None
            action.item_placement_detail = None
            addressee_owned = True
    actions = [
        _normalized_action(player_input, action, fallback_intent=fallback)
        for action in source_actions
    ]
    # Resolve relative references only after removing speech and delegated entries.
    last_movement = None
    for index, action in enumerate(actions):
        if action["action_type"] == "movement":
            last_movement = index
        elif action["required_location_id"] == "arrival":
            if last_movement is None:
                raise ValueError("Arrival requires a preceding movement")
            action["required_location_id"] = None
            action["required_arrival_index"] = last_movement
    for index, request in requests.items():
        actions[index]["requested_inventory"] = request.model_dump(mode="json")
    if draft.information_request_only or (
        source_actions and all(action.actor_role == "addressee" for action in source_actions)
    ):
        summary = fallback if len(fallback) <= 500 else summary[:500]
    return PlayerIntentContract.model_validate(
        {
            "summary": summary,
            "inquiries": _inquiries(draft, actions),
            "relationship_claims": [claim for claim in draft.relationship_claims if claim.evidence in player_input],
            "speech_before_travel": draft._speech_before_travel,
            "spoken_contributions": [text for text in draft.spoken_contributions if text and text in player_input],
            "spoken_identity_evidence": (
                draft.spoken_identity_evidence
                if draft.spoken_identity_evidence and draft.spoken_identity_evidence in player_input
                else None
            ),
            "actions": actions,
            "addressed_response_requested": (
                bool(draft.addressed_response_requested) or addressee_owned
            ),
            "addressed_character_name": _compact(draft.addressed_character_name) or None,
            "npc_request_addressee_id": draft.npc_request_addressee_id,
            "identity_reveal_requested": bool(draft.identity_reveal_requested),
            "world_state_question": bool(draft.world_state_question),
            "pending_player_choice": _compact(draft.pending_player_choice) or None,
            "time_advance": _compact(draft.time_advance) or None,
            # Whoever the input addresses is here, whatever name they go by (replay16 k2 «Степан»).
            "named_absent_people": [value for raw in draft.named_absent_people if (value := _compact(raw))
                                    and identity_key(value) != identity_key(draft.addressed_character_name or "")],
            "protected_player_decisions": [
                value for raw in draft.protected_player_decisions if (value := _compact(raw))
            ],
        }
    )


class DialogueBeatDraft(BaseModel):
    """One present NPC's response posture, without world effects or written dialogue."""

    model_config = ConfigDict(extra="forbid")

    speaker_id: UUID
    reaction: Literal["cooperate", "hesitate", "decline"]


class MundaneResultDraft(BaseModel):
    """The certain result of one ordinary act that needs nobody and changes nothing (P2 fast path)."""

    model_config = ConfigDict(extra="forbid")

    observable_outcome: str = Field(min_length=4, max_length=400)


_MUNDANE_PROMPT = (
    "\n\nMUNDANE RESULT: when the input is exactly one ordinary act of the controlled character that "
    "cannot fail, needs nobody else and changes nothing in the world (sitting down, sipping one's own "
    "drink, a gesture, a pause), also give mundane_result: one sentence of its observable result. "
    "Use null for anything else: an attempt that could fail, a search or a look for something, an item, "
    "another person, speech, travel, time passing, or any new fact."
)


def is_mundane_contract(contract: PlayerIntentContract) -> bool:
    """Exactly one ordinary own act with no item, person, place, time, choice or question in it."""
    if contract.relationship_claims or contract.inquiries or len(contract.actions) != 1 or contract.addressed_response_requested or contract.time_advance \
            or contract.pending_player_choice or contract.named_absent_people \
            or contract.identity_reveal_requested or contract.world_state_question \
            or contract.spoken_contributions or contract.spoken_identity_evidence \
            or contract.addressed_character_name or contract.npc_request_addressee_id:
        return False
    action = contract.actions[0]
    return (action.action_type in {"interaction", "other"} and action.expected_effect == "ordinary"
            and action.subject_item_id is None and action.requested_inventory is None
            and action.requested_actor_id is None and action.item_id is None
            and not action.destination_location)


class PlayerIntentInterpreter:
    """One typed intent call (quote → kind → actor → place), UD syntax, deterministic ID check."""

    def __init__(
        self,
        router: RoleModelRouter,
        linguistic_analyzer: LinguisticIntentAnalyzer | None = None,
    ):
        self._router = router
        self._provider = LLMProvider()
        self._linguistic_analyzer = linguistic_analyzer or LinguisticIntentAnalyzer()
        self.audit: list[dict] = []
        self.dialogue_beat: DialogueBeatDraft | None = None
        self.mundane_result: MundaneResultDraft | None = None

    @staticmethod
    def _authoritative_context(context_messages: list[ChatMessage]) -> str:
        return intent_reference_context(context_messages)

    def _apply_ownership(self, draft, player_input, controlled_id):
        """Catalogued actor IDs own execution; syntax supplies legacy missing IDs only."""
        for action in draft.actions:
            if action.actor_id and controlled_id:
                action.actor_role = "speaker" if action.actor_id == controlled_id else "addressee"
                action.requested_actor_id = None if action.actor_id == controlled_id else action.actor_id
        syntax = self._linguistic_analyzer.analyze(player_input, [
            action.evidence_quote if action.evidence_quote in player_input else ""
            for action in draft.actions
        ]) if draft.actions else self._linguistic_analyzer.analyze(player_input)
        for index, action_role in enumerate(syntax.action_roles):
            if action_role is not None and index < len(draft.actions):
                action = draft.actions[index]
                if not (action.actor_id and controlled_id):
                    action.actor_role = action_role
        if not syntax.action_roles and syntax.uniform_action_role is not None:
            for action in draft.actions:
                if not (action.actor_id and controlled_id):
                    action.actor_role = syntax.uniform_action_role
        for i in getattr(syntax, "quoted_actions", ()):
            act = draft.actions[i]
            if act.actor_role == "speaker" and act.contribution_kind == "world_action":
                act.contribution_kind = "future_commitment"
        for act in draft.actions:
            if act.contribution_kind == "future_commitment":
                act.contribution_kind = "speech"
                act.expected_effect = "ordinary"
        if any("contribution_kind" in a.model_fields_set for a in draft.actions):
            # Typed kinds decide; a summary flag cannot erase physical acts of a mixed turn.
            draft.information_request_only = all(a.contribution_kind == "speech" for a in draft.actions)
        physical = any("contribution_kind" in a.model_fields_set and a.contribution_kind == "world_action"
                       for a in draft.actions)
        if draft.npc_request_addressee_id is not None:
            draft.world_state_question = False
            draft.addressed_response_requested = True
        elif syntax.information_request_only is True and syntax.information_recipient == "narrator" and not physical:
            draft.information_request_only = True
            draft.world_state_question = True
            draft.addressed_response_requested = False
            draft.addressed_character_name = None
        elif any(a.actor_role == "addressee" and a.contribution_kind == "world_action"
                 for a in draft.actions):
            draft.information_request_only = False
            draft.world_state_question = False
            draft.addressed_response_requested = True
        self.audit.append({"phase": "semantic_ownership", "syntax": syntax.__dict__})
        # Speech entries are not executable, except a spoken errand: someone here is asked to fetch
        # a person, and its outcome must type whom (replay16 k3). Local references follow the shift.
        draft.spoken_contributions = [action.evidence_quote for action in draft.actions
            if action.contribution_kind == "speech" and action.actor_role == "speaker"
            and action.evidence_quote and action.evidence_quote in player_input]
        for action in draft.actions:
            if action.contribution_kind == "speech" and action.expected_effect in {"fetch_person", "item_read"}:
                action.contribution_kind, action.action_type = "world_action", "service"
        if any(action.expected_effect == "item_read" for action in draft.actions):
            draft.information_request_only = False
        # The hero's content comes only from the player: a delegated act returns as their choice (QA-413 D-7).
        delegated = [a.intent for a in draft.actions if a.contribution_kind == "delegated"]
        if delegated and not draft.pending_player_choice:
            draft.pending_player_choice = delegated[0]
        kept = [index for index, a in enumerate(draft.actions) if a.contribution_kind == "world_action"]
        # An acquisition remains in effect through travel. A second take attached
        # to the give is redundant only while the very same item has not been released.
        acquired = set()
        redundant = set()
        for pos, index in enumerate(kept):
            act = draft.actions[index]
            if not act.item_id or not act.inventory_operation:
                continue
            if act.actor_role == "speaker" and act.inventory_operation == "take":
                if act.item_id in acquired and pos + 1 < len(kept):
                    following = draft.actions[kept[pos + 1]]
                    if (following.actor_role == "speaker" and following.inventory_operation == "give"
                            and following.item_id == act.item_id):
                        redundant.add(index)
                acquired.add(act.item_id)
            else:
                acquired.discard(act.item_id)
        kept = [i for i in kept if i not in redundant]
        # Freeze order before removing speech. Mixed speech on both sides of a trip
        # cannot grant all questions to the person left behind.
        departure = next((i for i in kept if draft.actions[i].action_type == "movement"), None)
        speech = [i for i, act in enumerate(draft.actions) if act.contribution_kind == "speech"
                  and act.actor_role == "speaker"]
        draft._speech_before_travel = bool(
            departure is not None and speech and max(speech) < departure
            and all(draft.actions[i].evidence_quote in draft.spoken_contributions for i in speech)
        )
        remap = {old: new for new, old in enumerate(kept)}
        for inquiry in draft.inquiries:
            inquiry.action_index = remap.get(inquiry.action_index)
        draft.actions = [draft.actions[index] for index in kept]
        for action in draft.actions:
            if action.return_to_action_index is not None:
                if action.return_to_action_index not in remap:
                    raise ValueError("A return cannot reference a discarded speech entry")
                action.return_to_action_index = remap[action.return_to_action_index]
            if action.produced_item_action_index is not None:
                if action.produced_item_action_index not in remap:
                    raise ValueError("Produced item reference points to a discarded speech contribution")
                action.produced_item_action_index = remap[action.produced_item_action_index]

    @staticmethod
    def _check_places(draft, references, catalog=None):
        """Deterministic ID check of the typed place choice; no fuzzy matching decides identity."""
        local_moves = set()
        at_origin = True
        for index, action in enumerate(draft.actions):
            if action.action_type != "movement":
                continue
            if action.return_to_action_index is not None:
                # A round trip within this scene has no cross-scene origin.
                # Keep both acts local, including chained returns. Malformed
                # references still fail the earlier wire check.
                if action.return_to_action_index in local_moves:
                    action.action_type = "interaction"
                    action.return_to_action_index = None
                    action.destination_location = None
                    action.place = None
                    local_moves.add(index)
                continue
            reference = action.place or "unresolved"
            # Legacy discovery may resolve a single outgoing route at the origin.
            # Its labels do not identify destinations of later legs or override IDs.
            if reference == "new" and at_origin:
                routes = [key for key, place in (catalog or {}).items()
                          if key in references and any(
                              _compact(action.destination_location).casefold() == _compact(label).casefold()
                              for label in place.get("exit_labels_from_current", []))]
                if len(routes) == 1:
                    reference = routes[0]
            action.place = reference
            if reference == "unresolved" or (
                reference != "new" and reference.removeprefix("new_in:") not in references
            ):
                # An unclear endpoint creates no topology and moves nobody (ban 4).
                local_moves.add(index)
                action.action_type = "interaction"
                action.destination_location = None
                action.place = None
                action.requested_companions = []
            else:
                at_origin = False
                if reference in references:
                    action.destination_location = references[reference]

    async def interpret(
        self,
        selection: RoleModelSelection,
        context_messages: list[ChatMessage],
        player_input: str,
        *,
        location_references: dict[str, str] | None = None,
        location_catalog: dict[str, dict] | None = None,
        dialogue_master: str = "",
        dialogue_focus: str | None = None,
    ) -> PlayerIntentContract:
        self.dialogue_beat = None
        self.mundane_result = None
        references = location_references or {}
        user = (
            "[AUTHORITATIVE CONTEXT]\n"
            + self._authoritative_context(context_messages)
            + "\n\n[LATEST HUMAN INPUT]\n"
            + player_input
        )
        try:
            wire = _intent_wire_model(context_messages, references, tuple(
                key for key, place in (location_catalog or {}).items()
                if place.get("scene_opening") and not place.get("current") and key in references),
                location_catalog=location_catalog)
            if references:
                user += "\n\n[LOCATION REFERENCES]\n" + json.dumps(
                    {ref: (location_catalog or {}).get(key, references[key])
                     for ref, key in _place_ids(references).items()}, ensure_ascii=False)

            with local_span("intent.stated_acts"):
                acts = self._linguistic_analyzer.stated_acts(player_input)
                if acts:
                    wire = stated_act_wire(wire, acts)
            wire = create_model("PlayerIntentContractDraft", __base__=wire,
                                mundane_result=(MundaneResultDraft | None, None))
            dialogue_prompt = ""
            controlled_id = _controlled_id(context_messages)
            people = action_reference_catalog(
                [message for message in context_messages if message.role == "system"],
                "Physically present characters:",
            )
            speakers = tuple(person for person in people if person != controlled_id)
            if controlled_id in people and speakers:
                targets = speakers
                if dialogue_focus in speakers:
                    targets += ("continue",)
                    user += f"\n[Previous contact ID for continue] {dialogue_focus}"
                wire = create_model("PlayerIntentContractDraft", __base__=wire, dialogue_target=(
                    Literal[targets] | None, Field(default=None, description=(
                        "Select the present addressee by ID, including name questions. "
                        "Use continue only for the same contact, null for unknown or ambiguous."
                    )),
                ))
                if dialogue_master:
                    beat = create_model("DialogueBeat", __base__=DialogueBeatDraft,
                                        speaker_id=(Literal[speakers], ...))
                    wire = create_model("PlayerIntentContractDraft", __base__=wire,
                                        dialogue_beat=(beat | None, None))
                    dialogue_prompt = (
                        "\n\nThe following is the only exception to the rule against choosing NPC reactions. "
                        "For a direct conversation with one present NPC that only calls for speech, "
                        "also give dialogue_beat: that NPC's ID and a brief response posture in the "
                        "selected master's style (cooperate, hesitate, decline). "
                        "The narrator writes the dialogue from world context. Use null for any "
                        "action, request for an item or service, new fact, identity reveal, bargain, "
                        "commitment, or other potential change to world state."
                        + dialogue_master
                    )
            with reason_scope("interpret_player_intent"):
                data = await self._router.generate_json(
                    self._provider,
                    selection,
                    [
                        ChatMessage(
                            role="system",
                            content=_INTENT_PROMPT + _MUNDANE_PROMPT + dialogue_prompt
                            + "\n\n[OUTPUT JSON SCHEMA]\n"
                            + model_schema_json(wire),
                        ),
                        ChatMessage(role="user", content=user),
                    ],
                    max_tokens=1000,
                    temperature=settings.PLANNER_TEMPERATURE,
                    response_model=wire,
                )
            self.audit.append(
                {"phase": "intent_generation", "telemetry": dict(self._provider.last_telemetry)}
            )
            draft = PlayerIntentContractDraft.model_validate(data)
            if dialogue_prompt and data.get("dialogue_beat") is not None:
                self.dialogue_beat = DialogueBeatDraft.model_validate(data["dialogue_beat"])
            target = data.get("dialogue_target")
            if target == "continue":
                target = dialogue_focus
            if draft.npc_request_addressee_id is not None:
                request_id = str(draft.npc_request_addressee_id)
                if request_id not in speakers:
                    draft.npc_request_addressee_id = None
                elif target in speakers:
                    draft.npc_request_addressee_id = UUID(target)
                else:
                    target = request_id
            if not target and not draft.addressed_character_name and self.dialogue_beat:
                target = str(self.dialogue_beat.speaker_id)
            if target in speakers:
                draft.addressed_character_name = people[target]
            # A per-question actor is frozen independently; one global name cannot
            # retroactively resolve another explicit but ambiguous question.
            explicit_witnesses = [q for q in draft.inquiries if q.source == "witness"
                                  and q.witness_actor is not None]
            for q in explicit_witnesses:
                if str(q.witness_actor) not in speakers:
                    q.witness_actor = "unresolved"
            if explicit_witnesses:
                for q in draft.inquiries:
                    if q.source == "witness" and q.witness_actor is None:
                        q.witness_actor = "unresolved"
                witness_targets = {q.witness_actor for q in draft.inquiries if q.source == "witness"}
                if (not draft.npc_request_addressee_id and len(witness_targets) == 1
                        and "unresolved" not in witness_targets):
                    target = str(next(iter(witness_targets)))
                    draft.addressed_character_name = people[target]
                elif not draft.npc_request_addressee_id:
                    target = None
                    draft.addressed_character_name = None
            self._apply_ownership(draft, player_input, controlled_id)
            self._check_places(draft, references, location_catalog)
            contract = normalize_intent_draft(draft, player_input)
            if contract.addressed_response_requested and target in speakers:
                contract.addressed_character_id = UUID(target)
            if data.get("mundane_result") is not None and is_mundane_contract(contract):
                self.mundane_result = MundaneResultDraft.model_validate(data["mundane_result"])
            self.audit.append(
                {
                    "phase": "single_pass",
                    "draft": draft.model_dump(mode="json"),
                    "intent": contract.model_dump(mode="json"),
                    "normalization": "deterministic",
                }
            )
            return contract
        except TurnPlanningError:
            raise
        except (LLMProviderError, LinguisticParserUnavailable, ValueError, TypeError) as exc:
            error = TurnPlanningError(f"player intent interpretation failed: {exc}")
            error.telemetry = {
                "phase": "player_intent",
                "provider": dict(self._provider.last_telemetry),
                "audit": list(self.audit),
            }
            raise error from exc


__all__ = [
    "PlayerActionIntentDraft",
    "PlayerIntentContractDraft",
    "MundaneResultDraft",
    "PlayerIntentInterpreter",
    "is_mundane_contract",
    "normalize_intent_draft",
]
