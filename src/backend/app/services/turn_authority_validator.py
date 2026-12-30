from __future__ import annotations

import json
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, create_model

from app.models.narration_validation import NarrationValidationResult, NarrationViolation
from app.models.turn import ChatMessage
from app.models.turn_authority import TurnAuthority
from app.providers.llm_provider import LLMProvider, LLMProviderError
from app.services.actor_turn_authority_guard import quotation_ranges, speech_spans
from app.services.entity_identity import identity_key
from app.services.llm_usage_tracker import record_decision
from app.services.narration_validator import NarrationValidationError
from app.services.provider_request_timing import local_span
from app.services.role_model_router import ModelRole, RoleModelRouter, RoleModelSelection
from app.services.turn_performance import call_reason, reason_scope

FOUR_BANS = frozenset({"absent_character", "canon_conflict", "player_agency", "invalid_movement"})
# Prose cannot change the world: movement and item positions are typed upstream and executed by
# code. The validator judges prose only for the bans prose itself can commit. A canon conflict is
# reported separately and must cite the ref it contradicts: without a ref there is no conflict.
PROSE_BANS = tuple(sorted(FOUR_BANS - {"canon_conflict"}))
_CORRECTION = {
    "absent_character": "Убери этого человека из сцены: его нет здесь по фактам хода.",
    "canon_conflict": "Верни это место к установленным фактам хода.",
    "player_agency": "Убери за игрока новые слова, решения, мысли или действия.",
    "invalid_movement": "Оставь персонажа там, где он находится по фактам хода.",
}


class NarrationFindings(BaseModel):
    """Violations only: the verdict is derived in code, no walk-through and no summary."""
    violations: list[NarrationViolation] = Field(default_factory=list, max_length=12)


def candidate_sentences(text: str) -> dict[str, str]:
    """Code-numbered sentences S<n>: the validator cites an anchor, never re-types prose."""
    fragments = dict.fromkeys(
        chunk.strip()
        for match in re.finditer(r"[^.!?\n]+(?:[.!?]|$)", text)
        for start in range(0, len(match.group()), 1000)
        if (chunk := match.group()[start:start + 1000]).strip()
    ) or {text: None}
    return {f"S{index}": sentence for index, sentence in enumerate(fragments)}


def _quotation_sources(authority: TurnAuthority) -> dict[str, str]:
    """Use the same turn-local IDs as validator_payload. Custody alone proves no contents."""
    sources = {f"I{i}": state.revealed_content for i, state in enumerate(authority.item_states)
               if state.revealed_content and state.content_source_step_id}
    sources.update({f"A{i}": step["outcome"] for i, step in enumerate(authority.executed_steps())
                    if step["status"] == "completed" and step["action_type"] == "observation" and step["outcome"]})
    return sources


def findings_model(authority: TurnAuthority, candidate_text: str, *, has_prefix: bool = False) -> type[BaseModel]:
    """A violation is a prose ban and the anchor of the sentence committing it; a cast member's
    identity is a fact too, so every personal name the prose gives is bound to its cast name."""
    absent = tuple(authority.known_absent_character_names)
    sentences = tuple(candidate_sentences(candidate_text))
    found = create_model(
        "FoundViolation", __config__=ConfigDict(extra="forbid"),
        violation_type=(Literal[PROSE_BANS], ...),
        sentence=(Literal[sentences], ...),
        known_absent_name=((Literal[absent] if absent else type(None)) | None, None),
    )
    speakers = tuple(dict.fromkeys([*authority.present_character_names, *authority.allowed_new_npc_names,
                                   *authority.present_before_departure]))
    naming = create_model(
        "GivenName", __config__=ConfigDict(extra="forbid"),
        sentence=(Literal[sentences], ...),
        who=(Literal[speakers] if speakers else str, ...),
        name=(str, Field(max_length=80, description="The personal name the prose gives them.")),
    )
    records = tuple(_quotation_sources(authority))
    if records:
        naming = naming | create_model(
            "QuotedName", __config__=ConfigDict(extra="forbid"),
            sentence=(Literal[sentences], ...),
            quoted_from=(Literal[records], Field(description=(
                "A verbatim quotation of this observed result or disclosed record, not a cast identity."))),
            name=(str, Field(min_length=1, max_length=80)),
        )
    refs = tuple(authority.citable_refs())
    conflict = create_model(
        "CanonConflict", __config__=ConfigDict(extra="forbid"),
        sentence=(Literal[sentences], ...),
        contradicts=(Literal[refs] if refs else str, ...),
    )
    motion = Literal[sentences]
    local = tuple(f"A{i}" for i, step in enumerate(authority.executed_steps()) if step.get("within_location_id"))
    if local and authority.player_character_id:
        motion = motion | create_model(
            "LocalMotion", __config__=ConfigDict(extra="forbid"),
            sentence=(Literal[sentences], ...), actor_id=(Literal[str(authority.player_character_id)], ...),
            within_step=(Literal[local], Field(description=(
                "Executed step for the hero moving WITHIN this location. For any other actor "
                "or a different location report the bare sentence anchor."))),
        )
    dispatched = tuple(str(receipt["item_id"]) for receipt in authority.inventory_receipts()
                       if receipt.get("item_operation") == "dispatch" and receipt.get("item_id"))
    if dispatched:
        motion = motion | create_model(
            "ItemDispatch", __config__=ConfigDict(extra="forbid"),
            sentence=(Literal[sentences], ...),
            dispatched_item_id=(Literal[dispatched], Field(description=(
                "Only the item leaves via this completed receipt. Any character crossing "
                "a location boundary still needs a separate sentence anchor."))),
        )
    physical = {}
    if authority.physical_cast is not None:
        keys = tuple(authority.cast_catalog())
        person = create_model(
            "PhysicalPerson", __config__=ConfigDict(extra="forbid"),
            sentence=(Literal[(*sentences, "prefix")] if has_prefix else Literal[sentences], ...),
            cast_ref=((Literal[keys] | None) if keys else type(None), ...),
        )
        physical["physical_people"] = (list[person], Field(description=(
            "One row per DISTINCT individuated person physically depicted, even if silent. "
            "The exact member of physical_cast with matching role, or null when unlisted. "
            "Never bind two different people to one cast member. Exclude mentions and anonymous crowds.")))
    custody = authority.custody_identity_catalog()
    if custody:
        rendered = create_model("TransferParty", __config__=ConfigDict(extra="forbid"),
            sentence=(Literal[sentences], ...), cast_ref=(Literal[tuple(authority.cast_catalog())] | None, ...))
        physical["custody_rendering"] = (create_model(
            "TransferCoverage", __config__=ConfigDict(extra="forbid"),
            **{key: (list[rendered], Field(description=(
                f"Which person does the CANDIDATE depict as {row['side']} of {row['item']}? "
                "Resolve by depicted role, not shared name or expected result. Null if unclear. "
                "One row per rendering; [] if no such transfer is depicted in these sentences."
            ))) for key, row in custody.items()}), ...)
    information = {}
    if authority.information_results:
        # Each Q key is required, even during a streaming batch. An absent key is
        # not evidence that the question was left unanswered. This is a semantic
        # audit of the prose, not a second set of outcomes.
        claim = create_model(
            "InquiryRendering", __config__=ConfigDict(extra="forbid"),
            sentence=(Literal[sentences], ...),
            kind=(Literal["answer", "unavailable"], ...),
            source=(Literal["witness", "inspection", "document", "state"], ...),
            speaker_ref=((Literal[tuple(authority.cast_catalog())] | None)
                         if authority.cast_catalog() else type(None), ...),
            faithful=(bool, Field(description="The result as rendered agrees with the typed detail; no new answer content.")),
        )
        audit = create_model(
            "InquiryCoverage", __config__=ConfigDict(extra="forbid"),
            **{key: (list[claim], Field(description=(
                "Every candidate sentence that delivers or denies this answer; [] only when not rendered."
            ))) for key in authority.information_catalog()},
        )
        information["inquiry_rendering"] = (audit, ...)
    return create_model(
        "NarrationFindings", __base__=NarrationFindings, **physical, **information,
        violations=(list[found], Field(default_factory=list, max_length=12)),
        canon_conflicts=(list[conflict], Field(default_factory=list, max_length=12 if refs else 0)),
        non_story_sentences=(list[Literal[sentences]], Field(default_factory=list, max_length=12)),
        **({
            "location_change_claims": (list[motion], Field(default_factory=list, max_length=12)),
        } if not authority.has_location_change_authority() else {}),
        names_given=(list[naming], Field(default_factory=list, max_length=4, description=(
            "Names given to cast members use who. Names only quoted from an observed record "
            "use quoted_from when available. [] if none."))),
    )


def _expand(data: dict, candidate: str, authority: TurnAuthority, prefix: str = "") -> list[NarrationViolation]:
    """Anchored findings become full violations; an untyped personal name is an identity conflict."""
    sentences = candidate_sentences(candidate)
    allowed_names = {
        name: {identity_key(name), *(identity_key(alias) for alias in aliases)}
        for name, aliases in authority.character_aliases.items()
    }
    response = authority.addressed_response
    if response and response.speaker_name and response.revealed_name:
        allowed_names.setdefault(response.speaker_name, {identity_key(response.speaker_name)}).add(
            identity_key(response.revealed_name)
        )
    identity_conflicts = []
    for item in data.get("names_given") or []:
        anchor, name = sentences[item["sentence"]], item["name"]
        if "quoted_from" in item:
            # Check the exact quoted span at this anchor, including a quote begun in the
            # verified prefix. A citation never grants the name to a cast member.
            source = _quotation_sources(authority).get(item["quoted_from"], "")
            whole = prefix + candidate
            start = len(prefix) + candidate.index(anchor)
            spans = [(left, right) for left, right in quotation_ranges(whole) if whole[left:right] in source]
            occurrences = list(re.finditer(re.escape(name), anchor)) if name else []
            if occurrences and all(any(left <= start + hit.start() and start + hit.end() <= right
                                       for left, right in spans) for hit in occurrences):
                continue
            correction = (f"Цитируй одну строку из {item['quoted_from']} точно, в кавычках «…», "
                          "без новых слов и подписей. Имя в записи не называет собеседника.")
        else:
            who = item["who"]
            if identity_key(name) in allowed_names.get(who, {identity_key(who)}):
                continue
            correction = f"Не давай имени «{name}»: в фактах он «{who}»."
        identity_conflicts.append(NarrationViolation(
            violation_type="canon_conflict", evidence=anchor, correction=correction,
        ))
    information_conflicts = []
    cast = authority.cast_catalog()
    custody = authority.custody_identity_catalog()
    for key, claims in (data.get("custody_rendering") or {}).items():
        expected = custody[key]
        for claim in claims:
            if expected["cast_ref"] != claim["cast_ref"]:
                who = cast[expected["cast_ref"]]
                side = "Получатель" if expected["side"] == "recipient" else "Передавший"
                information_conflicts.append(NarrationViolation(
                    violation_type="canon_conflict", evidence=sentences[claim["sentence"]],
                    correction=f"{side}: {who['name']} ({who.get('role') or expected['cast_ref']}). "
                               "Не приписывай передачу тёзке; укажи роль по квитанции." ))
    for key, claims in (data.get("inquiry_rendering") or {}).items():
        result = authority.information_results[int(key[1:])]
        for claim in claims:
            if claim["kind"] == "unavailable":
                valid = result.status == "unavailable" and claim["faithful"]
            else:
                # A reply has no authority to resurrect a downgraded inquiry.
                # For a witness, both the answer and its source are part of the
                # outcome. Same-name cast members cannot substitute for the ID.
                valid = (
                    result.status == "answered" and claim["faithful"]
                    and claim["source"] == result.source
                    and (result.source != "witness" or
                         (result.speaker_id is not None and
                          cast.get(claim["speaker_ref"], {}).get("id") == str(result.speaker_id)))
                )
                if valid and result.source == "document" and result.item_id is not None:
                    # A semantic judge may call an invented direct quotation "faithful". Only
                    # a contiguous excerpt of the source can stand as its literal wording.
                    state = next((i for i in authority.item_states if i.item_id == result.item_id
                                  and i.content_source_step_id and i.revealed_content), None)
                    anchor = sentences[claim["sentence"]]
                    whole = prefix + candidate
                    start = len(prefix) + candidate.index(anchor)
                    excerpt_spans = [(l, r) for l, r in quotation_ranges(whole)
                                     if l < start + len(anchor) and r > start]
                    if excerpt_spans and state:
                        valid = all(whole[l:r] in state.revealed_content or whole[l:r] == state.name
                                    for l, r in excerpt_spans)
            if valid:
                continue
            speaker = next((f"{ref} ({person['name']}, {person.get('role') or 'участник'})"
                            for ref, person in cast.items() if person["id"] == str(result.speaker_id)), "")
            expected = f"{speaker}: {result.detail}" if speaker else result.detail
            if result.status == "unavailable":
                expected = "Ответ не получен; не добавляй его содержание. " + result.detail
            correction = f"Верни к исходу вопроса {key}: {result.question} — {expected}"
            # The full bound detail remains in repair_payload; long disclosed
            # documents need not fit inside the violation's short correction.
            if len(correction) > 1000:
                correction = correction[:960] + "… См. полный исход в ФАКТАХ ХОДА."
            information_conflicts.append(NarrationViolation(
                violation_type="canon_conflict", evidence=sentences[claim["sentence"]],
                correction=correction,
            ))
    findings = data.get("violations") or []
    refs = authority.citable_refs()
    reported_movement = {item["sentence"] for item in findings if item["violation_type"] == "invalid_movement"}
    movement_claims = data.get("location_change_claims") if not authority.has_location_change_authority() else None
    return information_conflicts + [
        NarrationViolation(violation_type="invalid_movement", evidence=sentences[anchor],
                           correction=_CORRECTION["invalid_movement"])
        for anchor in dict.fromkeys(c for c in movement_claims or [] if isinstance(c, str))
        if anchor not in reported_movement
    ] + [
        NarrationViolation(violation_type=item["violation_type"], evidence=sentences[item["sentence"]],
                           correction=_CORRECTION[item["violation_type"]],
                           known_absent_name=item.get("known_absent_name"))
        for item in findings
    ] + [
        NarrationViolation(violation_type="canon_conflict", evidence=sentences[item["sentence"]],
                           correction=_canon_correction(authority, item["contradicts"], refs))
        for item in data.get("canon_conflicts") or []
    ] + identity_conflicts


def _canon_correction(authority: TurnAuthority, ref: str, refs: dict[str, str]) -> str:
    correction = f"Верни к установленному ({ref}): {refs[ref]}"
    if ref.startswith("A") and not authority.has_location_change_authority():
        # A step's text may read like a move the executor never made. Quoting it alone made the
        # repair re-add the move and then fail invalid_movement (QA-411 A-1).
        correction += " Никто не меняет места: позиции — только по фактам хода."
    return correction


def _gap(text: str) -> bool:
    return all(char.isspace() or unicodedata.category(char)[0] == "P" for char in text)


def _individuated(item, candidate: str, known_absent: list[str]) -> bool:
    """A forbidden person is a known absent cast member, or someone speaking in a quote (the evidence
    overlaps or directly abuts a speech span). Unnamed, non-speaking background is allowed."""
    if item.known_absent_name in known_absent:
        return True
    start = candidate.find(item.evidence.strip())
    if start < 0:
        return True  # the verdict cannot be located: keep it
    end = start + len(item.evidence.strip())
    for span in speech_spans(candidate):
        at = candidate.find(span)
        if at >= 0 and (at < end and start < at + len(span) or at >= end and _gap(candidate[end:at])
                        or at + len(span) <= start and _gap(candidate[at + len(span):start])):
            return True
    return False


def four_bans_only(
    result: NarrationValidationResult, authority: TurnAuthority | None = None, candidate: str = "",
) -> NarrationValidationResult:
    """Keep only errors typed as one of the four bans; anything else is a note, not a failure."""
    violations = [
        item if item.severity != "error" or (item.violation_type in FOUR_BANS and (
            item.violation_type != "absent_character" or authority is None
            or _individuated(item, candidate, authority.known_absent_character_names)
        ))
        else item.model_copy(update={"severity": "warning"})
        for item in result.violations
    ]
    errors = [item for item in violations if item.severity == "error"]
    return NarrationValidationResult(
        verdict="repair_required" if errors else "pass",
        summary=result.summary,
        violations=violations,
    )


class TurnAuthorityValidator:
    """One control-model call that judges prose against the four bans of a typed TurnAuthority.

    What is not forbidden is allowed. The typed facts come from ``TurnAuthority.validator_payload``;
    violations point to the sentence that needs repair.
    """

    SYSTEM_PROMPT = """[PROSE BANS CHECK]
You never continue the story. You receive the typed FACTS of one turn and candidate prose.
The typed facts define positions, custody and movement. Report ONLY these bans:

1. absent_character: a known_absent_characters entry is physically here, or an individuated person
   not in present_characters, allowed_new_npcs or allowed_existing_npc_arrivals speaks here in
   quotes. Unnamed, non-speaking background (a crowd, patrons, passers-by) is allowed.
   observed_elsewhere permits a sighting at the specified distant place only.
   A before_departure answer by a person in present_before_departure belongs to the original
   location, before the trip. It does not place the speaker at the destination.
   physical_cast overrides prose profiles, summaries and shared names. For physical_people bind
   each DISTINCT physically depicted person to one matching cast identity, or null. Silent named
   people count. Count repeated mentions of one person once. Different people sharing names count
   separately. Use prefix only for people depicted exclusively in the supplied prefix; use a
   candidate sentence anchor otherwise. Anonymous crowds and reported or distant people are not here.
   Before-departure participants are authorized at departure, not at destination.
   MENTIONING someone who is not here is allowed: names in dialogue, memories, rumours, elsewhere.
   Set known_absent_name to the exact known_absent_characters entry when it is one, else null.
2. canon_conflict: prose denies or overwrites a canon entry (F facts, N notes, E facts this turn
   establishes, B relationship decisions), scene_time, revealed document content, the result of an executed step (a completed
   step happened, a blocked step did not), or an item's recorded position or custody. Report each in
   canon_conflicts with the S anchor and the ref it contradicts (F/N/E/B, A step, I item, scene_time,
   request_outcome). What no ref states is not a conflict: new detail is allowed.
   B decisions alone settle relationship claims. A payment step shows a transfer only. Quoting an
   unconfirmed claim is allowed; presenting it as established or settled contradicts its B decision.
   Where a character is comes only from the typed positions and transitions. A step's text never
   moves anyone: prose that keeps a character where the typed positions put them never
   contradicts an A step.
   A request_outcome records the addressed NPC's decision, not execution. Preserve its terms;
   an unchanged decision already stood before this turn.
   Registered character_aliases refer to the same cast member. A cast member's identity is a fact too: list in names_given any personal name the
   prose gives them. A name in a quoted record is a report, not an identity assignment.
   Cite the observation or disclosed record with quoted_from. Never infer an alias from it.
   A custody ref alone cannot contradict what was read.
3. player_agency: prose gives the player character new speech, decisions, thoughts, feelings or
   voluntary actions beyond player_input. Rendering player_input itself, the world's result of it,
   and what the player character perceives is allowed. Only player_input authors the player
   character: a step outcome or consequence never authorizes words or acts player_input did not state.
4. invalid_movement: a character arrives, departs or changes locations without a corresponding
   typed transition or authorized arrival. Movement within the current place is allowed.
   When location_change_claims is in the schema, extract the S anchors where the prose
   depicts an actual change of physical location in this turn. Use LocalMotion for the hero
   following a within_location_id step, never for a different place or another person.
   ItemDispatch is the completed departure of the object alone, even if a keeper hands it
   over at the boundary. It never authorizes a change of location by a character.
   A decision to move, an offer,
   instructions, a gesture toward an exit, a quoted claim, and movement within the current
   place are not changes of location. Record claims independently of your violations list.

Present characters may speak, answer, refuse, stay silent, gesture, move within the current place,
or share opinions, claims and new information. But information_results Q entries settle exactly
what was learned in this turn. Do NOT let incidental dialogue or a same-name witness overwrite
one of these outcomes. When inquiry_rendering is required, independently audit EVERY Q entry.
For each sentence in the candidate that conveys its answer (including indirect narration, a
demonstration, testimony presented as fact, or a specific answer claimed by someone else), report
kind=answer and its actual source and speaker_ref (exact physical_cast role/identity, null if
unattributed/ambiguous). If a candidate explicitly says the answer could not be obtained, report
kind=unavailable. For either kind mark faithful only if it agrees in substance with the Q detail.
An unavailable Q never authorizes a specific new answer, even if a speaker would plausibly know
it; previously established independent canon and unrelated conversation are not answers to Q.
Use [] only if this Q is not rendered in the candidate; don't include prefix-only claims, but
use the prefix to resolve pronouns and continuation of dialogue. The same sentence may answer
multiple Qs; include it for each. None of the Qs must appear in any particular batch.
Style, completeness, pacing and atmosphere are not your concern.
For every other violation give only its ban and the S anchor of the sentence committing it.
Separately, non_story_sentences lists S anchors containing the model's private writing notes,
references to the generation process, or placeholders delegating the response to another agent.
Judge whether the sentence is outside the fiction in context. Words, phrases, roles, or
references to storytelling can legitimately appear in the setting or in character speech.
Do not flag them for wording alone. Leave both lists empty when neither issue applies.
"""

    def __init__(self, router: RoleModelRouter):
        self._router = router
        self._provider = LLMProvider()
        self._response_retries = 0

    @property
    def telemetry(self) -> dict:
        return {**dict(self._provider.last_telemetry or {}),
                "validation_response_retries": self._response_retries}

    async def validate(
        self,
        selection: RoleModelSelection,
        authority: TurnAuthority,
        candidate_text: str,
        context_prefix: str = "",
    ) -> NarrationValidationResult:
        """``context_prefix`` is prose already verified and shown to the player: it is context for
        judging ``candidate_text``, never re-judged, and only the candidate's sentences are anchored."""
        role = ModelRole.NARRATION_VALIDATOR.value
        self._response_retries = 0
        try:
            result = await self._validate(selection, authority, candidate_text, context_prefix)
        except NarrationValidationError as exc:
            record_decision("validate", "error", {"error": str(exc)[:500]}, role=role)
            raise
        record_decision("validate", result.verdict, result.trace(candidate_text), role=role)
        return result

    async def _validate(
        self,
        selection: RoleModelSelection,
        authority: TurnAuthority,
        candidate_text: str,
        context_prefix: str = "",
    ) -> NarrationValidationResult:
        if not candidate_text.strip():
            raise NarrationValidationError("Narrator returned empty prose")
        with local_span("validation.prepare"):
            wire = findings_model(authority, candidate_text, has_prefix=bool(context_prefix.strip()))
            messages = [
                ChatMessage(role="system", content=self.SYSTEM_PROMPT),
                ChatMessage(role="user", content=(
                    "[TURN FACTS]\n"
                    + json.dumps(authority.validator_payload(), ensure_ascii=False, separators=(",", ":"))
                    + ("\n\n[VERIFIED PREFIX]\n" + context_prefix
                       + "\n(Already checked and shown to the player: context only. Judge and "
                         "anchor only the candidate narration that continues it.)"
                       if context_prefix.strip() else "")
                    + "\n\n[CANDIDATE NARRATION]\n" + candidate_text
                    + "\n\n[SENTENCE ANCHORS]\n"
                    + json.dumps(candidate_sentences(candidate_text), ensure_ascii=False)
                )),
            ]
        with reason_scope(call_reason.get() or "validate_narration"):
            try:
                data = await self._router.generate_json(
                    self._provider, selection, messages, max_tokens=700,
                    temperature=0.0, response_model=wire,
                )
                data = wire.model_validate(data).model_dump()
            except (LLMProviderError, ValueError, TypeError) as exc:
                raise NarrationValidationError(str(exc)) from exc
        return self._interpret(authority, candidate_text, data, context_prefix)

    @staticmethod
    def _interpret(
        authority: TurnAuthority, candidate_text: str, data: dict, context_prefix: str = "",
    ) -> NarrationValidationResult:
        prefix = f"{context_prefix} " if context_prefix.strip() else ""
        violations = _expand(data, candidate_text, authority, prefix)
        result = NarrationValidationResult(verdict="repair_required" if violations else "pass",
                                           violations=violations[:12])
        # Speech spans are read over the whole published text: a quote may open in the prefix.
        whole = prefix + candidate_text
        result = four_bans_only(result, authority, whole)
        people = data.get("physical_people") or []
        anchors = candidate_sentences(candidate_text)
        used = {p["cast_ref"] for p in people if p["sentence"] == "prefix"}
        errors = []
        for person in people:
            anchor, ref = person["sentence"], person["cast_ref"]
            if anchor == "prefix":
                continue  # Already shown: never reject or retract the verified prefix.
            if ref is None or ref in used:
                errors.append(NarrationViolation(
                    violation_type="absent_character", evidence=anchors[anchor],
                    correction="Оставь только индивидуальных участников с подтверждёнными ролями.",
                ))
            used.add(ref)
        if errors:
            result = NarrationValidationResult(verdict="repair_required",
                                               violations=[*errors, *result.violations][:12])
        if not data.get("non_story_sentences"):
            return result
        sentences = candidate_sentences(candidate_text)
        notes = [
            NarrationViolation(
                violation_type="meta_language", evidence=sentences[anchor],
                correction="Убери служебную заметку и оставь только происходящее в сцене.",
            )
            for anchor in dict.fromkeys(data["non_story_sentences"])
        ]
        return NarrationValidationResult(
            verdict="repair_required", violations=[*notes, *result.violations][:12],
        )

    @staticmethod
    def repair_prompt(
        authority: TurnAuthority,
        candidate: str,
        result: NarrationValidationResult | None,
        beat_failure: str | None = None,
        repeats: list[str] = (),
        script_intrusions: list[str] = (),
    ) -> str:
        violations = [
            f"- {item.violation_type}: «{item.evidence}» -> {item.correction}"
            for item in (result.violations if result else [])
            if item.severity == "error"
        ]
        if beat_failure:
            violations.append(
                f"- Бит принадлежит {authority.beat_owner_name}: он сам говорит, отказывает, "
                f"уходит или действует ({beat_failure})."
            )
        violations += [f"- дословный повтор уже сказанного: «{line}» -> скажи иначе или новое."
                       for line in repeats]
        violations += [f"- символы чужого письма в тексте: «{word}» -> напиши это слово по-русски."
                       for word in script_intrusions]
        return (
            "[REPAIR REJECTED NARRATION]\n"
            "Отредактируй текст минимально: исправь только перечисленные места и сохрани всё "
            "остальное, включая реплики присутствующих персонажей. Ответ на русском языке.\n\n"
            "ФАКТЫ ХОДА:\n"
            + json.dumps(authority.repair_payload(), ensure_ascii=False, separators=(",", ":"))
            + "\n\nНАРУШЕНИЯ:\n"
            + ("\n".join(violations) or (result.summary if result else ""))
            + "\n\n[REJECTED CANDIDATE]\n"
            + candidate
        )


__all__ = ["FOUR_BANS", "PROSE_BANS", "TurnAuthorityValidator", "four_bans_only"]
