from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, create_model
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.repositories.provider_config_repo import ProviderConfigRepository
from app.db.tables import Belief, Entity
from app.models.narration_validation import (
    GrantedBeat,
    GrantedNarration,
    NarrationValidationResult,
    RouteDisclosure,
)
from app.models.turn import ChatMessage
from app.models.turn_authority import TurnAuthority
from app.providers.llm_provider import (
    LLMProvider,
    LLMProviderError,
    LLMProviderTruncatedError,
)
from app.services import provisional_narration
from app.services.actor_turn_authority_guard import _word_key, segment_actor_response, speech_spans
from app.services.json_field_stream import JsonStringFieldStream
from app.services.llm_usage_tracker import record_decision, record_provider_telemetry
from app.services.narration_meta_guard import leaked_meta_lines
from app.services.narration_publication_guard import (
    NarrationPublicationError,
    NarrationPublicationGuard,
)
from app.services.narration_validator import NarrationValidationError, NarrationValidator
from app.services.role_model_router import ModelRole, RoleModelRouter, RoleModelSelection
from app.services.script_consistency import consistent_script, foreign_script_intrusions, stable_for_preview
from app.services.streaming_validation import StreamingValidation
from app.services.turn_authority_validator import TurnAuthorityValidator, candidate_sentences
from app.services.turn_performance import reason_scope


class NarrationRefused(RuntimeError):
    """Honest failure: nothing is published and the saga rolls the turn back."""


NARROWED_CONTRACT = (
    "[NARROWED CONTRACT]\nThe previous narration was rejected: {reason}\n"
    "Narrate ONLY the confirmed outcomes below, in your own voice and style as this master, "
    "in the campaign's narrative_person, in Russian. Add no new people, objects, places, facts or player actions.\n"
    "CONFIRMED OUTCOMES:\n{contract}"
)


# What the player has already read stays: a rewrite only continues it (QA-413 D-2).
SHOWN_OPENING = (
    "\n\n[ALREADY SHOWN TO THE PLAYER]\n{opening}\n"
    "The player has already read this opening; it stays verbatim. Write only the narration that "
    "continues it, without repeating it."
)


SENTENCE_REPAIR_INSTRUCTION = (
    "\n\nВерни только замену указанного предложения в поле replacement. "
    "Остальные предложения движок сохранит дословно."
)


class NarrationSentenceRepair(BaseModel):
    model_config = ConfigDict(extra="forbid")

    replacement: str = Field(min_length=1, max_length=500)


@dataclass(frozen=True)
class AuthorityNarrationResult:
    text: str
    telemetry: dict
    validation_run_id: UUID | None = None
    validation_status: str = "not_invoked"
    beat: GrantedBeat | None = None


class AuthorityNarrationPipeline:
    """Render authoritative prose, with a receipt for travel that needs no model-authored result."""

    def __init__(
        self,
        session: AsyncSession,
        router: RoleModelRouter,
        provider: LLMProvider | None = None,
    ):
        self._session = session
        self._router = router
        self._provider = provider or LLMProvider()
        # Receives the draft's tokens as they stream (StreamingValidation.feed).
        self._token_sink: Callable[[str], None] | None = None

    @property
    def last_telemetry(self) -> dict:
        return dict(self._provider.last_telemetry or {})

    async def _record_narrator_usage(
        self,
        selection: RoleModelSelection,
        telemetry: dict,
    ) -> dict:
        annotated = {
            **dict(telemetry or {}),
            "model_role": ModelRole.NARRATOR.value,
            "role_model_source": selection.source,
            "resolved_model": selection.config.model_name,
        }
        await record_provider_telemetry(annotated)
        return annotated

    @staticmethod
    def _repair_body(patch: str, before: str, after: str = "") -> str:
        """A replacement can echo its context. Only trim exact complete edges.

        Leave intentional repeats inside the patch and elsewhere in the draft
        untouched. Never change the bytes already published to the player.
        """
        body, left, right = patch.strip(), before.rstrip(), after.lstrip()
        # Match whole sentence ranges, including multi-sentence openings.
        for start in range(max(0, len(left) - len(body)), len(left)):
            if start and (
                not left[start - 1].isspace()
                or not left[:start].rstrip().endswith((".", "!", "?", "…"))
            ):
                continue
            overlap = left[start:]
            if body == overlap and body.endswith((".", "!", "?", "…")):
                return ""
            if body.startswith(overlap) and body[len(overlap):len(overlap) + 1].isspace():
                body = body[len(overlap):].lstrip()
                break
        for end in range(min(len(right), len(body)), 0, -1):
            if end < len(right) and not right[end].isspace():
                continue
            if (right[end - 1] in ".!?…" and body.endswith(right[:end])
                    and (end == len(body) or body[:-end].rstrip().endswith((".", "!", "?", "…")))):
                body = body[:-end].rstrip()
                break
        return body

    @staticmethod
    def _merge_continuation(prefix: str, continuation: str) -> str:
        if not prefix:
            return continuation
        if not continuation:
            return prefix
        max_overlap = min(300, len(prefix), len(continuation))
        for size in range(max_overlap, 15, -1):
            if prefix[-size:].casefold() == continuation[:size].casefold():
                return prefix + continuation[size:]
        separator = (
            ""
            if prefix.endswith((" ", "\n"))
            or continuation.startswith((" ", "\n"))
            else " "
        )
        return prefix + separator + continuation

    @staticmethod
    def _continuation_messages(
        messages: list[ChatMessage],
        partial_text: str,
    ) -> list[ChatMessage]:
        return [
            *messages,
            ChatMessage(role="assistant", content=partial_text[-4000:]),
            ChatMessage(
                role="user",
                content=(
                    "[CONTINUE TRUNCATED NARRATION]\n"
                    "Продолжи ровно с места обрыва. Не повторяй уже написанное, не меняй исход "
                    "хода и не добавляй новых действий героя. Дай только завершение художественного "
                    "ответа на русском языке."
                ),
            ),
        ]

    async def _stream_once(
        self,
        messages: list[ChatMessage],
        selection: RoleModelSelection,
        *,
        temperature: float,
    ) -> tuple[str, dict]:
        chunks: list[str] = []
        async for token in self._provider.generate_stream(
            messages,
            selection.config,
            selection.api_key,
            temperature=temperature,
        ):
            chunks.append(token)
        text = "".join(chunks).strip()
        if not text:
            raise LLMProviderError("Narrator returned empty prose")
        telemetry = await self._record_narrator_usage(
            selection,
            dict(self._provider.last_telemetry or {}),
        )
        return text, telemetry

    async def _generate_text(
        self,
        messages: list[ChatMessage],
        selection: RoleModelSelection,
        *,
        temperature: float,
    ) -> tuple[str, dict]:
        chunks: list[str] = []
        try:
            async for token in self._provider.generate_stream(
                messages,
                selection.config,
                selection.api_key,
                temperature=temperature,
            ):
                chunks.append(token)
                if self._token_sink is not None:
                    self._token_sink(token)
        except LLMProviderTruncatedError as exc:
            first_telemetry = await self._record_narrator_usage(
                selection,
                dict(self._provider.last_telemetry or {}),
            )
            partial = "".join(chunks).strip() or exc.partial_text.strip()
            finish_reason = str(first_telemetry.get("finish_reason") or "").casefold()
            if partial and finish_reason == "stop":
                first_telemetry["completion_recovered_from_false_punctuation_truncation"] = True
                first_telemetry["status"] = "completed"
                return partial, first_telemetry
            if not partial:
                raise

            continuation_messages = self._continuation_messages(messages, partial)
            continuation, second_telemetry = await self._stream_once(
                continuation_messages,
                selection,
                temperature=temperature,
            )
            merged = self._merge_continuation(partial, continuation).strip()
            if not merged:
                raise LLMProviderError("Narrator truncation recovery produced no usable prose")
            return merged, {
                **second_telemetry,
                "truncation_recovery": {
                    "status": "continued",
                    "first_attempt": first_telemetry,
                    "partial_characters": len(partial),
                    "continuation_characters": len(continuation),
                },
            }
        except LLMProviderError:
            await self._record_narrator_usage(
                selection,
                dict(self._provider.last_telemetry or {}),
            )
            raise

        text = "".join(chunks).strip()
        if not text:
            raise LLMProviderError("Narrator returned empty prose")
        telemetry = await self._record_narrator_usage(
            selection,
            dict(self._provider.last_telemetry or {}),
        )
        return text, telemetry

    async def _narrate(
        self,
        messages: list[ChatMessage],
        selection: RoleModelSelection,
        authority: TurnAuthority,
        *,
        temperature: float,
        diagnostic_reason: str = "render_authorized_narration",
    ) -> tuple[str, GrantedBeat | None, dict]:
        """Prose; under a beat grant, structured prose plus the narrator's typed beat claim."""
        if authority.beat_owner_id is None:
            with reason_scope(diagnostic_reason):
                text, telemetry = await self._generate_text(messages, selection, temperature=temperature)
            return text, None, telemetry
        # The schema admits only the owner's ID: strict decoding cannot mistype it (live B5 T4).
        from app.services.published_routes import route_catalog

        catalog = await route_catalog(self._session, authority.campaign_id)
        destinations = tuple(f"{kind}:{place['id']}" for place in catalog for kind in ("known", "new_in"))
        route = create_model("RegisteredRouteDisclosure", __base__=RouteDisclosure,
                             destination=(Literal[destinations] if destinations else str, ...))
        owner = create_model("GrantedBeat", __base__=GrantedBeat,
                             cast_id=(Literal[str(authority.beat_owner_id)], ...),
                             route_disclosures=(list[route], Field(default_factory=list, max_length=2)))
        wire = create_model("GrantedNarration", __base__=GrantedNarration, beat=(owner, ...))
        if catalog:
            import json

            messages = [*messages, ChatMessage(role="system", content=(
                "[ROUTE DISCLOSURES]\nRegistered places: " + json.dumps(catalog, ensure_ascii=False)
                + "\nWhen the beat owner gives definite directions from the CURRENT scene place to "
                  "a public destination, include route_disclosures in the beat. Select known:<ID> "
                  "for an existing destination; new_in:<parent ID> for a genuinely new place inside "
                  "a registered area, with its nominative name and physical profile. Reuse names/aliases. "
                  "evidence must be an exact fragment of beat.evidence containing those directions. "
                  "Include the full directions in beat.evidence. Ordinary directions are bidirectional=true. "
                  "Only an explicit physical obstacle to returning permits bidirectional=false; "
                  "one_way_evidence must quote that obstacle from the directions, otherwise null. "
                  "Use [] for rumours, lies, speculation, mere mentions, inaccessible destinations, "
                  "or routes starting elsewhere. This records knowledge, never movement or permission "
                  "to open a blocked passage."
            ))]
        if self._token_sink is not None:
            # The prose field streams to sentence validation while the typed beat is still written;
            # only the first stream counts, a repair attempt or fallback is checked whole instead.
            prose_stream = JsonStringFieldStream("prose", self._token_sink)
            streams: list[int] = []

            def feed_prose(delta: str, stream: int) -> None:
                streams[:] = streams or [stream]
                if stream == streams[0]:
                    prose_stream.feed(delta)

            self._provider.json_delta_sink = feed_prose
        try:
            with reason_scope(diagnostic_reason):
                narration = wire.model_validate(await self._router.generate_json(
                    self._provider, selection, messages,
                    temperature=temperature, response_model=wire,
                ))
        except (ValueError, TypeError) as exc:
            raise LLMProviderError(f"granted narration is malformed: {exc}") from exc
        finally:
            self._provider.json_delta_sink = None
        return narration.prose.strip(), narration.beat, self.last_telemetry

    @staticmethod
    def _repairable_fragment(authority: TurnAuthority, text: str, result: NarrationValidationResult | None) -> str:
        """The one failed sentence a sentence repair may replace, else "".

        Only an exact, unique, complete span; quoted speech and grants go to the full repair,
        which can adjust the surrounding punctuation and beat.
        """
        errors = [item for item in result.violations if item.severity == "error"] if result else []
        fragment = errors[0].evidence if len(errors) == 1 and authority.beat_owner_id is None else ""
        if (not fragment or fragment == text or text.count(fragment) != 1
                or any(mark in fragment for mark in ('«', '»', '"'))
                or fragment not in candidate_sentences(text).values()):
            return ""
        return fragment

    @staticmethod
    def _beat_failure(authority: TurnAuthority, prose: str, beat: GrantedBeat | None) -> str | None:
        if authority.beat_owner_id is None:
            return None
        failure = beat.failure(authority.beat_owner_id, authority.beat_owner_name, prose) if beat else "no beat returned"
        record_decision("beat", "unhonored" if failure else "honored", {
            "owner": authority.beat_owner_name, "owner_id": str(authority.beat_owner_id),
            **(beat.model_dump() if beat else {}), "failure": failure,
        })
        return failure

    async def _speech_history(self, campaign_id: UUID, authority: TurnAuthority):
        """One immutable snapshot for the preview, draft and all repairs of this turn."""
        rows = await self._session.execute(
            select(Belief.proposition, Belief.source_character_id)
            .join(Entity, Entity.id == Belief.source_character_id)
            .where(Entity.campaign_id == str(campaign_id), Belief.is_current.is_(True))
        )
        said, player_quotes = set(), set()
        for line, source_id in rows:
            said.add(_word_key(line))
            if source_id == str(authority.player_character_id):
                # A player's contribution may include a stage direction outside the
                # quote. Match the complete speech, not a common sentence within it.
                player_quotes.update(span for span in speech_spans(line)
                                     if span not in authority.player_input and len(candidate_sentences(span)) > 1)
        return said, player_quotes

    @staticmethod
    def _repeats(prose: str, said: set[str], player_quotes: set[str], *, preview: bool = False) -> list[str]:
        repeats = [line for line in segment_actor_response(prose, max_segments=80)
                   if _word_key(line) in said]
        repeats.extend(span for span in speech_spans(prose)
                       if span in player_quotes and span not in repeats)
        if repeats and not preview:
            record_decision("repeat", "rejected", {"sentences": repeats})
        return repeats

    async def _check(
        self,
        *,
        validator: TurnAuthorityValidator,
        audit: NarrationValidator,
        run,
        selection: RoleModelSelection,
        authority: TurnAuthority,
        candidate: str,
        attempt_index: int,
        span: tuple[int, int] | None = None,
    ) -> NarrationValidationResult:
        """Validates the candidate, or only its ``span`` with the text before it as context."""
        checked, prefix = (candidate[span[0]:span[1]], candidate[:span[0]].strip()) if span else (candidate, "")
        with reason_scope('validate_after_repair' if attempt_index else 'validate_narration'):
            result = await (
                validator.validate(selection, authority, checked, context_prefix=prefix)
                if prefix else validator.validate(selection, authority, checked)
            )
        await audit.record_attempt(
            run,
            attempt_index=attempt_index,
            candidate_text=candidate,
            result=result,
            telemetry={**validator.telemetry, "authority_version": authority.version,
                       **({"validated_span": list(span)} if span else {})},
        )
        return result

    async def _finish(
        self,
        *,
        audit: NarrationValidator,
        run,
        authority: TurnAuthority,
        text: str,
        status: str,
        repair_attempts: int,
        telemetry: dict,
        publication: dict,
        validation_result: NarrationValidationResult | None = None,
        reason: str | None = None,
        beat: GrantedBeat | None = None,
    ) -> AuthorityNarrationResult:
        if leaked_meta_lines(text):
            raise NarrationValidationError("Narrator output contains internal model notes")
        text = NarrationPublicationGuard.include_critical_world_outcome(authority, text)
        gate = await audit.finalize(
            run,
            status=status,
            final_text=text,
            repair_attempts=repair_attempts,
            failure_reason=reason[:2000] if reason else None,
        )
        return AuthorityNarrationResult(
            text=text,
            telemetry={
                **telemetry,
                "narration_validation": {
                    "status": gate.status,
                    "validation_run_id": str(gate.validation_run_id),
                    "authority_version": authority.version,
                    "publication_guard": publication,
                    **({"reason": reason[:2000]} if reason else {}),
                },
            },
            validation_run_id=gate.validation_run_id,
            validation_status=status,
            beat=beat,
        )

    async def generate(
        self,
        *,
        campaign_id: UUID,
        trigger_turn_id: UUID,
        scene_id: UUID | None,
        narrator_messages: list[ChatMessage],
        narrator_selection: RoleModelSelection,
        authority: TurnAuthority,
    ) -> AuthorityNarrationResult:
        """Validate prose and recover verified outcomes when safe to display alone."""
        audit = NarrationValidator(
            self._session,
            RoleModelRouter(ProviderConfigRepository(self._session)),
        )
        shown = [""]

        async def recover(reason: str, attempts: int, run=None) -> AuthorityNarrationResult:
            receipt = NarrationPublicationGuard.request_receipt(authority)
            source = "request_receipt"
            if not receipt:
                receipt = NarrationPublicationGuard.movement_receipt(authority)
                source = "movement_receipt"
            if not receipt:
                receipt = NarrationPublicationGuard.unavailable_information_receipt(authority)
                source = "unavailable_information_receipt"
            if not receipt:
                receipt = NarrationPublicationGuard.document_receipt(authority)
                source = "document_receipt"
            if not receipt:
                raise NarrationRefused(reason)
            if run is None:
                run = await audit.start_run(campaign_id, trigger_turn_id, scene_id, "", None)
            # Exact documentary text is canonical, not model prose to normalize.
            if source != "document_receipt":
                receipt = consistent_script(receipt, authority.present_character_names)
            if shown[0] and not receipt.startswith(shown[0]):
                receipt = f"{shown[0]}\n\n{receipt}"
            record_decision("publish", "safe_fallback", {"mode": source})
            return await self._finish(
                audit=audit, run=run, authority=authority, text=receipt,
                status="safe_fallback", repair_attempts=attempts, telemetry=self.last_telemetry,
                publication={"mode": "safe_fallback", "source": source, "validated_surface": False},
                reason=reason,
            )

        history = await self._speech_history(campaign_id, authority)
        # A streaming sentence boundary can fall inside a remembered quote.
        # Wait for its continuation before committing an immutable opening.
        quote_starts = tuple(candidate_sentences(span)["S0"] for span in history[1])
        script_references = [
            authority.player_input, *authority.present_character_names,
            *authority.allowed_new_npc_names, *authority.object_names,
            *authority.source_location_path, *authority.target_location_path,
            *authority.canon_lines().values(),
            *(message.content for message in narrator_messages if message.role == "system"),
        ]

        try:
            validation_selection = await self._router.resolve(
                campaign_id,
                ModelRole.NARRATION_VALIDATOR,
                narrator_selection.config,
            )
        except LLMProviderError as exc:
            return await recover(f"validator routing failed: {type(exc).__name__}: {exc}", 0)
        # Completed sentences of a prose draft are validated while the narrator keeps writing.
        streaming: StreamingValidation | None = None
        batch_telemetry: list[dict] = []
        # A sentence that fails mid-stream is repaired and re-judged while the narrator keeps
        # writing; the result is used only if the finished draft needs exactly that repair.
        eager: dict[str, asyncio.Task] = {}

        def opening_of(text: str) -> str:
            return shown[0] if shown[0] and text.startswith(shown[0]) else ""

        async def repair_early(fragment: str, before: str, partial: str, result: NarrationValidationResult):
            repair_provider = LLMProvider()  # the narrator's provider is still streaming
            messages = [*narrator_messages, ChatMessage(role="user", content=(
                TurnAuthorityValidator.repair_prompt(authority, partial, result) + SENTENCE_REPAIR_INSTRUCTION
            ))]
            with reason_scope("repair_narration_sentence"):
                patch = NarrationSentenceRepair.model_validate(await self._router.generate_json(
                    repair_provider, narrator_selection, messages,
                    temperature=settings.NARRATION_REPAIR_TEMPERATURE,
                    max_tokens=300, response_model=NarrationSentenceRepair,
                ))
            replacement = patch.replacement.strip()
            if not replacement:
                raise LLMProviderError("Sentence repair returned empty prose")
            checker = TurnAuthorityValidator(self._router)
            with reason_scope("validate_after_repair"):
                recheck = await (
                    checker.validate(validation_selection, authority, replacement, context_prefix=before)
                    if before else checker.validate(validation_selection, authority, replacement)
                )
            return before, replacement, recheck, dict(repair_provider.last_telemetry or {}), checker.telemetry

        if validation_selection is not None:
            async def validate_batch(batch: str, prefix: str, *, initial: bool = True) -> NarrationValidationResult:
                batch_validator = TurnAuthorityValidator(self._router)
                with reason_scope("validate_narration"):
                    result = await (
                        batch_validator.validate(validation_selection, authority, batch, context_prefix=prefix)
                        if prefix else batch_validator.validate(validation_selection, authority, batch)
                    )
                batch_telemetry.append(batch_validator.telemetry)
                if initial and result.verdict != "pass" and not eager:
                    fragment = self._repairable_fragment(authority, batch, result)
                    if fragment and streaming.text.count(fragment) == 1:
                        before = streaming.text[:streaming.text.index(fragment)].strip()
                        eager[fragment] = asyncio.ensure_future(
                            repair_early(fragment, before, f"{prefix} {batch}".strip(), result)
                        )
                return result

            def show_verified(prefix: str) -> None:
                # Decoder noise and model notes are caught on the whole draft later; never show them.
                if stable_for_preview(prefix) and not (
                    foreign_script_intrusions(prefix, script_references) or leaked_meta_lines(prefix)
                    or prefix.rstrip().endswith(quote_starts)
                    or self._repeats(prefix, *history, preview=True)
                ):
                    provisional_narration.publish(trigger_turn_id, prefix)
                    shown[0] = prefix

            streaming = StreamingValidation(validate_batch, on_verified=show_verified)
            self._token_sink = streaming.feed
        try:
            draft, beat, telemetry = await self._narrate(
                narrator_messages,
                narrator_selection,
                authority,
                temperature=settings.NARRATOR_TEMPERATURE,
            )
        except LLMProviderError as exc:
            if streaming is not None:
                streaming.cancel()
            return await recover(f"narrator failed: {type(exc).__name__}: {exc}", 0)
        finally:
            self._token_sink = None
        validator_model = validation_selection.config.model_name if validation_selection else None
        run = await audit.start_run(campaign_id, trigger_turn_id, scene_id, draft, validator_model)

        retry_stream: StreamingValidation | None = None

        async def retry_narration(*args, **kwargs):
            nonlocal retry_stream
            if retry_stream is not None:
                retry_stream.cancel()
                retry_stream = None
            if not shown[0]:
                batch_telemetry.clear()
                retry_stream = StreamingValidation(
                    lambda batch, prefix: validate_batch(batch, prefix, initial=False),
                    on_verified=show_verified,
                )
                self._token_sink = retry_stream.feed
            try:
                return await self._narrate(*args, **kwargs)
            finally:
                self._token_sink = None

        async def accepted(text: str, status: str, attempts: int, reason: str | None = None,
                           beat=None, validation=None, narrowed: bool = False):
            text = consistent_script(text.strip(), authority.present_character_names)
            if shown[0] and not text.startswith(shown[0]):
                return await recover("narration changed a verified opening", attempts, run)
            if not shown[0] and validation and validation.verdict == "pass":
                # Non-streaming providers and sentence-only patches.
                provisional_narration.publish(trigger_turn_id, text)
                shown[0] = text
            record_decision("publish", "narrowed_candidate" if narrowed else "validated_candidate",
                            {"status": status})
            return await self._finish(
                audit=audit,
                run=run,
                authority=authority,
                text=text.strip(),
                status=status,
                repair_attempts=attempts,
                telemetry=telemetry,
                publication={"mode": "narrowed_candidate" if narrowed else "validated_candidate",
                             "validated_surface": True},
                validation_result=validation,
                reason=reason,
                beat=beat,
            )

        async def narrow(reason: str, attempts: int, rejected: NarrationValidationResult | None = None,
                         opening: str = ""):
            """The typed outcome is a contract for one more narrator pass, never a publication."""
            opening = shown[0] or opening
            if NarrationPublicationGuard.document_receipt(authority):
                return await recover(reason, attempts, run)
            frame = NarrationPublicationGuard.stationary_retry(authority, rejected)
            record_decision("repair", "narrowed_contract", {
                "strategy": "stationary_snapshot" if frame else "narrowed_contract", "reason": reason[:500],
            }, role=ModelRole.NARRATOR.value)
            # The original messages contain the same disputed descriptions. Do
            # not feed them back beside the snapshot on this last attempt.
            context = narrator_messages if frame is None else [ChatMessage(
                role="system", content="Narrate the current scene in Russian. Use only the supplied state. "
                "Nobody changes location. Player input is intent, never evidence of execution.",
            )]
            try:
                contract = (json.dumps(frame, ensure_ascii=False, default=str) if frame is not None
                            else json.dumps(authority.repair_payload(), ensure_ascii=False, default=str)
                            if authority.information_results
                            else NarrationPublicationGuard.render_contract(authority))
            except NarrationPublicationError as exc:
                return await recover(f"{reason}; {exc}", attempts, run)
            corrections = "\n".join(
                f"- {item.correction[:240]}" for item in (rejected.violations if rejected else [])
                if item.severity == "error"
            )
            try:
                text, _, _ = await retry_narration(
                    [*context, ChatMessage(role="user", content=NARROWED_CONTRACT.format(
                        reason=f"{reason[:600]}\n{corrections[:800]}".rstrip(), contract=contract)
                        + (SHOWN_OPENING.format(opening=opening) if opening else ""))],
                    narrator_selection, authority, temperature=settings.NARRATION_REPAIR_TEMPERATURE,
                    diagnostic_reason="narrowed_narration",
                )
            except LLMProviderError as exc:
                return await recover(f"{reason}; narrowed narrator failed: {exc}", attempts + 1, run)
            if opening:
                text = f"{opening} {self._repair_body(text, opening)}".rstrip()
            if not (foreign_script_intrusions(text, script_references) or leaked_meta_lines(text)
                    or self._repeats(text, *history)):
                result = await check_candidate(
                    text, attempts + 1, (len(opening) + 1, len(text)) if opening and text != opening else None)
                if result.verdict == "pass":
                    return await accepted(text, "repaired", attempts + 1, reason=reason,
                                          validation=result, narrowed=True)
            return await recover(f"{reason}; narrowed retry did not pass", attempts + 1, run)

        if validation_selection is None:
            return await recover("validator routing unavailable", 0, run)

        validator = TurnAuthorityValidator(self._router)
        check = {
            "validator": validator,
            "audit": audit,
            "run": run,
            "selection": validation_selection,
            "authority": authority,
        }
        rejected_candidates: dict[str, NarrationValidationResult] = {}
        last_validation_index = 0

        async def check_candidate(candidate: str, attempt_index: int,
                                  span: tuple[int, int] | None = None) -> NarrationValidationResult:
            nonlocal last_validation_index
            last_validation_index = attempt_index
            if candidate in rejected_candidates:
                record_decision("validate", "previously_rejected",
                                {"attempt_index": attempt_index}, role=ModelRole.NARRATION_VALIDATOR.value)
                return rejected_candidates[candidate]
            stream = retry_stream if attempt_index else streaming
            result = await stream.finish(candidate) if stream is not None and span is None else None
            if result is None:
                result = await self._check(**check, candidate=candidate, attempt_index=attempt_index, span=span)
            else:
                await audit.record_attempt(
                    run, attempt_index=attempt_index, candidate_text=candidate, result=result,
                    telemetry={**(batch_telemetry[0] if len(batch_telemetry) == 1
                                  else {"validation_batches": list(batch_telemetry)}),
                               "authority_version": authority.version},
                )
            if result.verdict != "pass":
                rejected_candidates[candidate] = result
            return result

        try:
            beat_failure = self._beat_failure(authority, draft, beat)
            repeats = self._repeats(draft, *history)
            # Foreign-script garbage words are decoder noise, not prose: like a verbatim
            # repeat they disqualify the candidate from the surface, and the repair call
            # is told exactly which words to replace (playtest 2026-10-12: CJK tokens
            # reached published text because consistent_script only fixes mixed words).
            intrusions = [*foreign_script_intrusions(draft, script_references), *leaked_meta_lines(draft)]
            # A missed beat grant is an unhonored initiative decoration, not a forbidden
            # fact. When only the beat failed, the four-ban validator still guards the
            # authority surface: validated prose must reach the player instead of the
            # deterministic projection (playtest 2026-10-12: most safe_fallbacks were
            # otherwise-clean candidates lost to a grammatical-subject miss).
            if repeats or intrusions:
                result = None
                if streaming is not None:
                    streaming.cancel()
            else:
                result = await check_candidate(draft, 0)
                if result.verdict == "pass":
                    if beat_failure:
                        return await accepted(
                            draft, "passed", 0, reason=f"beat_unhonored: {beat_failure}", validation=result,
                        )
                    return await accepted(draft, "passed", 0, beat=beat, validation=result)

            fragment = self._repairable_fragment(authority, draft, result)
            early = None
            if fragment and fragment in eager and streaming is not None and streaming.text.strip() == draft:
                try:
                    early = await eager.pop(fragment)
                except (LLMProviderError, ValueError, NarrationValidationError) as exc:
                    record_decision("repair", "eager_failed", {"error": f"{type(exc).__name__}: {exc}"},
                                    role=ModelRole.NARRATOR.value)
                if early is not None and early[0] != draft[:draft.index(fragment)].strip():
                    early = None
            record_decision(
                "repair", "requested",
                {"strategy": "sentence_repair" if fragment else "single_model_repair",
                 **({"eager": True} if early is not None else {})},
                role=ModelRole.NARRATOR.value,
            )
            prompt = validator.repair_prompt(
                authority, draft, result, beat_failure, repeats, script_intrusions=intrusions,
            )
            replaced_span: tuple[int, int] | None = None
            early_result: NarrationValidationResult | None = None
            try:
                if early is not None:
                    _before, replacement, early_result, repair_telemetry, early_check_telemetry = early
                    repaired_beat = None
                elif fragment:
                    messages = [*narrator_messages, ChatMessage(role="user", content=(
                        prompt + SENTENCE_REPAIR_INSTRUCTION
                    ))]
                    with reason_scope("repair_narration_sentence"):
                        patch = NarrationSentenceRepair.model_validate(await self._router.generate_json(
                            self._provider, narrator_selection, messages,
                            temperature=settings.NARRATION_REPAIR_TEMPERATURE,
                            max_tokens=300, response_model=NarrationSentenceRepair,
                        ))
                    replacement = patch.replacement.strip()
                    if not replacement:
                        raise LLMProviderError("Sentence repair returned empty prose")
                    repaired_beat, repair_telemetry = None, self.last_telemetry
                else:
                    opening = opening_of(draft)
                    if opening:
                        prompt = validator.repair_prompt(
                            authority, draft[len(opening):].strip(), result, beat_failure, repeats,
                            script_intrusions=intrusions,
                        ) + SHOWN_OPENING.format(opening=opening)
                    repaired, repaired_beat, repair_telemetry = await retry_narration(
                        [*narrator_messages, ChatMessage(role="user", content=prompt)],
                        narrator_selection,
                        authority,
                        temperature=settings.NARRATION_REPAIR_TEMPERATURE,
                        diagnostic_reason="repair_narration",
                    )
                    if opening:
                        repaired = f"{opening} {self._repair_body(repaired, opening)}".rstrip()
                        # The opening already passed and was shown: only the continuation is judged.
                        if repaired != opening:
                            replaced_span = (len(opening) + 1, len(repaired))
                if fragment:
                    before, _, after = draft.partition(fragment)
                    body = self._repair_body(replacement, before, after)
                    if body != replacement:
                        early_result = None  # validate the actual span after removing the echo
                    if body:
                        repaired = before + body + after
                        replaced_span = (len(before), len(before) + len(body))
                    else:
                        # The entire patch was context. Validate the joined candidate, never an empty span.
                        repaired = before.rstrip() + after if after[:1].isspace() else before + after
            except (LLMProviderError, ValueError) as exc:
                return await narrow(f"repair narrator failed: {type(exc).__name__}: {exc}", 1,
                                    opening=opening_of(draft))
            telemetry = {**telemetry, "repair_generation": repair_telemetry}
            repaired_failure = self._beat_failure(authority, repaired, repaired_beat)
            repeats = self._repeats(repaired, *history)
            repaired_intrusions = [
                *foreign_script_intrusions(repaired, script_references), *leaked_meta_lines(repaired)
            ]
            if repeats or repaired_intrusions:
                repaired_result = None
            else:
                if early_result is not None:
                    # Judged while the narrator was still writing: recorded like any repair check.
                    repaired_result = early_result
                    last_validation_index = 1
                    await audit.record_attempt(
                        run, attempt_index=1, candidate_text=repaired, result=early_result,
                        telemetry={**early_check_telemetry, "authority_version": authority.version,
                                   "validated_span": list(replaced_span), "eager_repair": True},
                    )
                    if early_result.verdict != "pass":
                        rejected_candidates[repaired] = early_result
                else:
                    repaired_result = await check_candidate(repaired, 1, replaced_span)
                if repaired_result.verdict == "pass":
                    if repaired_failure:
                        return await accepted(
                            repaired, "repaired", 1,
                            reason=f"beat_unhonored: {repaired_failure}",
                            validation=repaired_result,
                        )
                    return await accepted(repaired, "repaired", 1, beat=repaired_beat, validation=repaired_result)
            return await narrow(
                (
                    # The four-ban validator is authoritative: a failed NPC beat
                    # must not mask a real canon/player-agency violation in the
                    # published audit reason.
                    (repaired_result.summary or "narration still breaks a ban after one repair")
                    if repaired_result is not None and repaired_result.verdict != "pass"
                    else f"verbatim repeat after one repair: {repeats[0]}"
                    if repeats
                    else "foreign-script intrusions after one repair: " + ", ".join(repaired_intrusions)
                    if repaired_intrusions
                    else f"beat grant not honored after one repair: {repaired_failure}"
                    if repaired_failure
                    else "narration still breaks a ban after one repair"
                ),
                1,
                rejected=repaired_result,
                opening=opening_of(draft),
            )
        except NarrationValidationError as exc:
            return await recover(f"authority validator failed: {exc}", last_validation_index, run)
        finally:
            if streaming is not None:
                streaming.cancel()
            if retry_stream is not None:
                retry_stream.cancel()
            for task in eager.values():
                task.cancel()


__all__ = ["AuthorityNarrationPipeline", "AuthorityNarrationResult"]
