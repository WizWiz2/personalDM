import asyncio
import json
import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.engine import AsyncSessionLocal
from app.db.repositories.campaign_repo import CampaignRepository
from app.db.repositories.job_repo import PostTurnJobRepository
from app.db.repositories.proposed_change_repo import ProposedChangeRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import GenerationDecision, Turn
from app.models.proposed_change import ChangeType, ProposalAction
from app.services import campaign_write_barrier
from app.services.actor_turn_authority_guard import speech_spans
from app.services.canon_applier import CanonApplier
from app.services.continuity_checker import ContinuityChecker
from app.services.entity_registrar import EntityRegistrar, EntityRegistrationResult
from app.services.llm_usage_tracker import close_usage_context, set_usage_context
from app.services.memory_scribe import MemoryScribe
from app.services.memory_taxonomy import MemoryTaxonomyService
from app.services.proposal_presence import ProposalPresenceResolver
from app.services.thesis_curator import ThesisCurator
from app.services.truth_engine_shadow import SemanticResidualShadowService
from app.services.truth_engine_writer import SemanticResidualWriterService

logger = logging.getLogger(__name__)

AUTO_COMMIT_CHANGE_TYPES = frozenset(
    {
        ChangeType.FACT,
        ChangeType.EVENT,
        ChangeType.RELATIONSHIP,
        ChangeType.MOVEMENT,
        ChangeType.KNOWLEDGE,
        ChangeType.ITEM_TRANSFER,
        ChangeType.NARRATIVE_DETAIL,
    }
)

TE2_WRITER_OWNED_LEGACY_TYPES = frozenset(
    {
        ChangeType.FACT,
        ChangeType.RELATIONSHIP,
    }
)


def should_run_periodic_job(turn_number: int, interval: int) -> bool:
    interval = max(1, int(interval))
    return turn_number <= 1 or turn_number % interval == 0


class PostTurnProcessor:
    """Run retryable post-turn work independently from narrative generation."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._jobs = PostTurnJobRepository(session)
        self._turns = TurnRepository(session)
        self._campaigns = CampaignRepository(session)
        self._scenes = SceneRepository(session)

    @staticmethod
    def _filter_unstructured_player_claims(assistant, proposals):
        """Keep claim-only conversation text from becoming objective world canon.

        Scribe sees published prose and can occasionally mistake a player's quoted assertion for a
        confirmed result. The planner's durable TurnAuthority is the stronger contract: a
        conversation without an executed world-state action cannot authorize a new objective fact.
        Knowledge proposals and explicit structured mutations remain untouched.
        """
        try:
            raw_snapshot = getattr(assistant, "context_snapshot", "") or "{}"
            snapshot = raw_snapshot if isinstance(raw_snapshot, dict) else json.loads(raw_snapshot)
        except (TypeError, ValueError):
            return proposals
        authority = snapshot.get("turn_authority")
        if not isinstance(authority, dict) or authority.get("resolution") != "conversation":
            return proposals
        sequence = authority.get("action_sequence")
        steps = sequence.get("steps") if isinstance(sequence, dict) else []
        has_structured_world_action = any(
            isinstance(step, dict)
            and (
                step.get("action_type") in {"inventory", "movement", "rest", "wait"}
                or (
                    isinstance(step.get("transition"), dict)
                    and step["transition"].get("transition_type")
                    in {"location_transition", "time_transition"}
                )
            )
            for step in (steps if isinstance(steps, list) else [])
        )
        if has_structured_world_action:
            return proposals
        return [proposal for proposal in proposals if proposal.change_type != ChangeType.FACT]

    async def enqueue(self, campaign_id: UUID, assistant_turn_id: UUID) -> None:
        job_types = list(self._jobs.JOB_TYPES)
        if settings.TE2_SEMANTIC_MODE == "shadow":
            job_types.append("te2_semantic_shadow")
        elif settings.TE2_SEMANTIC_MODE == "writer":
            job_types.append("te2_semantic_writer")
        await self._jobs.enqueue_for_turn(
            campaign_id,
            assistant_turn_id,
            job_types=tuple(job_types),
        )
        await self._session.flush()

    async def process_turn(self, assistant_turn_id: UUID) -> None:
        jobs = await self._jobs.list_for_turn(assistant_turn_id)
        for job in jobs:
            if job.status not in {"pending", "failed"}:
                continue
            try:
                await self.process_job_bounded(job.id)
            except Exception as exc:
                # process_job has already stored a durable failed status and error.
                # A post-turn control-model outage must never turn a saved narrative
                # response into an interactive Python traceback.
                logger.info(
                    "Post-turn job %s deferred after failure: %s",
                    job.id,
                    exc,
                )

    @staticmethod
    def _snapshot_dict(turn) -> dict:
        raw = getattr(turn, "context_snapshot", None)
        if isinstance(raw, dict):
            return raw
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @classmethod
    def _authority_managed(cls, assistant) -> bool:
        snapshot = cls._snapshot_dict(assistant)
        protocol = snapshot.get("interagent_protocol") or {}
        return bool(
            snapshot.get("turn_authority")
            and isinstance(protocol, dict)
            and int(protocol.get("version") or 0) >= 1
        )

    async def _typed_record(self, assistant) -> str:
        """What the turn decided, never what the prose says: the only source of durable facts.

        The one prose span admitted is the beat owner's typed speech claim (cast ID checked against
        the grant): it becomes that speaker's claim, never objective canon."""
        authority = self._snapshot_dict(assistant).get("turn_authority") or {}
        steps = (authority.get("action_sequence") or {}).get("steps") or []
        # Plain lines, not JSON: prose-era guards read every double quote as direct speech.
        lines = [f"Место: {' / '.join(authority.get('target_location_path') or authority.get('source_location_path') or [])}",
                 f"Присутствуют: {', '.join(authority.get('present_character_names') or [])}"]
        lines += [f"Шаг ({step.get('resolution')}): {step.get('observable_outcome') or step.get('public_blocking_reason')}"
                  for step in steps if isinstance(step, dict)]
        speaker = authority.get("beat_owner_name")
        # A typed beat is the owner's decided line: quoted, so it is attributed to that speaker.
        lines += [f"{speaker}: «{beat}»" if speaker else beat for beat in authority.get("character_beats") or []]
        lines += list(authority.get("observable_consequences") or [])
        beat = (await self._session.execute(
            select(GenerationDecision.payload_json).where(
                GenerationDecision.user_turn_id == str(assistant.parent_turn_id),
                GenerationDecision.step == "beat", GenerationDecision.outcome == "honored",
            ).order_by(GenerationDecision.created_at.desc()).limit(1)
        )).scalar()
        beat = json.loads(beat) if beat else {}
        if beat.get("kind") == "speech" and beat.get("cast_id") == authority.get("beat_owner_id"):
            lines.append(f"{beat.get('owner')} сказал: «{beat['evidence']}»")
        return "\n".join(lines)

    @staticmethod
    def _respect_semantic_ownership(proposals):
        """Remove legacy objective writes once TE2 owns those semantic domains."""
        if settings.TE2_SEMANTIC_MODE != "writer":
            return proposals
        return [
            proposal
            for proposal in proposals
            if proposal.change_type not in TE2_WRITER_OWNED_LEGACY_TYPES
        ]

    async def _source_pair_is_active(self, assistant_turn_id: UUID) -> bool:
        """Read turn status from a fresh transaction boundary before durable writes."""
        row = (
            await self._session.execute(
                select(Turn.status, Turn.parent_turn_id).where(Turn.id == str(assistant_turn_id))
            )
        ).one_or_none()
        if not row or row.status != "active" or not row.parent_turn_id:
            return False
        parent_status = (
            await self._session.execute(select(Turn.status).where(Turn.id == row.parent_turn_id))
        ).scalar_one_or_none()
        return parent_status == "active"

    async def _uses_external_proposal_resolution(self, user_turn_id: UUID) -> bool:
        """Detect harnesses that intentionally own proposal acceptance themselves.

        The long-running simulation records a `simulation` marker on its source user
        turns and later resolves proposals explicitly to drive phase evidence. Normal
        gameplay has no such marker and should auto-commit safe memory immediately.
        """
        row = await self._session.get(Turn, str(user_turn_id))
        if not row or not row.context_snapshot:
            return False
        try:
            snapshot = json.loads(row.context_snapshot)
        except (json.JSONDecodeError, TypeError):
            return False
        return isinstance(snapshot, dict) and isinstance(snapshot.get("simulation"), dict)

    async def _auto_commit_proposals(
        self,
        campaign_id: UUID,
        source_turn_id: UUID,
        proposals,
    ) -> tuple[int, int]:
        """Apply deterministic-safe Scribe output to the Truth Engine atomically."""
        repo = ProposedChangeRepository(self._session)
        applier = CanonApplier(self._session)
        applied = 0
        staged = 0
        for proposal in proposals:
            if proposal.status != "proposed":
                staged += 1
                continue
            try:
                change_type = ChangeType(proposal.change_type)
            except ValueError:
                staged += 1
                continue
            if change_type not in AUTO_COMMIT_CHANGE_TYPES:
                staged += 1
                continue
            # A published, sourced world initiative has already created its
            # unique durable Event. A delayed Scribe pass on the same prose must
            # not create another event for that one consequence.
            if change_type == ChangeType.EVENT:
                assistant = await self._session.get(Turn, str(source_turn_id))
                raw_snapshot = getattr(assistant, "context_snapshot", None)
                try:
                    snapshot = json.loads(raw_snapshot) if isinstance(raw_snapshot, str) else raw_snapshot
                except (ValueError, TypeError):
                    snapshot = None
                if isinstance(snapshot, dict) and snapshot.get("approved_world_move"):
                    await repo.resolve(proposal.id, ProposalAction(status="rejected"))
                    staged += 1
                    continue
            # Custody changes belong to executed inventory receipts, never to
            # delayed prose extraction. A Scribe guess about possession may run
            # after several later moves (QA-209 F-14: bead was stolen from PC).
            # Likewise every character position belongs to typed executors: the
            # scene transition (PC and carried participants) and the approved
            # world move (autonomous NPC). Prose is never a movement source
            # (QA-410 A1: "проведи меня" moved the NPC alone).
            if change_type in {ChangeType.ITEM_TRANSFER, ChangeType.MOVEMENT}:
                await repo.resolve(proposal.id, ProposalAction(status="rejected"))
                staged += 1
                continue
            # Defense in depth: writer mode must never accept legacy objective semantic canon,
            # even if a future caller bypasses _respect_semantic_ownership before create_batch().
            if (
                settings.TE2_SEMANTIC_MODE == "writer"
                and change_type in TE2_WRITER_OWNED_LEGACY_TYPES
            ):
                staged += 1
                continue

            await applier.apply(
                campaign_id,
                change_type,
                proposal.payload,
                source_turn_id,
            )
            await repo.resolve(
                proposal.id,
                ProposalAction(status="accepted"),
            )
            applied += 1
        return applied, staged

    async def _finish_without_side_effects(self, job_id: UUID, reason: str) -> None:
        """Make a stale job terminal without letting an undone turn mutate the world."""
        from app.db.tables import PostTurnJob

        row = await self._session.get(PostTurnJob, str(job_id))
        if not row:
            return
        row.status = "completed"
        row.error = reason[:4000]
        row.locked_at = None
        await self._session.commit()

    async def _register_without_locked_inference(
        self, campaign_id: UUID, assistant, *, promotion_only: bool,
    ) -> EntityRegistrationResult:
        """LLM planning outside write lock, deterministic revalidated apply inside.

        A published turn may be undone while the semantic model is running.
        Both source status and the registrar's identity-state fingerprint are
        checked under the barrier before any NPC mutation becomes durable.
        """
        if not assistant.scene_id:
            return EntityRegistrationResult()
        registrar = EntityRegistrar(self._session)
        prepared = await registrar.prepare_from_turn(
            campaign_id=campaign_id,
            scene_id=assistant.scene_id,
            source_turn_id=assistant.id,
            assistant_content=assistant.content,
            promotion_only=promotion_only,
        )
        # The preparation phase is read-only. Release its SQLite transaction
        # before contending for the campaign's short write barrier.
        await self._session.rollback()
        if prepared is None:
            return EntityRegistrationResult()
        async with campaign_write_barrier.for_campaign(campaign_id):
            if not await self._source_pair_is_active(assistant.id):
                return EntityRegistrationResult()
            result = await registrar.register_from_turn(
                campaign_id=campaign_id,
                scene_id=assistant.scene_id,
                source_turn_id=assistant.id,
                assistant_content=assistant.content,
                promotion_only=promotion_only,
                prepared=prepared,
            )
            await self._session.commit()
        return result

    async def process_job_bounded(
        self,
        job_id: UUID,
        *,
        already_claimed: bool = False,
    ) -> None:
        """A hung provider must never leave a job permanently in running.

        The inner process_job responds to cancellation with a rollback and a
        retryable status. A wall-clock timeout then records a terminal failure
        so resume/health checks can distinguish it from healthy slow work.
        """
        budget = max(0.01, float(settings.POST_TURN_JOB_TIMEOUT_SECONDS))
        try:
            await asyncio.wait_for(
                self.process_job(job_id, already_claimed=already_claimed),
                timeout=budget,
            )
        except TimeoutError as exc:
            await self._session.rollback()
            await self._jobs.finish(
                job_id,
                error=f"Post-turn job timed out after {budget:g} seconds",
            )
            await self._session.commit()
            raise RuntimeError(f"Post-turn job {job_id} timed out") from exc

    async def process_job(
        self,
        job_id: UUID,
        *,
        already_claimed: bool = False,
    ) -> None:
        from app.db.tables import PostTurnJob

        usage_context_token = None

        row = await self._session.get(PostTurnJob, str(job_id))
        if not row:
            raise ValueError(f"Post-turn job {job_id} not found")
        await self._session.refresh(row)
        if row.status == "completed":
            return
        if already_claimed:
            if row.status != "running":
                return
        else:
            if row.status == "running":
                return
            if row.status not in {"pending", "failed"}:
                return
            row.status = "running"
            row.attempts += 1
            row.locked_at = datetime.now(UTC).replace(tzinfo=None)
            row.error = None
            await self._session.commit()

        try:
            assistant = await self._turns.get_by_id(UUID(row.assistant_turn_id))
            if not assistant or assistant.role != "assistant":
                raise ValueError("Assistant turn linked to job is missing")
            if assistant.status != "active":
                await self._finish_without_side_effects(
                    job_id,
                    f"skipped: assistant turn status is {assistant.status}",
                )
                return
            if not assistant.parent_turn_id:
                raise ValueError("Assistant turn has no parent user turn")
            user_turn = await self._turns.get_by_id(assistant.parent_turn_id)
            if not user_turn:
                raise ValueError("Parent user turn is missing")
            if user_turn.status != "active":
                await self._finish_without_side_effects(
                    job_id,
                    f"skipped: parent user turn status is {user_turn.status}",
                )
                return

            # Keep immutable IDs outside ORM rows: rollback after read-only
            # profile inference expires mapped attributes in async sessions.
            assistant_turn_id = assistant.id
            campaign_id = UUID(row.campaign_id)
            usage_context_token = set_usage_context(
                campaign_id=campaign_id,
                user_turn_id=user_turn.id,
                assistant_turn_id=assistant.id,
                bind=self._session.bind,
            )
            if row.job_type == "thesis_curator":
                if assistant.scene_id:
                    scene_turn = await self._turns.assistant_turn_number_in_scene(assistant.id)
                    if should_run_periodic_job(
                        scene_turn,
                        settings.CURATOR_INTERVAL_TURNS,
                    ):
                        await ThesisCurator(self._session).curate_after_turn(
                            campaign_id=campaign_id,
                            scene_id=assistant.scene_id,
                            source_turn_id=assistant.id,
                            user_content=user_turn.content,
                            assistant_content=assistant.content,
                            serialize_writes=True,
                        )
            elif row.job_type == "memory_scribe":
                proposal_repo = ProposedChangeRepository(self._session)
                existing = await proposal_repo.get_for_turn(assistant.id)
                # Publication already persisted exact response claims. They do not mean that
                # background extraction of other scene evidence has completed.
                existing = [
                    p for p in existing
                    if p.payload.get("_canon", {}).get("owner") != "turn_response"
                ]
                campaign = await self._campaigns.get_by_id(campaign_id)
                # Authority turns: facts, people and places come from the typed outcome only.
                # Anything the prose adds is decoration: not recorded, no ID, not a fact.
                # acting_character_id is the answering NPC on ordinary turns too; only an explicit
                # actor turn (/talk) publishes that NPC's own words as the prose itself.
                managed = self._authority_managed(assistant) and (
                    self._snapshot_dict(assistant).get("turn_authority") or {}
                ).get("scene_disposition") != "actor_turn"
                record = await self._typed_record(assistant) if managed else assistant.content
                if assistant.parent_turn_id:
                    from app.services.location_profile_guard import (
                        apply_location_profile_updates,
                        enrich_new_location_profiles,
                    )

                    # LLM profile generation is outside the write barrier.
                    # Its short revalidated UPDATE is inside, never holding a
                    # SQLite write transaction during another model call.
                    pending_profiles = await enrich_new_location_profiles(
                        self._session,
                        campaign_id=campaign_id,
                        trigger_turn_id=UUID(str(assistant.parent_turn_id)),
                        assistant_content=record,
                        prepare_only=True,
                    )
                    await self._session.rollback()
                    if pending_profiles:
                        async with campaign_write_barrier.for_campaign(campaign_id):
                            if not await self._source_pair_is_active(assistant.id):
                                await self._finish_without_side_effects(
                                    job_id, "skipped: turn was undone during profile preparation",
                                )
                                return
                            await apply_location_profile_updates(
                                self._session, pending_profiles,
                            )
                            await self._session.commit()
                else:
                    # Release any read snapshot before long model inference.
                    await self._session.rollback()
                if not existing:
                    # TurnAuthority owns first-time NPC introductions and the materializer
                    # commits them before this job exists.  The registrar is still useful
                    # as a second, promotion-only semantic verifier: the authority plan
                    # may conservatively omit the identity-reveal bit even when the
                    # narrator's published text contains an explicit self-identification.
                    # In promotion-only mode it cannot create a duplicate entity, so this
                    # pass is safe on every authority-managed turn and keeps the boundary
                    # between planning and durable identity state robust.
                    if managed:
                        # Typed outcome owns identities (npc_introductions, response_revealed_name).
                        registration = EntityRegistrationResult()
                    else:
                        registration = await self._register_without_locked_inference(
                            campaign_id, assistant, promotion_only=False,
                        )
                        assistant = await self._turns.get_by_id(assistant_turn_id)
                        if not assistant or assistant.status != "active":
                            await self._finish_without_side_effects(
                                job_id,
                                "skipped: turn was undone during entity registration",
                            )
                            return

                    from app.services.truth_engine_turn_context import SemanticTurnContextReader

                    receipts = await SemanticTurnContextReader(self._session).structured_receipts(
                        user_turn.id
                    )
                    scribe = MemoryScribe(self._session, structured_receipts=receipts)
                    if managed:
                        proposals = await scribe.extract_proposals(
                            campaign_id=campaign_id,
                            scene_id=assistant.scene_id,
                            user_content=user_turn.content,
                            assistant_content=record,
                            player_character_id=campaign.player_character_id if campaign else None,
                        )
                    elif (
                        assistant.acting_character_id is not None
                        and campaign is not None
                        and campaign.player_character_id is not None
                    ):
                        # Explicit epistemic branch: words spoken by a selected NPC create only
                        # sourced character claims. Generic Scribe reads the narration with the
                        # speech cut out, so a claim can never become objective canon while the
                        # clues, objects and acts the narration shows are still recorded.
                        narration = assistant.content
                        for span in speech_spans(narration):
                            narration = narration.replace(span, "…")
                        observed = [
                            proposal for proposal in await scribe.extract_proposals(
                                campaign_id=campaign_id,
                                scene_id=assistant.scene_id,
                                user_content=user_turn.content,
                                assistant_content=narration,
                                player_character_id=campaign.player_character_id,
                            )
                            if proposal.change_type != ChangeType.KNOWLEDGE
                        ]
                        from app.services.actor_memory_observability_guard import (
                            extract_actor_segment_proposals_with_audit,
                        )

                        proposals = observed + await extract_actor_segment_proposals_with_audit(
                            scribe,
                            campaign_id=campaign_id,
                            assistant_content=assistant.content,
                            acting_character_id=assistant.acting_character_id,
                            player_character_id=campaign.player_character_id,
                            present_cast_ids=(await SceneRepository(self._session).get_participants(
                                UUID(str(assistant.scene_id))) if assistant.scene_id else []),
                        )
                        audit = dict(getattr(scribe, "last_audit", {}) or {})
                        audit.update(
                            {
                                "actor_knowledge_mode": "indexed_segments",
                                "actor_generic_scribe_skipped": False,
                                "actor_evidence_knowledge_created": len(proposals) - len(observed),
                            }
                        )
                        scribe.last_audit = audit
                    else:
                        proposals = await scribe.extract_proposals(
                            campaign_id=campaign_id,
                            scene_id=assistant.scene_id,
                            user_content=user_turn.content,
                            assistant_content=assistant.content,
                            acting_character_id=assistant.acting_character_id,
                            player_character_id=(
                                campaign.player_character_id if campaign else None
                            ),
                        )
                    proposals = [
                        proposal
                        for proposal in proposals
                        if proposal.change_type != ChangeType.SCENE_THESIS
                    ]
                    proposals = self._filter_unstructured_player_claims(
                        assistant,
                        proposals,
                    )
                    from app.services.player_introduction_memory import introduction_knowledge

                    proposals.extend(await introduction_knowledge(
                        self._session, campaign_id, assistant, user_turn, self._snapshot_dict(assistant),
                    ))
                    taxonomy = MemoryTaxonomyService(self._session)
                    proposals = await taxonomy.classify_batch(
                        campaign_id,
                        assistant.scene_id,
                        proposals,
                    )
                    texture = [] if managed else await taxonomy.extract_narrative_details(
                        campaign_id,
                        assistant.scene_id,
                        assistant.content,
                    )
                    existing_detail_texts = {
                        str(proposal.payload.get("text") or "").casefold().strip()
                        for proposal in proposals
                        if proposal.change_type == ChangeType.NARRATIVE_DETAIL
                    }
                    proposals.extend(
                        proposal
                        for proposal in texture
                        if str(proposal.payload.get("text") or "").casefold().strip()
                        not in existing_detail_texts
                    )
                    proposals.extend(registration.gap_proposals(assistant.scene_id))
                    proposals = await ProposalPresenceResolver(self._session).enrich(
                        campaign_id,
                        assistant.scene_id,
                        proposals,
                    )
                    # Writer cutover is domain ownership, not just read preference. Once TE2 owns
                    # objective fluents/relations, legacy FACT/RELATIONSHIP proposals are removed
                    # before validation/persistence so they cannot later be accepted or replayed.
                    proposals = self._respect_semantic_ownership(proposals)
                    from app.services.item_fact_guard import guard_item_facts

                    proposals = await guard_item_facts(
                        self._session, campaign_id, proposals,
                        router=getattr(scribe, "_model_router", None),
                    )
                    checker = ContinuityChecker(self._session)
                    for proposal in proposals:
                        valid, warning = await checker.validate_change(
                            campaign_id,
                            proposal,
                            scene_id=assistant.scene_id,
                        )
                        if not valid:
                            proposal.payload["_validation_error"] = (
                                warning or "Proposal failed deterministic validation"
                            )

                    # Scribe/taxonomy are read-only up to this point. End their read
                    # transaction, then re-read turn status so an /undo that completed
                    # while the models were working wins before any durable proposal/canon
                    # write begins. Once create_batch obtains SQLite's write transaction,
                    # a later undo will run after it and ActiveCanonReplay will compensate.
                    await self._session.rollback()
                    if not await self._source_pair_is_active(assistant.id):
                        await self._finish_without_side_effects(
                            job_id,
                            "skipped: turn was undone while memory agents were running",
                        )
                        return

                    if proposals:
                        # MOVEMENT/presence proposals below mutate exactly the rows the
                        # in-flight turn fingerprints between capture and publication.
                        # Queue them behind the campaign write barrier; extraction already
                        # finished read-only above, so a turn never waits on memory models.
                        async with campaign_write_barrier.for_campaign(campaign_id):
                            # Waiting may span a foreground commit. Discard the old SQLite
                            # read snapshot before upgrading to a write transaction.
                            await self._session.rollback()
                            # A turn may be undone between read-only inference and
                            # acquiring the barrier. Revalidate while holding it.
                            if not await self._source_pair_is_active(assistant.id):
                                await self._finish_without_side_effects(
                                    job_id,
                                    "skipped: turn was undone before memory apply",
                                )
                                return
                            created = await proposal_repo.create_batch(
                                assistant.id,
                                proposals,
                            )
                            if await self._uses_external_proposal_resolution(user_turn.id):
                                applied_count = 0
                                staged_count = len(created)
                            else:
                                applied_count, staged_count = await self._auto_commit_proposals(
                                    campaign_id,
                                    assistant.id,
                                    created,
                                )
                            await self._session.commit()
                        logger.debug(
                            "Memory Scribe turn %s: extracted=%d auto_committed=%d staged=%d",
                            assistant.id,
                            len(created),
                            applied_count,
                            staged_count,
                        )
                    else:
                        logger.debug(
                            "Memory Scribe turn %s: extracted=0 auto_committed=0 staged=0",
                            assistant.id,
                        )
            elif row.job_type == "te2_semantic_shadow":
                if settings.TE2_SEMANTIC_MODE == "shadow":
                    await SemanticResidualShadowService(self._session).capture(assistant.id)
            elif row.job_type == "te2_semantic_writer":
                if settings.TE2_SEMANTIC_MODE == "writer":
                    await SemanticResidualWriterService(self._session).write(assistant.id)
            else:
                raise ValueError(f"Unknown post-turn job type: {row.job_type}")

            # Receipt-derived canon is part of the job, not work after its terminal status.
            # Consumers may read the world immediately once they observe completion.
            row = await self._session.get(PostTurnJob, str(job_id))
            if row.job_type == "memory_scribe" and self._authority_managed(assistant):
                from app.services.post_turn_structured_receipt_guard import (
                    _ensure_relationship_receipts,
                )

                await _ensure_relationship_receipts(self, campaign_id, assistant, user_turn)
                from app.services.fact_shadow import capture_fact_shadow

                # K1.5: record how the prose pipeline and the typed outcome diverged on this turn.
                await capture_fact_shadow(self._session, campaign_id, assistant.id)
                row = await self._session.get(PostTurnJob, str(job_id))
            row.status = "completed"
            row.error = None
            row.locked_at = None
            await self._session.commit()
        except asyncio.CancelledError:
            # An interrupted CLI/server must leave work immediately retryable, not locked
            # for the stale-worker timeout. The job and its input are already durable.
            await self._session.rollback()
            row = await self._session.get(PostTurnJob, str(job_id))
            if row:
                row.status = "pending"
                row.error = "Deferred after worker cancellation"
                row.locked_at = None
                await self._session.commit()
            raise
        except Exception as exc:
            await self._session.rollback()
            row = await self._session.get(PostTurnJob, str(job_id))
            if row:
                row.status = "failed"
                row.error = str(exc)[:4000]
                row.locked_at = None
                await self._session.commit()
            raise
        finally:
            if usage_context_token is not None:
                await close_usage_context(usage_context_token)


class PostTurnWorker:
    """SQLite-backed worker with independent durable recovery and bounded retries."""

    def __init__(self, poll_interval: float = 0.75):
        self.poll_interval = poll_interval
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def _recover_loop(self) -> None:
        # Independent of the work coroutine: a hung or cancelled inline request
        # must not prevent stale running rows from being discovered.
        while not self._stop.is_set():
            next_poll = 15.0
            try:
                async with AsyncSessionLocal() as session:
                    repo = PostTurnJobRepository(session)
                    recovered = await repo.recover_stale(
                        stale_after_seconds=max(
                            60, int(settings.POST_TURN_JOB_TIMEOUT_SECONDS) + 60,
                        ),
                    )
                    # F-41: commit reclaimed running jobs immediately.
                    # If retrying an unrelated failed job encounters a SQLite
                    # lock, those stale jobs must still become pending.
                    await session.commit()
                    retried = await repo.requeue_failed()
                    await session.commit()
                    if recovered or retried:
                        logger.warning(
                            "Post-turn recovery: %d stale, %d failed requeued",
                            recovered, retried,
                        )
            except OperationalError as exc:
                # F-41: WAL write-locks are transient. Keep the independent
                # reclaimer alive and retry promptly rather than leaving
                # orphaned running jobs untouched for another long interval.
                logger.warning("Post-turn recovery hit SQLite contention: %s", exc)
                next_poll = 2.0
            except Exception:
                logger.exception("Post-turn durable recovery sweep failed")
                next_poll = 5.0
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=next_poll)
            except TimeoutError:
                pass

    async def run(self) -> None:
        # F-41: a transient lock during the initial reclaim must not prevent
        # the independent periodic recovery task from starting at all.
        try:
            async with AsyncSessionLocal() as session:
                await PostTurnJobRepository(session).recover_stale(
                    stale_after_seconds=max(
                        900, int(settings.POST_TURN_JOB_TIMEOUT_SECONDS) + 60,
                    ),
                )
                await session.commit()
        except OperationalError:
            logger.exception(
                "Post-turn startup recovery failed; periodic recovery remains active"
            )

        recovery_task = asyncio.create_task(
            self._recover_loop(), name="post-turn-db-recovery"
        )
        try:
            while not self._stop.is_set():
                processed = False
                try:
                    async with AsyncSessionLocal() as session:
                        repo = PostTurnJobRepository(session)
                        job = await repo.claim_next()
                        if job:
                            await session.commit()
                            processed = True
                            await PostTurnProcessor(session).process_job_bounded(
                                job.id,
                                already_claimed=True,
                            )
                except Exception as exc:
                    logger.debug("Post-turn worker job failed: %s", exc, exc_info=True)
                if not processed:
                    try:
                        await asyncio.wait_for(
                            self._stop.wait(),
                            timeout=self.poll_interval,
                        )
                    except TimeoutError:
                        pass
        finally:
            recovery_task.cancel()
            await asyncio.gather(recovery_task, return_exceptions=True)
