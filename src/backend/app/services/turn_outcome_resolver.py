from __future__ import annotations

import json
from functools import reduce
from operator import or_
from typing import Annotated, Any, Literal, get_args
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    WrapValidator,
    create_model,
    field_validator,
    model_validator,
)

from pydantic_core import PydanticOmit
from typing_extensions import TypeAliasType

from app.services.llm_usage_tracker import record_decision
from app.models.turn_information import Answer, InformationResult, Inquiry
from app.models.addressed_response import AddressedResponse, RequestOutcome
from app.models.game_master import InitiativePolicy
from app.models.item_state import (
    ItemContentRevelation,
    ItemPropertyChange,
    ItemStateSnapshot,
    NpcItemPlacement,
)
from app.models.player_intent import (
    ActionOutcomeDecision,
    RelationshipClaim,
    ActionResolution,
    DestinationProfile,
    DestinationProfilePatch,
    DestinationProfilePatchSet,
    DramaticMode,
    NpcItemHandoff,
    PlayerIntentContract,
    PlayerItemHandoff,
    TurnOutcomeDecision,
    TurnResolution,
)
from app.models.turn import ChatMessage
from app.models.turn_authority import (
    ActionEffect,
    FactClaim,
    FactSlotDefinition,
    LocalNpcRef,
    MeetingCommitment,
    NewPlaceMeeting,
    RouteMeeting,
    OpenedThread,
    RelationshipChange,
    PlannedItemIntroduction,
    PlannedWorldMove,
    WorldThreadClosure,
)
from app.providers.llm_provider import LLMProvider, LLMProviderError
from app.services.action_plan_compiler import MissingDestinationProfile
from app.services.entity_identity import identity_key
from app.services.name_identity_contract import (
    description_used_as_identity_name,
    is_usable_short_designation,
    repair_introduction_identity,
)
from app.services.planning_context import (
    action_reference_catalog,
    controlled_id as controlled_character_id,
    item_reference_states,
    outcome_reference_context,
)
from app.services.player_intent_contract import contains_cjk
from app.services.provider_request_timing import measured_local, model_schema_json
from app.services.role_model_router import RoleModelRouter, RoleModelSelection
from app.services.starter_identity import present_character_names
from app.services.turn_authority_resolvers import (
    AuthorityResolutionError,
    NpcIntroductionResolver,
)
from app.services.turn_performance import reason_scope
from app.services.turn_planner import TurnPlanningError

_INQUIRY_PROMPT = """\nFor inquiries fill answers.Q0, Q1, ... in order. Keep observable outcomes consistent with them.
Each answered detail must give the value learned, not "the witness answered" or "checked".
When a single direct-inspection answer is the entire observable result of its successful
step, write the specific finding ONCE in answers.Qn.detail and use {"finding":"Qn"} as that
step's observable_outcome if the schema permits it. Use a normal outcome for distinct effects.
Do not paraphrase that same finding again in observable_consequences.
If unavailable give a specific reason. For registered documents copy the exact requested extract.
Witnesses may err, lie or refuse. Each question has its own immutable witness_actor ID.
Answer from that actor's perspective ONLY. For unresolved actor return unavailable.
Never copy witness answer details into generic observable_consequences or character_beats.
Witness answers are published only after actor and presence checks.
Neither testimony nor text read from a document is evidence for established_facts.
On these turns any independent fact must cite its own physical action index in requires.
"""

_OUTCOME_PROMPT = """[FROZEN INTENT OUTCOME RESOLVER]
Resolve only external results of the immutable PLAYER INTENT CONTRACT. Return TurnOutcomeDecisionDraft
with concise Russian strings. No dice, checks, protagonist emotions, extra acts or postponed outcomes.
action_outcomes is required: exactly one result per frozen index, [] when actions=[]. Never add,
merge, reorder or reinterpret acts. auto_success executes now and needs a concrete observable_outcome;
safe_mundane only with auto_success; requires_choice only while the player must still choose.
For each fact, relationship, opening or thread review, requires lists exactly the frozen action
indices needed for that change, [] only if independent. A payment and its debt closure require
the same transfer. Resolve independent requested results separately. Lack of an observer may limit a report
about visitors, but cannot prevent an otherwise possible rest or passage of time. A failed
dependent result does not retroactively cancel earlier successful acts.
An observable_outcome happens where its actor already is: only a movement act changes places,
so never describe walking into another room or place in any other act's outcome.
blocked needs a concrete blocking_reason AND blocking_evidence_ref: select the E-number of the context
line establishing that obstacle or NPC refusal motive. Do not copy/paraphrase a quote or invent one.
An observation may newly find evidence absent/inaccessible; describe that finding without a source ID.
Ordinary inspection succeeds as inspection even when it discovers nothing. Lack of information is
not inability to ask a question. The narrator owns the wording of spoken lines.
Undefined is not established absence: when an accessible, already registered document is opened
or read, resolve its previously unspecified content NOW as a concrete discovery in that action's
observable_outcome. Preserve all established text, author, addressee and other constraints. A blank,
illegible or inaccessible document needs a grounded reason; missing database text is not that reason.
You may supply a brief meaningful message consistent with the agreed premise, without inventing
an accomplished trip, transfer, new physical object or a decision for the hero. Do not ask the player
to author the clue they just earned. Already revealed content is canon: reuse it on rereading.
For EACH act exposing or rereading an existing item's contents, emit item_revelations with its
registered item_id, source action_index and complete content (including signature/instructions).
This is structured discovery authority, not a prose hint. revealed_content in item_states wins
over history and summaries, even when another similar document says something different. Do not
rediscover a different message. A known blank sheet has its own established content too.
Never infer a moral/consent boundary from an explicit request alone; established campaign/NPC boundaries
still apply. Consensual adult material is ordinary content in Mature/18+ campaigns.

The compiler owns topology. Unregistered destinations/outside the scene are not physical blockers.
Evaluate ordered moves in sequence: a later obstacle cannot block an earlier move. reaction is optional
manner of the same result, not a contradictory outcome; leave character_beats empty for action turns.
Independent NPC initiative belongs to the later scene-development phase, after execution.
For a movement outcome, carry_participants names only current companions whose joint movement
is established by the input/context or whose participation you resolve now. Never infer that all
present NPCs follow. A guide leading the protagonist must be included in that movement's roster.

Only physically present people may respond. Existing identities must never be reintroduced, duplicated
or moved from another scene. A question about a present person's name creates no NPC. A genuinely new
encounter needs a typed npc_introductions entry before anyone speaks/appears: short grounded role,
concrete description/appearance, temporary_name=true; stable names require personal_name_evidence.
When introducing a genuine NPC whose immediate objective is known from the
world situation, set current_goal to a concrete, independently actionable aim
grounded in established circumstances (not a generic job title). Do not
fabricate hidden motives for a stranger when none are established.
Travel/inventory/wait without contact normally introduce nobody. For contact-seeking with a
player-only cast you may introduce a grounded local person (never an absent known character); finding
nobody is also a valid result. Anyone who appears must be typed in npc_introductions.

For actions=[] supply at least one short concrete external result in observable_consequences.
Decide the substance of the reply. Leave the exact dialogue to the narrator.
A person observed at observed_location_id belongs there, not here. Use npc_introductions
with that exact observation index, never arriving, resident_slot or a local response.
For response_speaker_name select an exact offered designation, "newcomer" for a single typed
introduction who responds, or null when nobody can be bound. Do not supply an unlisted title. Every newly encountered person must be in
npc_introductions. response_after_action_index is the prerequisite action index if reaching the
addressee requires completing a move first, otherwise null. Introductions likewise carry
after_action_index for the hop that reaches them. A failed prerequisite must not produce
destination people. If a temporary responder introduces themself now, response_revealed_name is
their personal name and response_name_evidence a short self-identification containing it; keep
response_speaker_name as the CURRENT designation so identity binds to the same entity. Do not
reveal or change an already established personal name. Otherwise both revelation fields null.
For a single request to a present NPC to do or allow something, record their actual decision
in request_outcome. Acknowledgment alone is not acceptance. An acceptance does not execute the
request. Use conditional when permission or agreement depends on something; give the condition
in observable_consequences. Use deferred when no decision was made. A refusal with an explanation
must keep the explanation in observable_consequences. Leave request_outcome null for questions
about facts, greetings, and replies with multiple independent outcomes.
Set standalone=true only when plain agreement or refusal fully conveys the result, without
omitting an explanation, condition, new information, or completed action.
If recent published requests include the same attempt, select its turn ID in continuation_of.
Use unchanged only if the prior decision still holds under the current facts. Do not repeat it
as a fresh event. Give the current constraint, what remains possible, or what changed.
For world_state_question state the existing state in observable_consequences without performing it.
No complication without a grounded complication_source.
SESSION AGREEMENTS AND DECISIONS: Agreed conditional promises are standing rules. Evaluate their
conditions against the current input AND established knowledge. An earlier refusal describes an
earlier request, not an eternal ban. Do not grant a conditional promise before its condition is fulfilled;
evaluate that same condition consistently on the first and later requests. State concrete grounds
in the outcome when accepting or refusing. Missing evidence of fulfillment is not fulfillment.
When its condition is now satisfied, honor the agreed promise
unless a specific new established circumstance legitimately superseded it. Never cite the earlier
"no" itself as that circumstance. A genuine changed motive needs its own current source and an
understandable in-world reason. Keep character autonomy; do not invent obstacles to repeat a refusal.
OPEN WORLD: Unspecified ordinary facilities, supplies, prices, schedules and local facts may be
established consistently with the setting. Missing database entries are not evidence of absence,
unavailability, refusal or incapacity. Resolve a requested ordinary service concretely; register
any persistent item it produces and profile a destination when travel is requested. Do not force
success against established scarcity or an NPC's grounded motive. A manipulable object's current
configuration is not an obstacle to the very manipulation requested of it. A negotiated condition
must state the actual scope of the offered benefit, not conceal a necessary unmet prerequisite.

DURABLE ITEMS (item_introductions): A NEW significant physical item confirmed
by the exact approved observable_consequences/auto_success action result (a
found journal, uniquely named key, received note) must have a typed
item_introductions entry with canonical_name, evidence (verbatim substring
containing the name), owned_by_player only when that same outcome confirms
possession. If an item already exists with its ID in authoritative world state,
DO NOT recreate it. Unconfirmed player claims and casual background scenery
are not item introductions.
Every persistent physical artifact created by an action also needs item_introductions, regardless
of how ordinary its material is. An object the player can keep, place or use later is state-bearing,
not backdrop. Distinguish mentioning an object from actually producing one; never promise an
unregistered physical result. Do not recreate an already registered artifact on subsequent turns.
Set after_action_index to the act that actually creates/finds it. Distinct objects explicitly produced by
item_creation can share a name. Their source index and ordinal identify each new object.
For a new written artifact, written_content is its complete literal text, including the text the
human explicitly writes. Persist it at the creation source, not as a property of its source material.
For a faithful reproduction, copy_of_item_id is the existing original's ID; do not invent its content.
COUNTABLE UNITS: item_states.quantity is the typed count and wins over any number in a name.
Units taken out of an item (coins from a purse, to pay or hold) are one new item_introductions
entry with quantity and taken_from_item_id; give source_quantity_before only when the source has
no quantity yet. The source's count then decreases by that ID; never rename the source.
When one action creates multiple artifacts, list them in creation order. Later frozen
produced_item_ordinal values select the corresponding zero-based artifact within that action.
An introduction describes the object's state immediately AFTER ITS SOURCE action, not the final
state after later moves or inventory actions. Subsequent frozen produced_item_action_index
references operate on that same object in sequence. Never create it again for its later placement.
A successful item_pickup introduces exactly one newly found item at that action index with
owned_by_player=true. Later placement and transfer use its original index. If unavailable, block.
expected_effect=item_creation requires a complete item_introductions entry at that successful
source index. expected_effect=item_change requires item_property_changes for the existing subject.
Use stable property_name keys (reuse the keys in item_states.properties) and the resulting value.
Component conditions are properties of their registered parent; do not create a separate entity
for every part. Properties cannot establish custody, identity, location or rewrite revealed_content.
These effects execute before narration. Do not describe an unrecorded physical transformation.

NPC ITEM PLACEMENTS (npc_item_placements): When an accepted frozen service request with
requested_actor_id and subject_item_id makes that NPC place, drop, reposition or stow its item,
record action_index, that exact item_id, operation and placement_detail here. This executes before
narration. Do not announce an unrecorded placement in observable_outcome. Use [] for mere discussion,
refusals, or requests already carrying requested_inventory. Do not grant custody of another holder's
item: the physical executor still checks possession and presence.

NPC-TO-PLAYER HANDOFFS (npc_item_handoffs): For an EXISTING significant item
owned by a physically present NPC who voluntarily hands it to the player in
this turn, provide the registered item_id, registered giver_id and a verbatim
substring of the confirmed successful observable_outcome as evidence. Set
after_action_index to the successful prerequisite index (or null for a purely
NPC-initiated conversational outcome). A player request is NOT consent. Never
claim transfer from an absent NPC, or invent UUIDs. These are not new items.
No prose-only handoffs: any approved transfer of an existing owned item must
be covered by this typed receipt, otherwise resolve without claiming delivery.
A requested_inventory take/store of the player-owned subject already carries the player grant;
accepted execution transfers THAT exact subject. Do not substitute a different catalog item or
add another player_item_handoff for that request.
Set each action's npc_response=accepted when the NPC agrees, refused when they
decline, not_applicable otherwise. A refusal and an accepted handoff cannot
refer to the same act. Handoff evidence describes its public result; it need
not duplicate a substring of another outcome field.
Direction comes from current custody, not the grammatical subject of an imperative.
"Марта, возьмите моё письмо на хранение" is player -> NPC (give), NEVER NPC -> player
(receive). npc_item_handoffs selects only items actually held by its giver now.
"Марта, отдай пока письмо — хочу перенести его" and "верни мне письмо" request
NPC -> player, not a player give. Resolve the present keeper's response, then emit receive only
if the handoff actually happens. A previously established offer/condition, fulfilled by this input,
is valid consent evidence; do not demand a particular imperative or repeat a fulfilled condition.

A frozen give to a local inventory_target_id uses that same cast_id in npc_introductions.
Resolve its acceptance in the action outcome. Do not repeat it as an additional handoff.
PLAYER-TO-NPC HANDOFFS (player_item_handoffs): If the human voluntarily offers an existing
player-owned item to a present NPC, and you resolve that NPC actually accepting it NOW,
return item_id, recipient_id, offer_evidence (verbatim latest human input authorizing the
offer), evidence (verbatim confirmed successful outcome), and after_action_index.
This includes "возьмите письмо на хранение" misclassified as service. NPC consent alone,
a hypothetical question, or past prose never authorizes the player's new act. Without
both an authorized offer and actual acceptance, do not claim possession changed. A generic
service result is not physical evidence: every confirmed handoff requires an inventory receipt.

INDEPENDENT STORY (world_move): the world acts on its own, without player instruction,
by developing one CURRENTLY ACTIVE WORLD THREAD named by thread_id (an
active_conflict, unresolved_beat, tension, deadline, promise/errand or a known NPC goal).
Review EACH thread in thread_reviews. For active return just the evidence anchor, e.g. "E4"
(context/input line) or "A0" (this draft's action result). For uncertainty return "uncertain".
Only for resolved or superseded give an object with status, evidence anchor and requires. A stored intention/old scene note is only a
candidate: check current custody, heard introductions, confirmations and completed acts. A
mere description of someone's presence or an already completed event is not an unfinished agenda.
Mark fulfilled conditions resolved, displaced assumptions superseded, uncertainty uncertain. Never
revoke completed transfers or demand an already heard introduction. The quoted old goal is not
proof it is still unfulfilled. If you cannot cite an anchor, use "uncertain".
A world_move may select only a thread reviewed active with evidence.
For due_event, resolved means the scheduled milestone actually occurs in an action result
this turn. Cite that A-index as evidence. This leaves world_move free for an independent beat.
Choose occurrence on an active thread only for a milestone happening independently of actions.
A proposal, prediction, prior mention, room change or clock alone never confirms it.
The engine supplies the scheduled consequence. Never repeat it in other fields.
OPENED THREADS: when this outcome leaves a new unfinished agenda in the world (a promise someone
made, an errand, a threat that now hangs, a question someone will pursue), type at most one in
opened_threads: a one-sentence summary and the cast IDs it concerns. It is a directorial note for
later world moves, not a fact. Never reopen a candidate thread; most turns open none ([]).
For an agreed future meeting with the hero, open a thread with meeting (actor_id of the
present NPC who agreed, location_id of the agreed place). For an address reached during
this turn use destination_action_index of that movement instead of location_id. For a
new address without travel use new_place and supply its single place_introductions entry. If the meeting depends on a
scheduled due_event, set after_deadline_id to its deadline_id. Otherwise leave it null.
A meeting waiting_for_deadline_id can be cancelled but cannot drive a move or be fulfilled. An accepted request also requires request_outcome. A request alone is
not an agreement. Leave meeting null for other threads. A promise never authorizes movement.
ONE CHANNEL PER CHANGE. A promise, errand or pending agreement is a thread (opened_threads).
A bond between two people (a debt, an alliance, a rivalry) is a relationship (relationship_changes).
A state of one subject (wounded, locked, burning, public) is a fact (established_facts).
Never type the same change in two channels.
ESTABLISHED FACTS: when this outcome makes a durable world state true (someone is now wounded,
a door is now locked, a rumour is now public, a place now burns), type it in
established_facts: subject is a cast or place ID, slot is the [FACT SLOTS] key naming that property,
value is a short literal of the new state. Use slot "new" with new_slot (label, description,
cardinality) only when no listed slot is that property. A fact is world state, not a plan, mood or
agenda. Positions of people and custody of items are never facts here: movement and handoffs own
them. Restating an unchanged fact is not a new fact. Most turns establish none ([]).
RELATIONSHIPS: when this outcome starts, changes or ends a durable relationship between two cast
members (trust, hostility, an alliance, a debt someone now owes or has repaid), type it in
relationship_changes. new: subject and object cast IDs, a stable relation_type and the new state.
revise or end: ref of a [CURRENT RELATIONSHIPS] entry (revise also gives the new state). A paid debt
ends its debt. A passing mood is not a relationship. Most turns change none ([]).
A debt and its repayment deadline are one matter in two records: when this outcome ends the debt
(or keeps the promise), review the thread of that same matter resolved, citing this act.
world_initiative_due=true asks for a development while at least one thread remains active. outcome is one concrete observable development.
Kinds: pressure (a thread tightens), information (news reaches the hero through existing
communication), deadline (due_phase equals the clock phase; one-shot), npc_action (the
thread's actor acts at their own place, or here if present), npc_move (the thread's actor
takes ONE listed available_destinations edge, including to the hero at meeting_location_id), arrival (a
person arrives here: the thread's actor when it has one, such as someone sent for; otherwise
the newcomer typed in world_move.newcomer). When an NPC here agrees to send for a person who is
not in the cast, type that person in that action's sends_for (required for accepted fetch_person).
ABSENT PEOPLE: absent_people registers confirmed personal identities from the candidate mentions.
Include each confirmed person once (temporary_name=false, personal_name_evidence = the verbatim
personal name mention). They stay offscreen. A job, rank, title or unclear designation is not
a personal name. Omit such candidates from absent_people and still resolve the player's request.
Use [] when none can be confirmed. Never invent a personal name or its evidence to fill the list.
PLACES: when a result or world move reveals a concrete place the hero could go that is not a
known place (where someone lives, where the lights were seen), type it in place_introductions:
place=new_in:<ID of the KNOWN PLACE it lies in>, a short name and profile. It becomes a destination.
master_harshness sets how hard independent moves and failures land: gentle = the world
offers, helps and informs, costs stay soft; fair = proportionate costs; harsh = costs land
now, threats press, NPCs pursue their own interest even against the hero.
Never invent a random threat unrelated to the threads. World moves create no items,
change no custody, decide no PC action and move nobody except as their kind states.
Do not use them if there is an unresolved pending_player_choice.
""";

_PROFILE_PROMPT = """[NEW DESTINATION PROFILE ENRICHMENT]
Return exactly DestinationProfilePatchSet, one patch per requested action index. Each request is a
new place the player travels to from the place named in "from". Give its own nominative name, the role of whoever keeps it if it is a public place, and a stable public physical profile: 2-4 Russian sentences, at least 80
characters, ordinary purpose/appearance only. Do not change routes, actions, outcomes or NPCs.
"""

_TRAVEL_PROMPT = """[ОБЫЧНОЕ ПУТЕШЕСТВИЕ: ПРОВЕРКА ФИЗИЧЕСКИХ ПРЕПЯТСТВИЙ]
Действия игрока уже выбраны. Для каждого перехода проверь только наличие конкретного физического
препятствия, установленного контекстом мира или вводом игрока. Если препятствия нет, верни
blocking_reason=null и evidence_quote=null. Если есть — назови его и процитируй дословное основание
в evidence_quote. Не выдумывай запертые двери, охрану, запреты или опасности.

Правила движка: граф проверяется отдельно. Новые места разрешено открывать обычным путешествием;
их регистрация, профиль и новая сцена создаются ПОСЛЕ этой проверки. Отсутствие записи места в БД,
отсутствие его в текущей сцене, нахождение снаружи здания и ещё не исполненный переход НЕ являются
препятствиями. Не проверяй предварительную регистрацию и не требуй подтверждать выбранный адрес.
Не добавляй персонажей, диалог, эмоции героя или дополнительные действия.
Верни OrdinaryTravelObstacles, ровно по одному элементу на каждый action_index.
"""


def ignore_unbound_selection(value, handler):
    # An invalid optional reference cannot grant authority or invalidate the outcome.
    try:
        return handler(value)
    except ValidationError:
        return None

_INLINE_PROFILES = """
For destination_profiles.step_N describe only the new destination of successful action N
(zero-based). Use null for blocked or undecided steps. Give a stable physical profile in
2-4 Russian sentences (at least 80 characters), no story events or new participants.
"""


def _with_profiles(model, indices: tuple[int, ...]):
    if not indices:
        return model
    slot = Annotated[DestinationProfile | None, WrapValidator(ignore_unbound_selection)]
    profiles = create_model("NewDestinations", __config__=ConfigDict(extra="forbid"),
                            **{f"step_{i}": (slot, None) for i in indices})
    return create_model(model.__name__, __base__=model,
                        destination_profiles=(Annotated[profiles | None, WrapValidator(ignore_unbound_selection)], None))


def _bind_profiles(draft, decision: TurnOutcomeDecision):
    profiles = getattr(draft, "destination_profiles", None)
    if profiles is None:
        return
    for result in decision.action_outcomes:
        profile = getattr(profiles, f"step_{result.action_index}", None)
        if profile and result.resolution == "auto_success":
            result.destination = DestinationProfilePatch(action_index=result.action_index, **profile.model_dump())


class TravelObstacleDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action_index: int = Field(ge=0, le=7)
    blocking_reason: str | None
    evidence_quote: str | None


@measured_local("schema.travel")
def _travel_wire_model(action_count: int, *, evidence: str = ""):
    class IndexedTravelObstacle(TravelObstacleDraft):
        action_index: Literal[tuple(range(action_count))]

    class OrdinaryTravelObstacles(BaseModel):
        model_config = ConfigDict(extra="forbid")
        obstacles: list[IndexedTravelObstacle] = Field(
            min_length=action_count, max_length=action_count
        )

        @model_validator(mode="after")
        def validate_grounding(self):
            indices = [item.action_index for item in self.obstacles]
            if sorted(indices) != list(range(action_count)):
                raise ValueError(
                    f"travel obstacles must cover exactly indices {list(range(action_count))}"
                )
            for item in self.obstacles:
                quote = (item.evidence_quote or "").strip()
                if (item.blocking_reason or "").strip() and (not quote or quote not in evidence):
                    # An ungrounded blocker has no authority: the trip simply proceeds.
                    item.blocking_reason = None
                    item.evidence_quote = None
            return self

    return OrdinaryTravelObstacles


def solo_physical_presence(context_messages: list[ChatMessage]) -> bool:
    """True when the authoritative scene lists at most one physically present character.

    Empty companion cast is structural identity from scene state, not a genre keyword scan.
    """
    return len(present_character_names(context_messages)) <= 1


def is_pure_ordinary_travel(contract: PlayerIntentContract) -> bool:
    """True when frozen intent is ordinary movement only — not contact-seeking.

    Mirrors the ordinary-travel short-circuit purity check: all actions are ordinary
    movement, no addressed response / pending choice, and the summary does not carry
    extra contact-seeking substance beyond the movement intents.
    """
    if (
        not contract.actions
        or contract.inquiries or contract.relationship_claims
        or contract.addressed_response_requested
        or contract.pending_player_choice
        or any(action.action_type != "movement" for action in contract.actions)
        or any(action.movement_method != "ordinary" for action in contract.actions)
        or any(action.requested_companions for action in contract.actions)
    ):
        return False
    action_focus = " ".join(
        f"{action.intent or ''} {action.destination_location or ''}" for action in contract.actions
    ).strip()
    if not action_focus:
        return False
    summary = (contract.summary or "").strip()
    return (
        summary == action_focus
        or summary in action_focus
        or (action_focus in summary and len(summary) <= len(action_focus) + 24)
    )


def seeks_contact_or_presence(contract: PlayerIntentContract) -> bool:
    """Contact/presence/exploration intent from frozen IR signals only.

    Pure ordinary travel is not contact-seeking: Soft Keeper must not soft-stall a
    committed move by forcing introduce_contact / atmosphere-only recovery.
    Movement that shares a turn with interaction/observation/address still seeks contact.
    """
    if contract.addressed_response_requested:
        return True
    if is_pure_ordinary_travel(contract):
        return False
    return any(
        action.action_type in {"interaction", "service", "observation", "movement"}
        for action in contract.actions
    )




class ActionOutcomeDraft(BaseModel):
    """LLM-facing outcome shape without cross-field semantic validators."""

    model_config = ConfigDict(extra="ignore")

    action_index: int = Field(ge=0, le=7)
    resolution: ActionResolution
    safe_mundane: bool = False
    npc_response: Literal["accepted", "refused", "not_applicable"] = "not_applicable"
    # Decided before the result is written (strict decoding emits fields in order, null explicit);
    # an invalid arrival goes to schema repair instead of silently vanishing (B9 T10 «речник»).
    arriving: OutcomeNpcIntroductionDraft | None = Field(
        default=None, description="A person not yet present whom this result brings here.")
    sends_for: OutcomeNpcIntroductionDraft | None = Field(
        default=None, description=(
            "A person not in the cast whom an NPC agrees in this result to fetch, find or send for: "
            "they exist from now on, offscreen; current_goal says why they would come."))
    observable_outcome: str | None = None
    reaction: str | None = None
    blocking_reason: str | None = None
    blocking_evidence_quote: str | None = None
    blocking_evidence_ref: str | None = None
    carry_participants: list[str] = Field(default_factory=list, max_length=8)


class OutcomeNpcIntroductionDraft(BaseModel):
    model_config = ConfigDict(extra="ignore")

    canonical_name: str = Field(min_length=2, max_length=120)
    cast_id: str | None = None
    # The decoder holds the short-designation shape (<=5 words, no list punctuation): no retry.
    role: str = Field(min_length=2, max_length=40, pattern=r"^[^,;:\s]+( [^,;:\s]+){0,4}$")
    current_goal: str | None = Field(default=None, max_length=500)
    description: str = Field(min_length=32, max_length=800)
    appearance: str = Field(min_length=32, max_length=800)
    voice: str | None = None
    temporary_name: bool = True
    personal_name_evidence: str | None = None
    reason: str = Field(min_length=2, max_length=500)
    after_action_index: int | None = Field(default=None, ge=0, le=7)
    resident_slot: str | None = Field(default=None, description="ID of the place this person keeps.")

    @model_validator(mode="after")
    def validate_identity(self):
        # Run this inside the provider's bounded schema-repair loop, before compilation.
        if contains_cjk(self.role):
            raise ValueError("NPC identity needs a short readable grounded role")
        if not is_usable_short_designation(self.role):
            raise ValueError("NPC role must be a short designation, not a description blurb")
        if description_used_as_identity_name(
            self.canonical_name, role=self.role, description=self.description
        ):
            # Prefer repairing to the short role rather than dropping a contact intro entirely.
            # Mutate in place: pydantic __init__ ignores a replaced model returned from validators.
            repaired = repair_introduction_identity(self)
            self.canonical_name = repaired.canonical_name
            self.temporary_name = True
            self.personal_name_evidence = None
        if not is_usable_short_designation(self.canonical_name):
            raise ValueError(
                "NPC canonical_name must be a short personal name or short role, not a description"
            )
        NpcIntroductionResolver.sanitize_introductions([self])
        return self


ActionOutcomeDraft.model_rebuild()


class PlaceIntroductionDraft(BaseModel):
    canonical_name: str = Field(min_length=2, max_length=80)
    profile: str = Field(min_length=32, max_length=600)
    place: str = Field(description="new_in:<ID of the known place it lies in>")


LOCAL_NPCS = get_args(LocalNpcRef)


class OpenedThreadDraft(ActionEffect):
    summary: str = Field(min_length=12, max_length=300)
    related: list[str] = Field(default_factory=list, max_length=4)
    meeting: MeetingCommitment | NewPlaceMeeting | RouteMeeting | None = None


class RelationshipChangeDraft(ActionEffect):
    op: Literal["new", "revise", "end"]
    ref: str | None = None
    subject: str | None = None
    object: str | None = None
    relation_type: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def shape_per_op(self):
        if self.op == "new":
            if self.ref is not None or not (self.subject and self.object and self.relation_type and self.description):
                raise ValueError("a new relationship gives subject, object, relation_type and description")
        elif self.ref is None or (self.op == "revise" and not self.description):
            raise ValueError("revise/end name a current relationship ref; revise gives its new state")
        return self


class FactClaimDraft(ActionEffect):
    subject: str
    slot: str
    new_slot: FactSlotDefinition | None = None
    value: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def new_slot_only_for_new(self):
        if (self.slot == "new") != (self.new_slot is not None):
            raise ValueError('new_slot is required for slot "new" and forbidden otherwise')
        return self


class RequestOutcomeDraft(BaseModel):
    condition: str | None = Field(default=None, max_length=300, description=(
        "Only for conditional: the NPC's actual terms in a short player-facing Russian sentence. "
        "No execution or invented details. Otherwise null."))
    decision: Literal["accepted", "refused", "conditional", "deferred", "unchanged"]
    continuation_of: str | None = None
    standalone: bool = False


class TurnOutcomeDecisionDraft(BaseModel):
    """Permissive semantic draft with a mandatory action coverage field.

    Cross-field meaning is normalized later, but ``action_outcomes`` has no default on purpose.
    Otherwise Ollama's native schema considers ``{}`` valid and an actionful turn can silently become
    an empty decision before deterministic coverage checks ever get useful evidence.
    """

    model_config = ConfigDict(extra="ignore")

    action_outcomes: list[ActionOutcomeDraft] = Field(max_length=8)
    npc_introductions: list[OutcomeNpcIntroductionDraft] = Field(default_factory=list, max_length=4)
    absent_people: list[OutcomeNpcIntroductionDraft] = Field(default_factory=list, max_length=2, description=(
        "Named people spoken of but not here and not in the cast: typed offscreen, identity reserved."))
    place_introductions: list[PlaceIntroductionDraft] = Field(default_factory=list, max_length=1)
    item_introductions: list[PlannedItemIntroduction] = Field(default_factory=list, max_length=4)
    npc_item_placements: list[NpcItemPlacement] = Field(default_factory=list, max_length=8)
    npc_item_handoffs: list[NpcItemHandoff] = Field(default_factory=list, max_length=4)
    player_item_handoffs: list[PlayerItemHandoff] = Field(default_factory=list, max_length=4)
    item_revelations: list[ItemContentRevelation] = Field(default_factory=list, max_length=4)
    item_property_changes: list[ItemPropertyChange] = Field(default_factory=list, max_length=8)
    world_move: PlannedWorldMove | None = None
    opened_threads: list[OpenedThreadDraft] = Field(default_factory=list, max_length=1)
    established_facts: list[FactClaimDraft] = Field(default_factory=list, max_length=4)
    relationship_changes: list[RelationshipChangeDraft] = Field(default_factory=list, max_length=4)
    resolution: TurnResolution = "success"
    observable_consequences: list[str] = Field(default_factory=list, max_length=4)
    response_speaker_name: str | None = Field(default=None, max_length=120)
    request_outcome: RequestOutcomeDraft | None = None
    response_after_action_index: int | None = Field(default=None, ge=0, le=7)
    response_revealed_name: str | None = Field(default=None, max_length=120)
    response_name_evidence: str | None = Field(default=None, max_length=500)
    character_beats: list[str] = Field(default_factory=list, max_length=6)
    narration_guidance: list[str] = Field(default_factory=list, max_length=6)
    dramatic_mode: DramaticMode = "calm"
    allow_new_complication: bool = False
    complication_source: str | None = None

    @field_validator("npc_introductions", mode="before")
    @classmethod
    def drop_invalid_npc_introductions(cls, value):
        """Drop ungrounded/CJK intros; keep usable outcomes instead of failing the draft."""
        if value is None:
            return []
        if not isinstance(value, list):
            return value
        kept = []
        for item in value:
            try:
                OutcomeNpcIntroductionDraft.model_validate(item)
            except (ValidationError, ValueError, TypeError):
                continue
            kept.append(item)
        return kept


@measured_local("schema.outcome")
def _bound_fact_claims(
    drafts: list[FactClaimDraft], slots: dict[str, dict], subjects: dict[str, str],
) -> list[FactClaim]:
    """Bind catalog keys to TE2 IDs. One claim per (subject, existing slot): the first one stands."""
    claims, keys = [], set()
    for draft in drafts:
        slot = slots.get(draft.slot)
        key = (draft.subject, draft.slot)
        if draft.subject not in subjects or (slot is None and draft.new_slot is None) or (slot and key in keys):
            continue
        keys.add(key)
        claims.append(FactClaim(
            requires=draft.requires, subject_entity_id=UUID(draft.subject), subject_name=subjects[draft.subject],
            semantic_type_id=UUID(slot["semantic_type_id"]) if slot else None,
            new_slot=None if slot else draft.new_slot,
            slot_label=slot["label"] if slot else draft.new_slot.label,
            value=_compact(draft.value) or draft.value,
        ))
    return claims


def _claim_parties(hero_id: str | None, claim: RelationshipClaim) -> set[str]:
    return {str(ref) for ref in (hero_id, claim.counterparty_id) if ref}


def _reviewed_changes(reviews: BaseModel, contract: PlayerIntentContract,
                      hero_id: str | None, relations: dict[str, dict]):
    """Keep nullable slots in order. Only independent pairs may use the remaining budget."""
    changes = []
    reserved = []
    for index, claim in enumerate(contract.relationship_claims):
        change = getattr(reviews, f"B{index}")
        reserved.append(_claim_parties(hero_id, claim))
        if change and claim.kind == "settle" and contract.actions and not change.requires:
            change = change.model_copy(update={"requires": None})
        changes.append(change)
    for change in getattr(reviews, "other", []):
        row = relations.get(change.ref)
        pair = {row["subject_id"], row["object_id"]} if row else {change.subject, change.object}
        if not any(parties <= pair for parties in reserved):
            changes.append(change)
    return changes


def _bound_relationship_changes(
    drafts: list[RelationshipChangeDraft | None], relations: dict[str, dict], cast: set[str],
    local_refs: set[str] | None = None, claim_count: int = 0,
) -> list[RelationshipChange]:
    """A new relationship between two distinct IDs (at most one local reference);
    a revision/end of one current row, once."""
    changes, touched = [], set()
    local_refs = local_refs or set()
    sides = cast | local_refs
    for index, draft in enumerate(drafts):
        if draft is None:
            continue
        claim_index = index if index < claim_count else None
        if draft.op == "new":
            if draft.subject not in sides or draft.object not in sides or draft.subject == draft.object:
                continue
            pending = local_refs.intersection((draft.subject, draft.object))
            if len(pending) > 1:
                continue
            bound = {side: None if value in pending else UUID(value)
                     for side, value in (("subject_id", draft.subject), ("object_id", draft.object))}
            changes.append(RelationshipChange(
                op="new", claim_index=claim_index, requires=draft.requires, **bound, newcomer_ref=next(iter(pending), None),
                relation_type=_compact(draft.relation_type), description=_compact(draft.description)))
            continue
        row = relations.get(draft.ref)
        if row is None or draft.ref in touched:
            continue
        touched.add(draft.ref)
        changes.append(RelationshipChange(
            op=draft.op, claim_index=claim_index, requires=draft.requires,
            relationship_id=UUID(row["id"]), subject_id=UUID(row["subject_id"]),
            object_id=UUID(row["object_id"]), relation_type=row["relation_type"],
            description=_compact(draft.description) if draft.op == "revise" else row["description"]))
    return changes


def _outcome_wire_model(
    action_count: int,
    *,
    inquiries: tuple[Inquiry, ...] = (),
    relationship_claims: tuple[RelationshipClaim, ...] = (),
    allow_choice: bool = True,
    evidence: str | None = None,
    ordinary_movement_destinations: dict[int, str] | None = None,
    observation_indices: set[int] | None = None,
    remote_indices: set[int] | None = None,
    allow_introductions: bool = True,
    present_names: list[str] | None = None,
    movement_indices: set[int] | None = None,
    allow_name_revelation: bool = True,
    bound_response_speaker: str | None = None,
    addressee_elsewhere: bool = False,
    resident_slots: list[str] | None = None,
    required_slot: str | None = None,
    new_destination_contact: bool = False,
    handoff_states=None,
    frozen_gives: set[str] | None = None,
    custody_parties: dict[int, str] | None = None,
    controlled_id: str | None = None,
    present_ids: set[str] | None = None,
    discovery_targets: dict[int, str] | None = None,
    required_effects: dict[int, str] | None = None,
    required_artifact_counts: dict[int, int] | None = None,
    world_threads: dict[str, bool] | None = None,
    world_kinds: tuple[str, ...] = (),
    world_required: bool = False,
    last_world_kind: str | None = None,
    known_places: tuple[str, ...] = (),
    required_absent: tuple[str, ...] | None = None,
    known_cast: dict[str, str] | None = None,
    npc_placement_targets: dict[int, str] | None = None,
    thread_sources: dict[str, dict] | None = None,
    review_evidence: str = "",
    recent_request_ids: tuple[str, ...] | None = None,
    fact_slots: dict[str, dict] | None = None,
    relations: dict[str, dict] | None = None,
) -> type[TurnOutcomeDecisionDraft]:
    """Constrain only structural coverage at the model boundary.

    The model remains free to describe each external result permissively. The list cardinality is not
    semantic inference, though: it is already known exactly from frozen player authority, so native
    structured decoding should enforce it instead of allowing a vacuous list through to later guards.
    """

    sources = _evidence_sources(evidence or "")
    reference_type = Literal[tuple(sources)] | None if sources else str | None
    participant_type = Literal[tuple(present_names)] if present_names else str
    prerequisite_type = Literal[tuple(range(action_count))] | None if action_count else type(None)
    revealed_name_type = str | None if allow_name_revelation else type(None)
    # With other people here the answering person is a closed choice; "newcomer" is this turn's introduction.
    # A known addressee who is elsewhere cannot answer here: the response is a typed silence.
    speaker_type = (type(None) if addressee_elsewhere
                    else Literal[bound_response_speaker] | None if bound_response_speaker
                    else Literal[(*present_names, "newcomer")] | None if present_names is not None
                    else str | None)

    slot_type = Literal[tuple(resident_slots)] | None if resident_slots else type(None)
    npc_model = OutcomeNpcIntroductionDraft
    if known_cast is not None:
        choice = Literal[(*known_cast, *LOCAL_NPCS)]

        class BoundNpc(OutcomeNpcIntroductionDraft):
            cast_id: choice = Field(description=(
                "Use existing cast ID for a known person. Assign each new person a unique npc:1..npc:4 and reuse it in handoffs and relationships. A new person needs a distinct "
                "grounded identity; never manufacture a second cast member by numbering an existing role."))

            @model_validator(mode="after")
            def bind_cast(self):
                if self.cast_id in known_cast:
                    self.canonical_name = known_cast[self.cast_id]
                else:
                    # Test the grounded identity BEFORE campaign-unique label allocation.
                    # A role collision is ambiguity, not permission to invent "Role 2".
                    [grounded] = NpcIntroductionResolver.sanitize_introductions([self])
                    if identity_key(grounded.canonical_name) in {
                        identity_key(name) for name in known_cast.values()
                    }:
                        raise ValueError(
                            "Newcomer conflicts with existing cast; select its cast ID or provide "
                            "a distinct grounded identity for a different person"
                        )
                return self

        npc_model = BoundNpc
    absent_model = npc_model
    if required_absent:
        absent_model = create_model("FrozenMentionNpc", __base__=npc_model,
            mentioned_name=(Literal[required_absent], Field(default=None, description=(
                "Which exact frozen input mention this record resolves. Preserve its spelling here; "
                "cast_id/canonical_name identify the person, correcting a typo only by selecting an "
                "existing cast ID. Never create a twin for an inflection or misspelling."))))
        absent_model.model_config["json_schema_extra"] = lambda schema: schema.setdefault(
            "required", []).append("mentioned_name")
    if required_absent is not None:
        frozen_mentions = {identity_key(name) for name in required_absent}

        def optional_person(value, handler):
            # Isolate each optional registration. Mandatory action outcomes, item
            # disclosures and visible NPC slots retain their original validation.
            try:
                item = handler(value)
            except ValidationError as exc:
                reason = exc.errors(include_input=False)[0]["type"]
            else:
                mention = identity_key(getattr(item, "mentioned_name", None) or item.canonical_name)
                if (mention in frozen_mentions and not item.temporary_name
                        and _compact(item.personal_name_evidence)
                        and (item.cast_id in (known_cast or {})
                             or identity_key(item.canonical_name) == mention)):
                    return item
                reason = "unconfirmed_identity"
            record_decision("validation_failures", "omitted",
                            {"field": "absent_people", "reason": reason}, role="planner")
            raise PydanticOmit()

        absent_model = Annotated[absent_model, WrapValidator(optional_person)]
    arrival_type = npc_model | None if allow_introductions else type(None)
    npc_handoff_model = NpcItemHandoff
    player_handoff_model = PlayerItemHandoff
    npc_handoffs_allowed = player_handoffs_allowed = True
    revelation_model = ItemContentRevelation
    property_model = ItemPropertyChange
    copy_reference_type = UUID | None
    revelations_allowed = action_count > 0
    if handoff_states is not None:
        item_ids = tuple(str(item.item_id) for item in handoff_states)
        copy_reference_type = Literal[item_ids] | None if item_ids else type(None)
        revelation_model = create_model(
            "ReferencedItemRevelation", __base__=ItemContentRevelation,
            item_id=(Literal[item_ids] if item_ids else type(None), ...),
            action_index=(Literal[tuple(range(action_count))] if action_count else type(None), ...),
        )
        property_model = create_model(
            "ReferencedItemPropertyChange", __base__=ItemPropertyChange,
            item_id=(Literal[item_ids] if item_ids else type(None), ...),
            action_index=(Literal[tuple(range(action_count))] if action_count else type(None), ...),
        )
        revelations_allowed = bool(item_ids and action_count)
        recipients = tuple(sorted((present_ids or set()) - {controlled_id}))
        npc_items = {str(item.item_id): str(item.owner_id) for item in handoff_states
                     if str(item.owner_id) in recipients}
        player_items = tuple(str(item.item_id) for item in handoff_states
                             if str(item.owner_id) == controlled_id and str(item.item_id) not in (frozen_gives or ()))
        npc_handoffs_allowed = bool(npc_items)
        # "newcomer" is the person met this turn (QA-413 D-3: a coin for the boy who just came up).
        handoff_recipients = (*recipients, *LOCAL_NPCS) if allow_introductions else recipients
        player_handoffs_allowed = bool(player_items and handoff_recipients)

        class ReferencedNpcHandoff(NpcItemHandoff):
            item_id: Literal[tuple(npc_items)] if npc_items else type(None)
            giver_id: Literal[tuple(sorted(set(npc_items.values())))] if npc_items else type(None)

            @model_validator(mode="after")
            def correct_giver(self):
                if npc_items.get(str(self.item_id)) != str(self.giver_id):
                    raise ValueError("NPC handoff giver must be the actual current holder")
                return self

        class ReferencedPlayerHandoff(PlayerItemHandoff):
            newcomer_ref: None = None
            item_id: Literal[player_items] if player_items else type(None)
            recipient_id: Literal[handoff_recipients] if handoff_recipients else type(None)

        npc_handoff_model = ReferencedNpcHandoff
        player_handoff_model = ReferencedPlayerHandoff

    class IndexedNpcIntroductionDraft(npc_model):
        after_action_index: prerequisite_type = None
        resident_slot: slot_type = None

    class IndexedItemIntroduction(PlannedItemIntroduction):
        after_action_index: prerequisite_type = None
        copy_of_item_id: copy_reference_type = None
        taken_from_item_id: copy_reference_type = None
        reserved_item_id: None = None

    if (bound_response_speaker or remote_indices) and action_count:
        # When an act can reveal somebody elsewhere, its index owns the introduction.
        IndexedNpcIntroductionDraft = create_model(
            "ArrivingNpcIntroductionDraft", __base__=IndexedNpcIntroductionDraft,
            after_action_index=(Literal[tuple(range(action_count))], Field(
                description="Frozen action where this person is first seen. Distant observation keeps them there.")),
        )

    if movement_indices and not required_slot:
        # A trip brings only the traveler: at the destination only its typed residents appear (A10 T5).
        IndexedNpcIntroductionDraft = create_model(
            "ResidentOnlyNpcIntroductionDraft", __base__=IndexedNpcIntroductionDraft,
            resident_slot=(Literal[tuple(resident_slots)], ...) if resident_slots else (type(None), None),
        )

    if movement_indices and (resident_slots or new_destination_contact):
        # No encounter at the destination until the last trip actually succeeds.
        IndexedNpcIntroductionDraft = create_model(
            "DestinationEncounter", __base__=IndexedNpcIntroductionDraft,
            after_action_index=(Literal[max(movement_indices)], max(movement_indices)),
        )

    if required_slot:
        # An unfilled resident slot of this place: its keeper is introduced now.
        IndexedNpcIntroductionDraft = create_model(
            "ResidentNpcIntroductionDraft", __base__=IndexedNpcIntroductionDraft,
            resident_slot=(Literal[required_slot], ...),
        )

    if movement_indices and remote_indices and not required_slot:
        # A sighting has its own source, never the destination keeper's travel index.
        sighting = create_model(
            "DistantSighting", __base__=npc_model,
            after_action_index=(Literal[tuple(sorted(remote_indices))], ...),
            resident_slot=(type(None), None),
        )
        IndexedNpcIntroductionDraft = (IndexedNpcIntroductionDraft | sighting
                                       if resident_slots or new_destination_contact else sighting)

    placement_model = NpcItemPlacement
    if npc_placement_targets is not None:
        targets = npc_placement_targets

        class BoundNpcItemPlacement(NpcItemPlacement):
            action_index: Literal[tuple(targets)] if targets else type(None)
            item_id: Literal[tuple(sorted(set(targets.values())))] if targets else type(None)

            @model_validator(mode="after")
            def bind_requested_subject(self):
                if targets.get(self.action_index) != str(self.item_id):
                    raise ValueError("NPC placement must keep its frozen request subject")
                return self

        placement_model = BoundNpcItemPlacement

    events = tuple(k for k, item in (thread_sources or {}).items() if item.get("due_event") and item.get("deadline_id"))

    class IndexedActionOutcomeDraft(ActionOutcomeDraft):
        # Only live, still pending schedule entries appear here. The resolver selects
        # the historical premise, not whether the event has happened.
        if events:
            requires_prior_event: Literal[events] | None = Field(default=None, description=(
                "Select the pending event if this action assumes it ALREADY happened before this turn, "
                "including checking its resulting records or acting on them. A player's assertion is "
                "not evidence. Null for independent actions or witnessing the event happen now."))
        # Coverage is structural, so enforce the known indices in native decoding too.
        action_index: Literal[tuple(range(action_count)) or tuple(range(8))]
        blocking_evidence_ref: reference_type = None
        carry_participants: list[participant_type] = Field(default_factory=list, max_length=8)
        arriving: arrival_type = None
        sends_for: arrival_type = None

    # Only a single physical finding of this very action can stand for its full result.
    # A witness's report, an unavailable answer or a sibling inquiry is not an observation.
    counts = {}
    for inquiry in inquiries:
        counts[inquiry.action_index] = counts.get(inquiry.action_index, 0) + 1
    finding_refs = {
        f"Q{i}": q.action_index for i, q in enumerate(inquiries)
        if q.action_index is not None and 0 <= q.action_index < action_count
        and not allow_choice and counts[q.action_index] == 1
        and q.source == "inspection" and q.action_index in (observation_indices or ())
        # A document has a different authority: its first persisted content disclosure.
        and (required_effects or {}).get(q.action_index) != "item_read"
    }
    success_text = Annotated[str, Field(min_length=2, max_length=1000)]
    if finding_refs:
        finding = create_model("OwnFinding", __config__=ConfigDict(extra="forbid"),
                               finding=(Literal[tuple(finding_refs)], ...))
        success_text = success_text | finding

    # Each result kind carries only its own fields: strict decoding writes every listed one.
    class SuccessfulActionOutcomeDraft(IndexedActionOutcomeDraft):
        resolution: Literal["auto_success"]
        observable_outcome: success_text
        blocking_reason: None = None
        blocking_evidence_quote: None = None
        blocking_evidence_ref: None = None

    class BlockedActionOutcomeDraft(IndexedActionOutcomeDraft):
        resolution: Literal["blocked"]
        blocking_reason: str = Field(min_length=2, max_length=1000)
        blocking_evidence_quote: str | None = Field(default=None, max_length=500)
        sends_for: None = None
        carry_participants: list[str] = Field(default_factory=list, max_length=0)

    action_model = (
        IndexedActionOutcomeDraft
        if allow_choice
        else SuccessfulActionOutcomeDraft | BlockedActionOutcomeDraft
    )

    if movement_indices is not None and action_count:
        # Frozen domain x resolution: at most four variants regardless of action count.
        # A stationary action never exposes permission to carry people across locations.
        bases = (
            [IndexedActionOutcomeDraft]
            if allow_choice
            else [SuccessfulActionOutcomeDraft, BlockedActionOutcomeDraft]
        )
        variants = []
        domains = [
            ("Moving", movement_indices, 8),
            ("Stationary", set(range(action_count)) - movement_indices, 0),
        ]
        for domain, indices, limit in domains:
            if not indices:
                continue
            for base in bases:
                variants.append(
                    create_model(
                        f"{domain}{base.__name__}",
                        __base__=base,
                        action_index=(Literal[tuple(sorted(indices))], ...),
                        carry_participants=(
                            list[participant_type],
                            Field(default_factory=list,
                                  max_length=0 if base is BlockedActionOutcomeDraft else limit),
                        ),
                        # A trip carries its party; it brings nobody new (A10 T5 «Служащий»).
                        **({"arriving": (type(None), None)} if limit else {}),
                    )
                )
        action_model = reduce(or_, variants)

    introduction_cap = (
        (1 if required_slot else 4 if remote_indices or resident_slots or not movement_indices or new_destination_contact else 0)
        if allow_introductions else 0
    )
    # The master's closed world-move kinds, minus kinds this turn's structure cannot carry.
    kinds = tuple(
        kind for kind in world_kinds
        if (kind not in {"npc_action", "npc_move"} or any((world_threads or {}).values()))
        and (kind != "arrival" or introduction_cap or any((world_threads or {}).values()))
    )
    # Variety: the world does not repeat its last kind while the master allows another.
    kinds = tuple(kind for kind in kinds if kind != last_world_kind) or kinds
    # Clock triggers belong to the executor. A world event has no free-text outcome to invent.
    ordinary = tuple(k for k in (world_threads or {})
                     if not (thread_sources or {}).get(k, {}).get("deadline_id")
                     and not (thread_sources or {}).get(k, {}).get("waiting_for_deadline_id"))
    move_options = []
    if events and "deadline" in world_kinds:
        class ConfirmWorldEvent(BaseModel):
            model_config = ConfigDict(extra="forbid")
            kind: Literal["occurrence"]
            thread_id: Literal[events]

        move_options.append(ConfirmWorldEvent)
    # Variety must not interrupt an agreed trip. Only a step offered for that exact
    # meeting may repeat npc_move when the general choice has been rotated out.
    if last_world_kind == "npc_move" and "npc_move" in world_kinds and "npc_move" not in kinds:
        for key in ordinary:
            thread = (thread_sources or {}).get(key, {})
            if not thread.get("meeting_location_id") or not world_threads[key]:
                continue
            options = tuple(d["destination_location_id"] for d in thread.get("available_destinations", []))
            if options:
                move_options.append(create_model(
                    f"MeetingStep{len(move_options)}", kind=(Literal["npc_move"], ...),
                    thread_id=(Literal[key], ...), destination_location_id=(Literal[options], ...),
                    outcome=(str, Field(min_length=12, max_length=1000)), due_phase=(type(None), None),
                ))
    if ordinary and kinds:
        class ThreadWorldMove(BaseModel):
            """An independent development of one verified thread; source and actor come from it."""

            model_config = ConfigDict(extra="ignore")
            thread_id: Literal[ordinary]
            kind: Literal[kinds]
            outcome: str = Field(min_length=12, max_length=1000)
            destination_location_id: UUID | None = None
            due_phase: Literal["dawn", "morning", "day", "evening", "night"] | None = None
            # A stranger's arrival carries the stranger, so whoever walks in is cast (REPORT14 p10).
            newcomer: arrival_type = None

            @model_validator(mode="after")
            def bind_actor(self):
                if not world_threads[self.thread_id]:
                    if self.kind in {"npc_action", "npc_move"}:
                        raise ValueError("NPC world move requires its thread's actor")
                    if self.kind == "arrival" and self.newcomer is None:
                        raise ValueError("Arrival requires the thread's actor or a typed newcomer")
                return self

        move_options.append(ThreadWorldMove)
    world_move_type = reduce(or_, move_options) if move_options else type(None)
    if move_options and not world_required:
        world_move_type = Annotated[world_move_type | None, WrapValidator(ignore_unbound_selection)]

    # A new place lies inside a known one: the binder's own new_in:<ID> choice (REPORT14: no places).
    place_model = create_model("BoundPlaceIntroductionDraft", __base__=PlaceIntroductionDraft, place=(
        Literal[tuple(f"new_in:{key}" for key in known_places)] if known_places else str, ...))

    # Evidence is a selected anchor, never a re-typed quote: E-lines of context/input, A-indices of outcomes.
    # A thread's own source line is not offered to it, so an old intention cannot certify itself.
    review_sources = _evidence_sources(review_evidence)

    # Make invalid dependencies unrepresentable. A pure dialogue has no action refs.
    dependencies = (list[Literal[tuple(range(action_count))]] | None if action_count else type(None),
                    Field(default=None, max_length=8) if action_count else None)

    def expand_review(value):
        if value == "uncertain":
            return {"status": "uncertain"}
        if isinstance(value, str):
            return {"status": "active", "evidence": value}
        return value  # full decisions and previously recorded drafts

    # Share a closed anchor catalog across both encodings and all threads with the same choices.
    review_types = {}

    def review_model(source: str):
        refs = tuple(ref for ref, line in review_sources.items() if _compact(source) not in _compact(line))
        refs += tuple(f"A{index}" for index in range(action_count))
        if refs in review_types:
            return review_types[refs]
        index = len(review_types)
        wire = Literal["uncertain"]
        anchor = type(None)
        if refs:
            anchor = TypeAliasType(f"Evidence{index}", Literal[refs])
            closure = create_model(f"ReviewChange{index}", requires=dependencies,
                                   status=(Literal["resolved", "superseded"], ...), evidence=(anchor, ...))
            wire = TypeAliasType(f"Review{index}", wire | anchor | closure)
        review = create_model("ThreadReview", requires=dependencies,
            status=(Literal["active", "resolved", "superseded", "uncertain"], ...),
            evidence=(Annotated[anchor | None, WrapValidator(ignore_unbound_selection)], None))
        review_types[refs] = Annotated[review, BeforeValidator(expand_review, json_schema_input_type=wire)]
        return review_types[refs]

    reviews_model = create_model("WorldThreadReviews", __config__=ConfigDict(extra="forbid"),
        **{key: (review_model(thread["source"]), ...) for key, thread in thread_sources.items()}
    ) if thread_sources else type(None)

    # A thread concerns registered people by cast ID only; without a catalog it concerns nobody.
    actors = tuple(key for key in (known_cast or {}) if key in (present_ids or ()) and key != controlled_id)
    meeting_places = known_places if movement_indices else (*known_places, "new_place")
    event_ids = tuple(thread_sources[k]["deadline_id"] for k in events if thread_sources[k].get("deadline_id"))
    meeting = None
    if actors and known_places:
        party = (Literal[actors], ...)
        condition = (Literal[event_ids] | None if event_ids else type(None), None)
        meeting = create_model(
            "BoundMeeting", __base__=MeetingCommitment, actor_id=party,
            location_id=(Literal[meeting_places], ...), after_deadline_id=condition,
        )
        if movement_indices:
            meeting = meeting | create_model(
                "BoundRouteMeeting", __base__=RouteMeeting, actor_id=party,
                destination_action_index=(Literal[tuple(sorted(movement_indices))], ...),
                after_deadline_id=condition,
            )
    opened_model = create_model(
        "BoundOpenedThread", __base__=OpenedThreadDraft, requires=dependencies,
        meeting=(meeting | None if meeting else type(None), None),
        related=(list[Literal[tuple(known_cast)]] if known_cast else list[str],
                 Field(default_factory=list, max_length=4 if known_cast else 0)),
    )

    # A fact's subject is a registered cast/place ID and its slot a catalog key; nothing is bound by text.
    fact_subjects = (*(known_cast or {}), *known_places)
    fact_model = create_model(
        "BoundFactClaim", __base__=FactClaimDraft, requires=dependencies,
        subject=(Literal[fact_subjects] if fact_subjects else str, ...),
        slot=(Literal[(*(fact_slots or {}), "new")], ...),
    )

    # Relationships bind cast IDs; an existing one is chosen by its catalog ref, never by its wording.
    # "newcomer" is this turn's single introduction (QA-413 D-4: a loan from the hostess met this turn).
    cast_ids = tuple(known_cast or ()) + (LOCAL_NPCS if allow_introductions else ())
    relation_model = create_model(
        "BoundRelationshipChange", __base__=RelationshipChangeDraft, requires=dependencies,
        ref=((Literal[tuple(relations)] if relations else type(None)) | None, None),
        subject=((Literal[cast_ids] if cast_ids else type(None)) | None, None),
        object=((Literal[cast_ids] if cast_ids else type(None)) | None, None),
    )

    request_type = type(None)
    if bound_response_speaker and recent_request_ids is not None:
        reference = Literal[recent_request_ids] | None if recent_request_ids else type(None)
        request_type = create_model(
            "BoundRequestOutcome", __base__=RequestOutcomeDraft,
            continuation_of=(reference, None),
        ) | None

    class ExactTurnOutcomeDecisionDraft(TurnOutcomeDecisionDraft):
        npc_item_placements: list[placement_model] = Field(default_factory=list,
            max_length=8 if npc_placement_targets is None or npc_placement_targets else 0)
        model_config = ConfigDict(extra="ignore", json_schema_extra={
            # Absent people and places are decided every turn (explicit [] allowed), never skipped by omission.
            "required": ["action_outcomes", "npc_introductions", "absent_people", "place_introductions", "npc_item_handoffs", "player_item_handoffs", "item_revelations", "item_introductions", "item_property_changes",
                         *(["answers"] if inquiries else []),
                         *(["relationship_changes"] if relationship_claims else []),
                         *(["thread_reviews"] if thread_sources else []),
                         *(["world_move"] if world_required and world_move_type is not type(None) else [])],
        })
        if thread_sources:
            thread_reviews: reviews_model
        else:
            thread_reviews: type(None) = None
        response_speaker_name: Annotated[speaker_type, WrapValidator(ignore_unbound_selection)] = None
        request_outcome: Annotated[request_type, WrapValidator(ignore_unbound_selection)] = None
        # Not while the hero travels: the destination is profiled by travel (replay15 k3 twin inn).
        place_introductions: list[place_model] = Field(
            default_factory=list, max_length=1 if known_places and not movement_indices else 0)
        npc_item_handoffs: list[npc_handoff_model] = Field(default_factory=list, max_length=4 if npc_handoffs_allowed else 0)
        player_item_handoffs: list[player_handoff_model] = Field(default_factory=list, max_length=4 if player_handoffs_allowed else 0)
        item_revelations: list[revelation_model] = Field(default_factory=list, max_length=4 if revelations_allowed else 0)
        item_property_changes: list[property_model] = Field(default_factory=list, max_length=8 if revelations_allowed else 0)
        item_introductions: list[IndexedItemIntroduction] = Field(default_factory=list, max_length=4)
        opened_threads: list[opened_model] = Field(default_factory=list, max_length=1)
        established_facts: list[fact_model] = Field(default_factory=list, max_length=4 if fact_subjects else 0)
        relationship_changes: list[relation_model] = Field(
            default_factory=list, max_length=4 if len(cast_ids) > 1 or relations else 0)
        response_after_action_index: prerequisite_type = None
        response_revealed_name: Annotated[revealed_name_type, WrapValidator(ignore_unbound_selection)] = None
        response_name_evidence: Annotated[revealed_name_type, WrapValidator(ignore_unbound_selection)] = None
        action_outcomes: list[action_model] = Field(
            default_factory=list, min_length=action_count,
            max_length=action_count,
        )
        # The frozen mentions bound the possible registrations, but can contain role labels.
        absent_people: list[absent_model] = Field(
            default_factory=list,
            max_length=len(required_absent) if required_absent is not None else 2)
        npc_introductions: list[IndexedNpcIntroductionDraft] = Field(
            default_factory=list, min_length=1 if required_slot and allow_introductions else 0,
            max_length=introduction_cap,
        )
        if world_required and world_move_type is not type(None):
            world_move: world_move_type
        else:
            world_move: world_move_type = None

        @model_validator(mode="before")
        @classmethod
        def bind_own_finding(cls, value):
            if not finding_refs or not isinstance(value, dict) or not isinstance(value.get("action_outcomes"), list):
                return value
            steps = []
            for step in value["action_outcomes"]:
                ref = step.get("observable_outcome") if isinstance(step, dict) else None
                if isinstance(ref, dict):
                    choice = finding.model_validate(ref).finding
                    answers = value.get("answers")
                    if (step.get("resolution") != "auto_success" or step.get("action_index") != finding_refs[choice]
                            or not isinstance(answers, dict) or choice not in answers):
                        raise ValueError("A finding can only supply its own successful action's result")
                    answer = Answer.model_validate(answers[choice])
                    if answer.status != "answered":
                        raise ValueError("An unavailable finding cannot supply an observed result")
                    step = {**step, "observable_outcome": answer.detail}
                steps.append(step)
            return {**value, "action_outcomes": steps}

        @model_validator(mode="before")
        @classmethod
        def discard_unsupported_sole_travel_block(cls, value):
            # With one ordinary movement, an invented blocker has no authority. Resolve the
            # selected travel normally and let the deterministic compiler verify actual topology.
            # Other blocked actions still require evidence; NPC choices must not be auto-granted.
            if not isinstance(value, dict) or action_count != 1 or evidence is None:
                return value
            destination = (ordinary_movement_destinations or {}).get(0)
            outcomes = value.get("action_outcomes")
            if not destination or not isinstance(outcomes, list) or len(outcomes) != 1:
                return value
            item = outcomes[0]
            if not isinstance(item, dict) or item.get("resolution") != "blocked":
                return value
            quote = _compact(item.get("blocking_evidence_quote"))
            if item.get("blocking_evidence_ref") in sources or (
                quote and quote in _compact(evidence)
            ):
                return value
            outcome = f"Переход в место «{destination}» завершён."
            return {
                **value,
                "action_outcomes": [
                    {
                        **item,
                        "resolution": "auto_success",
                        "safe_mundane": True,
                        "observable_outcome": outcome,
                        "reaction": None,
                        "blocking_reason": None,
                        "blocking_evidence_quote": None,
                        "blocking_evidence_ref": None,
                    }
                ],
                "npc_introductions": [],
                "resolution": "success",
                "observable_consequences": [outcome],
                "character_beats": [],
                "narration_guidance": [],
                "allow_new_complication": False,
                "complication_source": None,
            }

        @model_validator(mode="after")
        def validate_action_indices(self):
            outcomes = {outcome.action_index: outcome for outcome in self.action_outcomes}
            seen_placements = set()
            for placement in self.npc_item_placements:
                source = outcomes.get(placement.action_index)
                if (source is None or source.resolution != "auto_success" or source.npc_response != "accepted"
                        or placement.action_index in seen_placements):
                    raise ValueError("NPC placement requires one successful accepted request")
                seen_placements.add(placement.action_index)
            # A count is the typed split's job, never a free property: such an entry is void, not a retry.
            self.item_property_changes = [change for change in self.item_property_changes
                                          if change.property_name not in ItemStateSnapshot.model_fields]
            if self.thread_reviews is not None:
                for key in thread_sources:
                    review = getattr(self.thread_reviews, key)
                    if not _review_evidence_text(review.evidence, self, review_sources):
                        review.status = "uncertain"
            move = self.world_move
            if thread_sources and move is not None and getattr(self.thread_reviews, move.thread_id).status != "active":
                # The draft's own review closed this thread: its review wins, the move is void (no retry).
                self.world_move = move = None
            for index, effect in (required_effects or {}).items():
                if outcomes.get(index) is None or outcomes[index].resolution != "auto_success":
                    continue
                if effect == "item_pickup":
                    found = [item for item in self.item_introductions if item.after_action_index == index]
                    if len(found) != 1 or not found[0].owned_by_player or found[0].taken_from_item_id or found[0].copy_of_item_id:
                        raise ValueError("A successful first pickup needs exactly one newly held item")
                if effect == "item_creation" and not any(item.after_action_index == index for item in self.item_introductions):
                    raise ValueError("Successful artifact creation requires a typed introduction at its source index")
            for source, count in (required_artifact_counts or {}).items():
                if source in outcomes and outcomes[source].resolution == "auto_success" and sum(
                    item.after_action_index == source for item in self.item_introductions
                ) < count:
                    raise ValueError("Successful creation must introduce each referenced artifact in creation order")
            for change in self.item_property_changes:
                source = outcomes.get(change.action_index)
                target = (discovery_targets or {}).get(change.action_index)
                if not source or source.resolution != "auto_success" or (target and str(change.item_id) != target):
                    raise ValueError("Property effect requires a successful source and the frozen subject identity")
            for handoff in self.npc_item_handoffs:
                prerequisite = outcomes.get(handoff.after_action_index)
                if prerequisite and (prerequisite.resolution != "auto_success" or prerequisite.npc_response == "refused"):
                    raise ValueError("A handoff cannot contradict the source action's typed refusal or failure")
            for handoff in self.player_item_handoffs:
                prerequisite = outcomes.get(handoff.after_action_index)
                if prerequisite and (prerequisite.resolution != "auto_success" or prerequisite.npc_response == "refused"):
                    raise ValueError("A player offer cannot be accepted against the source action's refusal or failure")
            for revelation in self.item_revelations:
                target = (discovery_targets or {}).get(revelation.action_index)
                if target is not None and str(revelation.item_id) != target:
                    raise ValueError("A revelation must concern the frozen subject item, not another document")
            if self.response_revealed_name:
                try:
                    AddressedResponse(
                        revealed_name=self.response_revealed_name,
                        name_evidence=self.response_name_evidence,
                    )
                except ValidationError:
                    self.response_revealed_name = None
                if not self.response_speaker_name and (bound_response_speaker or present_names is not None):
                    self.response_revealed_name = None
            if not self.response_revealed_name:
                self.response_name_evidence = None
            dependencies = [
                self.response_after_action_index,
                *(npc.after_action_index for npc in self.npc_introductions),
            ]
            if any(index is not None and index >= action_count for index in dependencies):
                raise ValueError("outcome prerequisite refers to a nonexistent frozen action")
            if sorted(item.action_index for item in self.action_outcomes) != list(
                range(action_count)
            ):
                raise ValueError(
                    f"action_outcomes must cover exactly indices {list(range(action_count))}"
                )
            if evidence is not None:
                for item in self.action_outcomes:
                    if _compact(item.resolution).casefold() != "blocked":
                        continue
                    if item.action_index in (observation_indices or set()):
                        continue
                    reference = item.blocking_evidence_ref
                    if reference in sources:
                        # The machine owns the verbatim source; the model selects only its ID.
                        item.blocking_evidence_quote = _compact(sources[reference])[:500]
                    quote = _compact(item.blocking_evidence_quote)
                    if not quote or quote not in _compact(evidence):
                        raise ValueError(
                            "blocked outcome lacks a verbatim authoritative-context evidence quote "
                            "or a valid blocking_evidence_ref; select an E-number establishing "
                            "the obstacle, or resolve the attempt without an invented blocker"
                        )
            return self

    result_model = ExactTurnOutcomeDecisionDraft
    if action_count == 0 and not any(q.source == "witness" for q in inquiries):
        # No executable action still needs one external result; NPC words are the narrator's.
        class ResponsiveTurnOutcomeDecisionDraft(ExactTurnOutcomeDecisionDraft):
            observable_consequences: list[str] = Field(min_length=1, max_length=4)

        result_model = ResponsiveTurnOutcomeDecisionDraft
    if relationship_claims:
        # The same change channel, with a required nullable slot for each player claim.
        # Without a current assertion there is no selectable settlement.
        fields = {}
        for i, claim in enumerate(relationship_claims):
            parties = _claim_parties(controlled_id, claim)
            choice = type(None)
            if claim.kind == "settle":
                refs = tuple(key for key, row in (relations or {}).items()
                             if parties <= {row["subject_id"], row["object_id"]})
                if refs:
                    choice = create_model(f"SettleBond{i}", __base__=relation_model,
                                          op=(Literal["revise", "end"], ...), ref=(Literal[refs], ...))
            else:
                sides = tuple(ref for ref in cast_ids if len(parties) < 2 or ref in parties)
                if len(sides) >= 2:
                    choice = create_model(f"RecognizeBond{i}", __base__=relation_model,
                                          op=(Literal["new"], ...), subject=(Literal[sides], ...),
                                          object=(Literal[sides], ...))
            # Compact decoding removes fixed-null fields. Supply exactly the same default locally.
            fields[f"B{i}"] = (choice | None, None if choice is type(None) else ...)
        if len(fields) < 4:
            fields["other"] = (list[relation_model], Field(default_factory=list, max_length=4 - len(fields)))
        reviews = create_model("BondDecisions", __config__=ConfigDict(extra="forbid"), **fields)
        result_model = create_model("ReviewedBonds", __base__=result_model, relationship_changes=(reviews, ...))
    if any(q.source == "witness" for q in inquiries):
        # Witness findings own speech; the strict provider sees no generic duplicate
        # field. Accept old provider fixtures and discard their duplicate text below.
        from pydantic.json_schema import SkipJsonSchema
        result_model = create_model("TypedWitnessResult", __base__=result_model,
            observable_consequences=(SkipJsonSchema[list[str]], Field(default_factory=list)),
            character_beats=(SkipJsonSchema[list[str]], Field(default_factory=list)),
            narration_guidance=(SkipJsonSchema[list[str]], Field(default_factory=list)))
    if inquiries:
        answers = create_model("InquiryAnswers", __config__=ConfigDict(extra="forbid"), **{
            # Questions and sources are already in the ordered frozen contract.
            # Keep each required answer a bare reference for strict Responses decoding.
            f"Q{i}": (Answer, ...) for i in range(len(inquiries))
        })
        result_model = create_model("ResolvedInquiries", __base__=result_model, answers=(answers, ...))
    if custody_parties:
        review = create_model("CustodyParties", __config__=ConfigDict(extra="forbid"), **{
            f"A{i}": (bool, Field(description=f"Does the original HUMAN INPUT uniquely specify {parties} "
                "for this transfer? Compare the quoted human act, not the plan, outcome prose or just "
                "the shared name. False for a different occupation or ambiguity." ))
            for i, parties in custody_parties.items()})
        result_model = create_model("ReviewedCustody", __base__=result_model, custody_review=(review, ...))
    result_model.__name__ = "TurnOutcomeDecisionDraft"
    return result_model


@measured_local("schema.profile")
def _profile_wire_model(
    patch_count: int,
    *,
    action_indices: list[int] | None = None,
) -> type[DestinationProfilePatchSet]:
    expected = sorted(action_indices if action_indices is not None else range(patch_count))

    class IndexedDestinationProfilePatch(DestinationProfilePatch):
        action_index: Literal[tuple(expected)]

    class ExactDestinationProfilePatchSet(DestinationProfilePatchSet):
        patches: list[IndexedDestinationProfilePatch] = Field(
            min_length=patch_count,
            max_length=patch_count,
        )

        @model_validator(mode="after")
        def validate_action_indices(self):
            if sorted(item.action_index for item in self.patches) != expected:
                raise ValueError(f"destination profiles must cover exactly indices {expected}")
            return self

    ExactDestinationProfilePatchSet.__name__ = "DestinationProfilePatchSet"
    return ExactDestinationProfilePatchSet


def _compact(value: object) -> str:
    return " ".join(str(value or "").split())


def _evidence_sources(context: str) -> dict[str, str]:
    """Stable request-local anchors; source text remains owned by the engine."""
    lines = list(dict.fromkeys(line.strip() for line in context.splitlines() if line.strip()))
    return {f"E{index}": line for index, line in enumerate(lines)}


def _review_dependencies(review: dict, count: int) -> list[int] | None:
    # An action selected as evidence is always a prerequisite, even if omitted from requires.
    indices = {f"A{i}": i for i in range(count)}
    evidence = indices.get(review.get("evidence"))
    required = review.get("requires")
    return required if evidence is None else sorted({*(required or []), evidence})


def _check_event_premises(draft, decision, threads):
    """Do not let a claimed past occurrence confirm itself, including after undo."""
    missing = {o.action_index: threads[o.requires_prior_event]["deadline_id"]
               for o in draft.action_outcomes if getattr(o, "requires_prior_event", None)}
    if not missing:
        return
    reason = "Событие ещё не подтверждено. Проверить его последствия пока нельзя."
    for outcome in decision.action_outcomes:
        if outcome.action_index not in missing:
            continue
        record_decision("validation_failures", "blocked", {
            "action_index": outcome.action_index, "pending_deadline_id": missing[outcome.action_index],
        }, role="planner")
        outcome.resolution = "blocked"
        outcome.blocking_reason = reason
        outcome.safe_mundane = False
        outcome.observable_outcome = outcome.destination = None
        outcome.npc_response = "not_applicable"
        outcome.carry_participants = []
    decision.observable_consequences = []
    decision.character_beats = []
    decision.narration_guidance = []
    decision.information_results = [
        r.unavailable(reason) if r.action_index in missing or r.action_index is None else r
        for r in decision.information_results
    ]
    if decision.world_move and str(decision.world_move.deadline_id) in missing.values():
        decision.world_move = None
        decision.allow_new_complication = False
        decision.complication_source = None
    for field in ("item_revelations", "item_property_changes", "npc_item_placements"):
        setattr(decision, field, [x for x in getattr(decision, field) if x.action_index not in missing])
    for field in ("item_introductions", "npc_introductions", "player_item_handoffs", "npc_item_handoffs"):
        setattr(decision, field, [x for x in getattr(decision, field) if x.after_action_index not in missing])


def _reviewed_deadlines(reviews, threads, schedule, decision: TurnOutcomeDecision) -> list[PlannedWorldMove]:
    """Only an action result from this turn can confirm a milestone via the review channel."""
    evidence = {f"A{o.action_index}" for o in decision.action_outcomes if o.resolution == "auto_success"}
    bindings = {
        threads[key]["deadline_id"]: _review_dependencies(review, len(decision.action_outcomes))
        for key, review in reviews.items()
        if threads[key].get("due_event") and review["status"] == "resolved" and review["evidence"] in evidence
    }
    return [
        PlannedWorldMove(**due, trigger_actions=bindings[due["deadline_id"]])
        for due in schedule if due.get("due_event") and due["deadline_id"] in bindings
    ]


def _review_evidence_text(ref: str | None, draft, sources: dict[str, str]) -> str:
    """Provenance of a selected anchor: its engine-owned line or the approved action result."""
    if not ref:
        return ""
    if ref.startswith("A"):
        outcome = next((item for item in draft.action_outcomes if f"A{item.action_index}" == ref), None)
        return _compact(outcome.observable_outcome or outcome.blocking_reason) if outcome else ""
    return sources.get(ref, "")


def _indexed_evidence(context: str, start: int = 0) -> str:
    return "\n".join(f"[{ref}] {text}" for ref, text in list(_evidence_sources(context).items())[start:])


def _bounded_strings(values: list[str], limit: int) -> list[str]:
    result: list[str] = []
    for raw in values[:limit]:
        value = _compact(raw)
        if value:
            result.append(value)
    return result


def _meeting_supported(thread: OpenedThread, contract: PlayerIntentContract, decision: TurnOutcomeDecision) -> bool:
    """A volunteered promise may stand alone. A requested one needs the NPC's agreement."""
    if not thread.meeting:
        return True
    actor = thread.meeting.actor_id
    response = decision.addressed_response
    reply = response.request_outcome if response and response.speaker_id == actor else None
    if reply and (reply.decision != "accepted" or reply.unchanged):
        return False
    requests = [
        outcome for outcome in decision.action_outcomes
        if contract.actions[outcome.action_index].requested_actor_id == actor
    ]
    if requests:
        # A missing link must not bypass a refusal. Disambiguate multiple requests by action ID.
        linked = [o for o in requests if o.action_index in (thread.requires or ())]
        return all(o.npc_response == "accepted" and o.resolution == "auto_success" for o in (linked or requests))
    return contract.npc_request_addressee_id != actor or reply is not None


def normalize_outcome_draft(
    draft: TurnOutcomeDecisionDraft,
    contract: PlayerIntentContract,
    newcomer: OutcomeNpcIntroductionDraft | None = None,
    *,
    bound_response_speaker: str | None = None,
) -> TurnOutcomeDecision:
    """Turn permissive model output into strict world-facing semantics deterministically."""

    expected = set(range(len(contract.actions)))
    got = [item.action_index for item in draft.action_outcomes]
    if len(got) != len(set(got)) or set(got) != expected:
        raise TurnPlanningError(
            "outcome resolver did not preserve frozen action coverage; "
            f"expected={sorted(expected)} got={sorted(got)}"
        )

    action_outcomes: list[dict[str, Any]] = []
    for item in draft.action_outcomes:
        resolution = item.resolution
        blocking_reason = _compact(item.blocking_reason) or None
        if resolution == "blocked" and not blocking_reason:
            raise TurnPlanningError(
                f"blocked outcome for action {item.action_index} has no concrete blocking reason"
            )
        action_outcomes.append(
            {
                "action_index": item.action_index,
                "resolution": resolution,
                "safe_mundane": bool(item.safe_mundane) if resolution == "auto_success" else False,
                "npc_response": item.npc_response,
                "observable_outcome": _compact(item.observable_outcome) or None,
                "reaction": _compact(item.reaction) or None,
                "blocking_reason": blocking_reason if resolution == "blocked" else None,
                # Only a Moving variant admits a roster (ban 4), enforced by the wire.
                "carry_participants": list(dict.fromkeys(item.carry_participants)),
            }
        )

    introductions: list[dict[str, Any]] = []
    # A step's arriving person is that step's typed introduction (7b T7, B8 T17 «речник»).
    arrivals = [
        item.arriving.model_copy(update={"after_action_index": item.action_index, "resident_slot": None})
        for item in draft.action_outcomes if getattr(item, "arriving", None)
    ] + ([newcomer.model_copy(update={"after_action_index": None, "resident_slot": None})] if newcomer else [])
    # A person an NPC agreed to fetch is that step's offscreen errand target (REPORT13 «речник»).
    errands = [
        item.sends_for.model_copy(update={"after_action_index": item.action_index, "resident_slot": None})
        for item in draft.action_outcomes if getattr(item, "sends_for", None)
    ] + [  # A named person spoken of is offscreen too: their name is theirs (REPORT14 «Прохор Белов»).
        item.model_copy(update={"after_action_index": None, "resident_slot": None})
        for item in draft.absent_people if not item.temporary_name and _compact(item.personal_name_evidence)
    ]
    for arrives, npc in [*((True, item) for item in arrivals), *((False, item) for item in draft.npc_introductions),
                         *((None, item) for item in errands)]:
        if any(identity_key(npc.canonical_name) == identity_key(known["identity_reference"])
               for known in introductions):
            continue
        canonical_name = _compact(npc.canonical_name)
        role = _compact(npc.role)
        description = _compact(npc.description)
        appearance = _compact(npc.appearance)
        reason = _compact(npc.reason)
        # An incomplete introduction is dropped: nobody appears (ban 1), the turn proceeds.
        if not canonical_name or not role or not reason:
            continue
        if len(description) < 32 or len(appearance) < 32:
            continue
        evidence = _compact(npc.personal_name_evidence) or None
        # Missing evidence cannot promote a personal identity. Downgrading to a temporary role is
        # conservative and preserves the person without inventing stable canon.
        temporary_name = bool(npc.temporary_name) or not evidence
        if description_used_as_identity_name(
            canonical_name, role=role, description=description
        ) or not is_usable_short_designation(canonical_name):
            if not is_usable_short_designation(role):
                continue
            canonical_name = role[0].upper() + role[1:]
            temporary_name = True
            evidence = None
        introductions.append(
            {
                "canonical_name": canonical_name,
                "identity_reference": npc.canonical_name,
                "existing_entity_id": npc.cast_id if npc.cast_id not in LOCAL_NPCS else None,
                "local_ref": npc.cast_id if npc.cast_id in LOCAL_NPCS else None,
                "role": role,
                "description": description,
                "appearance": appearance,
                "voice": _compact(npc.voice) or None,
                "current_goal": _compact(npc.current_goal) or None,
                "temporary_name": temporary_name,
                "personal_name_evidence": evidence if not temporary_name else None,
                "reason": reason,
                "after_action_index": npc.after_action_index,
                "resident_slot": npc.resident_slot,
                "arrives": bool(arrives),
                "sent_for": arrives is None,
            }
        )

    complication_source = _compact(draft.complication_source) or None
    allow_complication = bool(draft.allow_new_complication and complication_source)

    public_outcomes = [
        {key: value for key, value in item.items() if key != "reaction"} for item in action_outcomes
    ]
    response_speaker = _compact(draft.response_speaker_name)
    if response_speaker == "newcomer":
        encountered = [
            npc["canonical_name"] for npc in introductions
            if not npc["sent_for"] and npc["after_action_index"] == draft.response_after_action_index
            and (npc["after_action_index"] is None or not contract.actions[npc["after_action_index"]].observed_location_id)
        ]
        response_speaker = encountered[0] if len(encountered) == 1 else None
    revealed_name = draft.response_revealed_name if response_speaker else None
    response_speaker = response_speaker or bound_response_speaker
    return TurnOutcomeDecision.model_validate(
        {
            "action_outcomes": public_outcomes,
            "npc_introductions": introductions,
            "item_introductions": [
                item.model_dump(mode="json") for item in draft.item_introductions
            ],
            "npc_item_placements": [item.model_dump(mode="json") for item in draft.npc_item_placements],
            "npc_item_handoffs": [
                item.model_dump(mode="json") for item in draft.npc_item_handoffs
            ],
            "player_item_handoffs": [
                {**item.model_dump(mode="json"), "recipient_id": None, "newcomer_ref": item.recipient_id}
                if item.recipient_id in LOCAL_NPCS else item.model_dump(mode="json")
                for item in draft.player_item_handoffs
            ],
            "item_revelations": [item.model_dump(mode="json") for item in draft.item_revelations],
            "place_introductions": [
                {"canonical_name": _compact(place.canonical_name), "profile": _compact(place.profile),
                 "parent_location_id": place.place.removeprefix("new_in:")}
                for place in draft.place_introductions if place.place.startswith("new_in:")
            ],
            "item_property_changes": [item.model_dump(mode="json") for item in draft.item_property_changes],
            "world_move": (
                draft.world_move.model_dump(mode="json") if draft.world_move else None
            ),
            "opened_threads": [
                {"summary": _compact(thread.summary), "requires": thread.requires,
                 "related_entity_ids": list(dict.fromkeys(thread.related)),
                 "meeting": thread.meeting.model_dump(mode="json") if thread.meeting else None}
                for thread in draft.opened_threads
            ],
            "resolution": draft.resolution,
            "addressed_response": AddressedResponse(
                speaker_name=response_speaker,
                after_action_index=draft.response_after_action_index,
                revealed_name=revealed_name,
                name_evidence=draft.response_name_evidence if revealed_name else None,
            ).model_dump()
            if response_speaker
            else None,
            "observable_consequences": _bounded_strings(
                list(
                    dict.fromkeys(
                        [
                            *draft.observable_consequences,
                            *[
                                item["observable_outcome"]
                                for item in action_outcomes
                                if item.get("observable_outcome")
                            ],
                        ]
                    )
                ),
                4,
            ),
            "character_beats": _bounded_strings(
                [item["reaction"] for item in action_outcomes if item.get("reaction")]
                if any(item.get("observable_outcome") for item in action_outcomes)
                else draft.character_beats,
                6,
            ),
            "narration_guidance": _bounded_strings(draft.narration_guidance, 6),
            "dramatic_mode": draft.dramatic_mode,
            "allow_new_complication": allow_complication,
            "complication_source": complication_source if allow_complication else None,
        }
    )


class TurnOutcomeResolver:
    """Resolve external consequences after player authority is frozen."""

    def __init__(self, router: RoleModelRouter):
        self._router = router
        self._provider = LLMProvider()
        self.audit: list[dict] = []

    @staticmethod
    def _context(context_messages: list[ChatMessage]) -> str:
        # Outcome resolution needs campaign state/facts, but not the old prose transcript. The first
        # compiled system message is the authoritative layered context used by Planner today.
        return outcome_reference_context(context_messages)

    async def _resolve_ordinary_travel(self, selection, context_messages, player_input, contract):
        """A travel-only decision cannot invent NPCs or confuse discovery with missing authority."""
        context = self._context(context_messages)
        indices = contract.new_destination_indices
        wire = _with_profiles(_travel_wire_model(len(contract.actions), evidence=context + "\n" + player_input), indices)
        with reason_scope("ordinary_travel_obstacles"):
            data = await self._router.generate_json(
                self._provider,
                selection,
                [
                    ChatMessage(
                        role="system",
                        content=_TRAVEL_PROMPT + (_INLINE_PROFILES if indices else "")
                        + "\n[OUTPUT JSON SCHEMA]\n"
                        + model_schema_json(wire),
                    ),
                    ChatMessage(
                        role="user",
                        content=context
                        + "\n[ВВОД ИГРОКА]\n"
                        + player_input
                        + "\n[ВЫБРАННЫЕ ДЕЙСТВИЯ]\n"
                        + contract.outcome_input_json(),
                    ),
                ],
                max_tokens=700 + 220 * len(indices),
                temperature=0,
                response_model=wire,
            )
        draft = wire.model_validate(data)
        outcomes = []
        # The wire already dropped ungrounded blockers and pinned exact action coverage.
        for obstacle in draft.obstacles:
            reason = (obstacle.blocking_reason or "").strip()
            action = contract.actions[obstacle.action_index]
            outcomes.append(
                ActionOutcomeDecision(
                    action_index=obstacle.action_index,
                    resolution="blocked" if reason else "auto_success",
                    safe_mundane=not bool(reason),
                    blocking_reason=reason or None,
                    observable_outcome=None
                    if reason
                    else f"Переход в место «{action.destination_location}» завершён.",
                )
            )
        decision = TurnOutcomeDecision(action_outcomes=outcomes, resolution="sequence")
        _bind_profiles(draft, decision)
        self.audit.append(
            {
                "phase": "ordinary_travel",
                "telemetry": {"duration_ms": self._provider.last_telemetry.get("duration_ms")},
                "draft": draft.model_dump(mode="json"),
                "decision": decision.model_dump(mode="json"),
            }
        )
        return decision

    @staticmethod
    def _normalize_temporary_identities(decision: TurnOutcomeDecision) -> TurnOutcomeDecision:
        """A temporary role cannot smuggle an unsupported personal label into entity identity."""
        normalized = decision.model_copy(deep=True)
        for introduction in normalized.npc_introductions:
            introduction.identity_reference = (
                introduction.identity_reference or introduction.canonical_name
            )
        kept, used = [], set()
        for introduction in normalized.npc_introductions:
            try:
                [clean] = NpcIntroductionResolver.sanitize_introductions(
                    [introduction], occupied_canonical_keys=used
                )
            except AuthorityResolutionError:
                continue  # unusable identity: this person does not appear (ban 1)
            used.add(identity_key(clean.canonical_name))
            kept.append(clean)
        normalized.npc_introductions = kept
        return normalized

    async def resolve(
        self,
        selection: RoleModelSelection,
        context_messages: list[ChatMessage],
        player_input: str,
        contract: PlayerIntentContract,
        *,
        force_introduce_contact: bool = False,
        resident_slots: list[tuple[str, str, bool]] | None = None,
        destination_cast: dict[str, dict[str, str]] | None = None,
        repair_feedback: str | None = None,
        initiative: tuple[InitiativePolicy, dict] | None = None,
        master_block: str = "",
        known_places: dict[str, str] | None = None,
        required_absent: tuple[str, ...] = (),
        known_cast: dict[str, str] | None = None,
        request_speaker_id: UUID | None = None,
        recent_requests: dict | None = None,
        fact_slots: dict[str, dict] | None = None,
        relations: dict[str, dict] | None = None,
    ) -> TurnOutcomeDecision:
        policy, momentum = initiative or (InitiativePolicy(), {})
        threads = {thread["thread_id"]: thread for thread in momentum.get("sources", [])
                   if thread.get("thread_id")}
        try:
            solo_cast = solo_physical_presence(context_messages)
            # Ordinary-travel short-circuit for pure reach-destination commitments (solo or not).
            # If the frozen summary carries more than the movement intents (e.g. seeking people
            # while walking), use the full outcome resolver so contact intros remain possible.
            # Director-forced introduce also skips the travel short-circuit.
            # Previously `not solo_cast` gated this path, which forced alone-travel through the
            # full Soft Keeper atmosphere / contact-recovery path and soft-stalled movement.
            if force_introduce_contact:
                solo_cast = True
            pure_travel = is_pure_ordinary_travel(contract)
            # The travel-only call has no world channel; a due initiative takes the full outcome call instead.
            if not force_introduce_contact and pure_travel and not (momentum.get("pressure_due") and threads):
                return await self._resolve_ordinary_travel(
                    selection,
                    context_messages,
                    player_input,
                    contract,
                )
            authoritative_context = self._context(context_messages)
            present = action_reference_catalog(context_messages, "Physically present characters:")
            at_destinations = {ref: name for cast in (destination_cast or {}).values() for ref, name in cast.items()}
            speaker_names = present_character_names(context_messages).union(at_destinations.values())
            if contract.addressed_character_id:
                speaker = str(contract.addressed_character_id)
                bound_name = present.get(speaker) or at_destinations.get(speaker)
                existing_addressee = bool(bound_name)
                addressee_elsewhere = not existing_addressee
            else:
                existing_addressee = bool(contract.addressed_character_name) and any(
                    identity_key(name) == identity_key(contract.addressed_character_name) for name in speaker_names
                )
                bound_name = contract.addressed_character_name if existing_addressee else None
                addressee_elsewhere = not existing_addressee and any(
                    identity_key(name) == identity_key(contract.addressed_character_name or "")
                    for name in (known_cast or {}).values()
                )
            fixed_witness_only = bool(contract.inquiries and all(
                q.source == "witness" and q.witness_actor is not None for q in contract.inquiries
            ) and not contract.actions and not contract.npc_request_addressee_id)
            if fixed_witness_only and not existing_addressee:
                # A question with an explicit unresolved (or multi-person) target
                # is not permission to introduce a replacement contact.
                addressee_elsewhere = True
            moves = [a for a in contract.actions if a.action_type == "movement"]
            new_place = bool(moves and moves[-1].destination_location_id is None
                             and moves[-1].return_to_action_index is None)
            slots = [] if new_place else resident_slots or []
            new_contact = (new_place and contract.addressed_response_requested
                           and not (existing_addressee or addressee_elsewhere))
            required_slot = next(
                (slot_id for slot_id, _role, filled in slots if not filled),
                None,
            ) if not moves and seeks_contact_or_presence(contract) and not (existing_addressee or addressee_elsewhere) else None
            hero_id = controlled_character_id(context_messages)
            custody_parties = {}
            for i, action in enumerate(contract.actions):
                request = action.requested_inventory
                roles = ([("actor", request.actor_role), ("recipient", request.target_role)] if request else
                         [("recipient", action.inventory_target_role)])
                detail = ", ".join(f"{side}: {value}" for side, value in roles if value)
                if detail:
                    custody_parties[i] = detail
            response_model = _outcome_wire_model(
                len(contract.actions), custody_parties=custody_parties,
                known_cast=known_cast,
                npc_placement_targets={index: str(action.subject_item_id)
                    for index, action in enumerate(contract.actions)
                    if action.action_type == "service" and action.requested_actor_id is not None
                    and action.subject_item_id is not None and action.requested_inventory is None},
                handoff_states=item_reference_states(context_messages),
                frozen_gives={str(a.item_id) for a in contract.actions if a.inventory_operation == "give"},
                controlled_id=hero_id,
                present_ids=set(present),
                discovery_targets={index: str(action.subject_item_id) for index, action in enumerate(contract.actions)
                                   if action.subject_item_id is not None},
                required_effects={index: action.expected_effect for index, action in enumerate(contract.actions)
                                  if action.expected_effect != "ordinary"},
                inquiries=tuple(contract.inquiries),
                relationship_claims=tuple(contract.relationship_claims),
                required_artifact_counts=contract.required_artifact_counts(),
                allow_choice=bool(contract.pending_player_choice),
                evidence=authoritative_context,
                ordinary_movement_destinations={
                    index: action.destination_location
                    for index, action in enumerate(contract.actions)
                    if action.action_type == "movement"
                    and action.movement_method == "ordinary"
                    and action.destination_location
                },
                remote_indices={i for i, act in enumerate(contract.actions) if act.observed_location_id},
                observation_indices={
                    index
                    for index, action in enumerate(contract.actions)
                    if action.action_type == "observation"
                },
                allow_introductions=(not fixed_witness_only and not existing_addressee) or bool(contract.actions),
                allow_name_revelation=not addressee_elsewhere and (
                    contract.identity_reveal_requested or not existing_addressee
                ),
                bound_response_speaker=bound_name,
                addressee_elsewhere=addressee_elsewhere,
                present_names=sorted(speaker_names),
                resident_slots=[slot_id for slot_id, _role, _filled in slots],
                required_slot=required_slot,
                new_destination_contact=new_contact,
                movement_indices={
                    index
                    for index, action in enumerate(contract.actions)
                    if action.action_type == "movement"
                },
                world_threads={key: bool(thread.get("actor_id")) for key, thread in threads.items()},
                world_kinds=tuple(policy.world_moves),
                world_required=False,  # reviews may establish that every candidate thread is already closed
                last_world_kind=momentum.get("last_world_move_kind"),
                known_places=tuple(known_places or ()),
                required_absent=required_absent,
                thread_sources=threads,
                review_evidence=authoritative_context + "\n" + player_input,
                recent_request_ids=tuple(recent_requests or ()) if request_speaker_id else None,
                fact_slots=fact_slots,
                relations=relations,
            )
            indices = contract.new_destination_indices
            response_model = _with_profiles(response_model, indices)
            response_contract = {
                "response_requested": contract.addressed_response_requested,
                "npc_request_addressee_id": str(contract.npc_request_addressee_id)
                if contract.npc_request_addressee_id else None,
                "addressed_designation": contract.addressed_character_name,
                "solo_physical_cast": solo_cast,
                "seeks_contact_or_presence": seeks_contact_or_presence(contract),
                "resident_slots": {slot_id: role for slot_id, role, _filled in slots},
                "world_initiative_due": bool(momentum.get("pressure_due")),
                "master_harshness": policy.harshness,
            }
            empty_cast_guidance = ""
            if required_slot:
                empty_cast_guidance = (
                    f"\n[UNFILLED RESIDENT SLOT] The keeper of slot {required_slot} is here now: "
                    "introduce them in npc_introductions."
                )
            elif not addressee_elsewhere and (force_introduce_contact or (solo_cast and seeks_contact_or_presence(contract))):
                # Optional guidance only: a search that finds nobody is a valid outcome.
                empty_cast_guidance = (
                    "\n[EMPTY CAST / CONTACT-SEEKING — guidance]\n"
                    "The authoritative scene currently has no other physically present people. "
                    "The human seeks contact: you may add one complete grounded npc_introductions "
                    "entry for a local person who is found now (short role, temporary_name=true "
                    "unless the human supplied a personal name). If nobody is found, resolve the "
                    "search with nobody appearing and say so in observable_consequences. Anyone "
                    "who answers or appears must be typed in npc_introductions."
                )
            with reason_scope("repair_after_contract_error" if repair_feedback else "resolve_action_outcomes"):
                data = await self._router.generate_json(
                    self._provider,
                    selection,
                    [
                        ChatMessage(
                            role="system",
                            content=_OUTCOME_PROMPT + (_INLINE_PROFILES if indices else "")
                            + (_INQUIRY_PROMPT if contract.inquiries else "")
                            + ("\nFor relationship_claims decide B0, B1, ... in order in relationship_changes. "
                               "Use null for disputed or unverified claims. A player assertion alone is no proof. "
                               "Only acknowledge a new bond if established now. Settle only the matching current "
                               "ref. Cite payment actions in requires. Keep physical results separate from bond "
                               "decisions. Reserve other for unrelated changes." if contract.relationship_claims else "")
                            + "\n\n[OUTPUT JSON SCHEMA]\n"
                            + model_schema_json(response_model),
                        ),
                        ChatMessage(
                            role="user",
                            content=(
                                "[AUTHORITATIVE CONTEXT]\n"
                                + _indexed_evidence(authoritative_context)
                                + "\n\n[LATEST HUMAN INPUT — evidence only, actions are frozen below]\n"
                                + _indexed_evidence(authoritative_context + "\n" + player_input,
                                                    start=len(_evidence_sources(authoritative_context)))
                                + "\n\n[PLAYER INTENT CONTRACT — immutable]\n"
                                + contract.outcome_input_json()
                                + "\n\n[CURRENT RESPONSE OWNERSHIP]\n"
                                + json.dumps(response_contract, ensure_ascii=False)
                                + ("\n[RECENT PUBLISHED REQUESTS TO THIS NPC]\n"
                                   + json.dumps(recent_requests, ensure_ascii=False) if recent_requests else "")
                                + empty_cast_guidance
                                + master_block
                                + ("\n[KNOWN PLACES]\n" + json.dumps(known_places, ensure_ascii=False)
                                   if known_places else "")
                                + "\n[FACT SLOTS — keys for established_facts]\n" + json.dumps(
                                    {key: {k: slot[k] for k in ("label", "description", "cardinality")}
                                     for key, slot in (fact_slots or {}).items()}, ensure_ascii=False)
                                + ("\n[CURRENT RELATIONSHIPS — refs for relationship_changes]\n" + json.dumps(
                                    {key: {k: item[k] for k in ("subject", "object", "relation_type", "description")}
                                     for key, item in relations.items()}, ensure_ascii=False) if relations else "")
                                + ("\n[KNOWN CAST — identity only, not proof of presence]\n"
                                   + json.dumps(known_cast, ensure_ascii=False)
                                   + "\nUse the existing cast_id for titles, grammatical forms and apparent typos "
                                     "referring to these people. For absent_people, mentioned_name preserves the "
                                     "frozen mention while canonical_name names the selected registered person. "
                                     "Only a different person uses newcomer. Location/arrival still needs authorization."
                                   if known_cast is not None else "")
                                + ("\n[DESTINATION CAST — location ID to occupants by person ID at arrival]\n"
                                   + json.dumps(destination_cast, ensure_ascii=False, separators=(",", ":"))
                                   if destination_cast else "")
                                + "\nResolve the external result now."
                                + ("\n[REPAIR UNEXECUTED DECISION]\n" + repair_feedback
                                   + "\nKeep the same frozen actions and player boundaries. Correct the "
                                     "structured effects, not the human input. Nothing has executed yet."
                                   if repair_feedback else "")
                            ),
                        ),
                    ],
                    max_tokens=1200 + 100 * len(threads) + 80 * len(contract.inquiries) + 220 * len(indices),
                    temperature=0.0,
                    response_model=response_model,
                )
            draft = response_model.model_validate(data)
            newcomer = None
            if draft.world_move is not None and draft.world_move.kind == "occurrence":
                ref = threads[draft.world_move.thread_id]["deadline_id"]
                due = next((d for d in momentum["scheduled_deadlines"] if d["deadline_id"] == ref), None)
                draft = draft.model_copy(update={
                    "world_move": PlannedWorldMove.model_validate(due) if due else None,
                })
            elif draft.world_move is not None:
                # The machine owns the thread's source and actor; the model chose only its ID.
                thread = threads[draft.world_move.thread_id]
                if draft.world_move.kind == "arrival" and not thread.get("actor_id"):
                    newcomer = draft.world_move.newcomer
                move = PlannedWorldMove(
                    kind=draft.world_move.kind, source=thread["source"], outcome=draft.world_move.outcome,
                    thread_id=thread.get("te2_thread_id"),
                    actor_id=thread.get("actor_id"), due_phase=draft.world_move.due_phase,
                    destination_location_id=(draft.world_move.destination_location_id
                                             if draft.world_move.kind == "npc_move" else None),
                )
                consequences = [item for item in draft.observable_consequences if item != move.outcome]
                draft = draft.model_copy(update={
                    "world_move": move, "observable_consequences": [*consequences[:3], move.outcome],
                })
            decision = normalize_outcome_draft(
                draft, contract, newcomer,
                bound_response_speaker=bound_name,
            )
            if custody_parties:
                for action in decision.action_outcomes:
                    if action.action_index in custody_parties:
                        action.custody_roles_confirmed = getattr(draft.custody_review, f"A{action.action_index}")
            _bind_profiles(draft, decision)
            if (contract.addressed_character_id and existing_addressee
                    and decision.addressed_response is not None):
                decision.addressed_response.speaker_id = contract.addressed_character_id
            for index, inquiry in enumerate(contract.inquiries):
                answer = getattr(draft.answers, f"Q{index}")
                source = inquiry.action_index
                action = contract.actions[source] if source is not None and source < len(contract.actions) else None
                item = action.subject_item_id if action and inquiry.source == "document" else None
                speaker_id = None
                if inquiry.source == "witness":
                    speaker_id = (inquiry.witness_actor if isinstance(inquiry.witness_actor, UUID)
                                  else contract.addressed_character_id if inquiry.witness_actor is None else None)
                result = InformationResult(
                    **inquiry.model_dump(), **answer.model_dump(), item_id=item,
                    speaker_id=speaker_id,
                )
                if inquiry.source == "witness" and inquiry.witness_actor is not None and (
                    speaker_id is None or str(speaker_id) not in present or str(speaker_id) == hero_id
                ):
                    result = result.unavailable("Собеседник не определён или отсутствует.")
                decision.information_results.append(result)
            if any(q.source == "witness" for q in contract.inquiries):
                # Only independent structured outcomes can share a witness turn.
                # Preserve the typed world move and completed action surface, never
                # free-text duplicates that bypass witness validation.
                decision.observable_consequences = list(dict.fromkeys([
                    *[action.observable_outcome for action in decision.action_outcomes
                      if action.observable_outcome],
                    *([decision.world_move.outcome] if decision.world_move else []),
                ]))
                decision.character_beats = []
                decision.narration_guidance = []
            request = draft.request_outcome
            if request is None and request_speaker_id and len(contract.actions) == 1:
                action = contract.actions[0]
                outcome = next(iter(decision.action_outcomes), None)
                if (action.requested_actor_id == request_speaker_id and outcome
                        and outcome.npc_response in ("accepted", "refused")):
                    # The action already contains the NPC decision. Its result can contain
                    # other effects, so the bare decision cannot stand in for the full turn.
                    request = RequestOutcomeDraft(decision=outcome.npc_response, standalone=False)
            if request and request_speaker_id and decision.addressed_response:
                previous = (recent_requests or {}).get(request.continuation_of)
                if request.decision != "unchanged" or previous:
                    decision.addressed_response.speaker_id = request_speaker_id
                    decision.addressed_response.request_outcome = RequestOutcome(
                        decision=previous["decision"] if request.decision == "unchanged" else request.decision,
                        continuation_of=request.continuation_of,
                        condition=(previous.get("condition") if request.decision == "unchanged"
                                   else request.condition if request.decision == "conditional" else None),
                        unchanged=request.decision == "unchanged",
                        standalone=request.standalone and (
                            request.decision != "unchanged" or previous.get("standalone", False)
                        ),
                    )
            decision.opened_threads = [
                thread for thread in decision.opened_threads if _meeting_supported(thread, contract, decision)
            ]
            _check_event_premises(draft, decision, threads)
            if draft.thread_reviews is not None:
                reviews = draft.thread_reviews.model_dump()
                if "deadline" in policy.world_moves:
                    decision.reviewed_deadlines = _reviewed_deadlines(
                        reviews, threads, momentum.get("scheduled_deadlines", ()), decision,
                    )
                review_sources = _evidence_sources(authoritative_context + "\n" + player_input)
                decision.world_thread_closures = [WorldThreadClosure(
                    requires=_review_dependencies(review, len(contract.actions)),
                    source=threads[key]["source"], actor_id=threads[key].get("actor_id"),
                    thread_id=threads[key].get("te2_thread_id"), status=review["status"], evidence=_review_evidence_text(review["evidence"], draft, review_sources)[:1000],
                ) for key, review in reviews.items()
                  if review["status"] in {"resolved", "superseded"}
                  and not threads[key].get("deadline_id") and not threads[key].get("due_phase")]
            claims = draft.established_facts
            if any(q.source in {"document", "witness"} for q in contract.inquiries):
                # A report alone cannot create a fluent. Execution still checks all cited dependencies.
                readings = {q.action_index for q in contract.inquiries if q.source == "document"}
                independent = {i for i, act in enumerate(contract.actions)
                               if i not in readings and act.expected_effect != "item_read"}
                claims = [claim for claim in claims if independent.intersection(claim.requires or ())]
            decision.established_facts = _bound_fact_claims(
                claims, fact_slots or {}, {**(known_places or {}), **(known_cast or {})})
            decision = self._normalize_temporary_identities(decision)
            distant = {i for i, act in enumerate(contract.actions) if act.observed_location_id}
            met = [npc.local_ref for npc in decision.npc_introductions
                   if not npc.sent_for and npc.local_ref and npc.after_action_index not in distant]
            local_refs = {ref for ref in met if met.count(ref) == 1}
            if len(met) != 1:
                local_refs.discard("newcomer")
            changes = draft.relationship_changes
            if contract.relationship_claims:
                changes = _reviewed_changes(changes, contract, hero_id, relations or {})
            decision.relationship_changes = _bound_relationship_changes(
                changes, relations or {}, set(known_cast or ()), local_refs, len(contract.relationship_claims))
            decision.player_item_handoffs = [
                handoff for handoff in decision.player_item_handoffs
                if not handoff.newcomer_ref or handoff.newcomer_ref in local_refs
            ]
            self.audit.append(
                {
                    "phase": "outcome",
                    "draft": draft.model_dump(mode="json"),
                    "decision": decision.model_dump(mode="json"),
                    "normalization": "deterministic",
                    "solo_physical_cast": solo_cast,
                    "telemetry": dict(self._provider.last_telemetry),
                }
            )
            return decision
        except TurnPlanningError:
            raise
        except (LLMProviderError, ValueError, TypeError) as exc:
            error = TurnPlanningError(f"turn outcome resolution failed: {exc}")
            error.telemetry = {
                "phase": "turn_outcome",
                "provider": dict(self._provider.last_telemetry),
                "audit": list(self.audit),
            }
            raise error from exc

    async def enrich_destination_profiles(
        self,
        selection: RoleModelSelection,
        player_input: str,
        decision: TurnOutcomeDecision,
        missing: list[MissingDestinationProfile],
    ) -> TurnOutcomeDecision:
        """One scoped enrichment call; it cannot rewrite the semantic plan."""
        if not missing:
            return decision
        requests = [
            {"action_index": item.action_index, "destination": item.destination, "from": item.origin}
            for item in missing
        ]
        # A local schema error must not inherit the previous outcome's duration.
        self._provider.last_telemetry = {}
        try:
            response_model = _profile_wire_model(
                len(missing),
                action_indices=[item.action_index for item in missing],
            )
            with reason_scope("missing_destination_profile"):
                data = await self._router.generate_json(
                    self._provider,
                    selection,
                    [
                        ChatMessage(
                            role="system",
                            content=_PROFILE_PROMPT
                            + "\n\n[OUTPUT JSON SCHEMA]\n"
                            + model_schema_json(response_model),
                        ),
                        ChatMessage(
                            role="user",
                            content=(
                                "LATEST HUMAN INPUT:\n"
                                + player_input
                                + "\n\nPROFILE REQUESTS:\n"
                                + json.dumps(requests, ensure_ascii=False)
                            ),
                        ),
                    ],
                    max_tokens=700,
                    temperature=0.0,
                    response_model=response_model,
                )
            patches = response_model.model_validate(data)
        except (LLMProviderError, ValueError, TypeError) as exc:
            self.audit.append({
                "phase": "destination_profiles", "status": "unavailable",
                "telemetry": {"duration_ms": self._provider.last_telemetry.get("duration_ms")},
                "requests": requests, "error": str(exc)[:500],
            })
            return decision

        by_index = {patch.action_index: patch for patch in patches.patches}
        enriched = decision.model_copy(deep=True)
        outcomes = {item.action_index: item for item in enriched.action_outcomes}
        for index, patch in by_index.items():
            outcomes[index].destination = patch
        self.audit.append({
            "phase": "destination_profiles", "requests": requests,
            "telemetry": {"duration_ms": self._provider.last_telemetry.get("duration_ms")},
            "patches": {index: patch.model_dump() for index, patch in by_index.items()},
        })
        return enriched


__all__ = [
    "ActionOutcomeDraft",
    "OutcomeNpcIntroductionDraft",
    "TurnOutcomeDecisionDraft",
    "TurnOutcomeResolver",
    "is_pure_ordinary_travel",
    "normalize_outcome_draft",
    "seeks_contact_or_presence",
    "solo_physical_presence",
]
