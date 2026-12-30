from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.action_sequence_table import ActionSequence, ActionStep
from app.db.scene_transition_table import SceneTransition
from app.db.tables import Campaign
from app.db.truth_engine_table import FluentAssertion, SemanticType
from app.models.truth_engine import (
    CanonicalEventCreate,
    TruthEffectType,
    TruthEventEffectCreate,
    TruthEventEvidenceCreate,
)
from app.services.truth_engine import WorldReducer


CORE_ENTITY_LOCATION = "core.entity.location"
CORE_ITEM_POSITION = "core.item.position"


class StructuredReceiptEventCompiler:
    """Compile authoritative executor receipts into canonical TE2 events.

    This compiler never interprets prose. It only consumes IDs and machine states already resolved
    by the structured executors. Core system keys are protocol slots, not lexical dictionaries.
    """

    def __init__(self, session: AsyncSession):
        self._session = session
        self._reducer = WorldReducer(session)

    async def compile_applied_transition(self, transition_id: UUID) -> list[UUID]:
        transition = await self._session.get(SceneTransition, str(transition_id))
        if transition is None:
            raise LookupError(f"scene transition not found: {transition_id}")
        if transition.status != "applied":
            raise ValueError("only applied transitions may enter the canonical event log")

        if transition.detector == "compound_action_executor":
            return await self._compile_sequence(transition)

        # Child transitions have a bridge but their only receipt is the ordered
        # action step. Publishing here would precede the sequence baseline and
        # create a second, unowned event that survives undo.
        if transition.trigger_turn_id is None and await self._session.scalar(
            select(ActionStep.id).where(ActionStep.transition_id == transition.id).limit(1)
        ):
            return []

        await self._seed_transition_baseline(transition)
        event = await self._transition_event(transition)
        result = await self._reducer.append_and_reduce(UUID(transition.campaign_id), event)
        return [result.event_id]

    async def _compile_sequence(self, parent: SceneTransition) -> list[UUID]:
        if not parent.trigger_turn_id:
            raise ValueError("compound action transition has no trigger turn")
        sequence = (
            await self._session.execute(
                select(ActionSequence).where(
                    ActionSequence.campaign_id == parent.campaign_id,
                    ActionSequence.trigger_turn_id == parent.trigger_turn_id,
                )
            )
        ).scalar_one_or_none()
        if sequence is None or sequence.status != "applied":
            raise ValueError("compound action sequence is not applied")

        steps = list(
            (
                await self._session.execute(
                    select(ActionStep)
                    .where(ActionStep.sequence_id == sequence.id)
                    .order_by(ActionStep.step_index, ActionStep.id)
                )
            ).scalars().all()
        )
        await self._seed_sequence_baselines(sequence, steps)

        event_ids: list[UUID] = []
        for step in steps:
            if step.status == "skipped":
                continue
            if step.status != "blocked" and not step.transition_id and not step.item_operation:
                # No typed effect: the step text is the planner's restatement of the attempt,
                # not published canon. The published narration is the scribe's evidence.
                continue
            event = await self._step_event(sequence, step)
            result = await self._reducer.append_and_reduce(UUID(sequence.campaign_id), event)
            event_ids.append(result.event_id)
        return event_ids

    async def _seed_transition_baseline(self, transition: SceneTransition) -> None:
        if transition.transition_type != "location_transition" or not transition.source_location_id:
            return
        campaign_id = UUID(transition.campaign_id)
        player_id = await self._player_id(campaign_id)
        if player_id is None:
            raise ValueError("location transition has no campaign player entity")
        location_type = await self._location_type(campaign_id)
        await self._ensure_baseline(
            campaign_id,
            semantic_type_id=location_type,
            subject_entity_id=player_id,
            value={"entity_id": transition.source_location_id},
            event_key=f"baseline:entity_location:{player_id}",
            description="Исходное местонахождение персонажа установлено по сохранённому состоянию мира.",
            participant_ids=[player_id],
            location_id=UUID(transition.source_location_id),
        )

    async def _seed_sequence_baselines(
        self,
        sequence: ActionSequence,
        steps: list[ActionStep],
    ) -> None:
        campaign_id = UUID(sequence.campaign_id)
        player_id = await self._player_id(campaign_id)
        location_type: UUID | None = None
        item_type: UUID | None = None
        seeded_items: set[UUID] = set()
        player_seeded = False

        for step in steps:
            if step.status == "skipped":
                continue
            transition = (
                await self._session.get(SceneTransition, step.transition_id)
                if step.transition_id
                else None
            )
            if (
                not player_seeded
                and transition is not None
                and transition.transition_type == "location_transition"
                and transition.source_location_id
            ):
                if player_id is None:
                    raise ValueError("movement step has no campaign player entity")
                location_type = location_type or await self._location_type(campaign_id)
                await self._ensure_baseline(
                    campaign_id,
                    semantic_type_id=location_type,
                    subject_entity_id=player_id,
                    value={"entity_id": transition.source_location_id},
                    event_key=f"baseline:entity_location:{player_id}",
                    description="Исходное местонахождение персонажа установлено по сохранённому состоянию мира.",
                    participant_ids=[player_id],
                    location_id=UUID(transition.source_location_id),
                )
                player_seeded = True

            if step.item_id and step.item_operation:
                item_id = UUID(step.item_id)
                if item_id in seeded_items:
                    continue
                item_type = item_type or await self._item_position_type(campaign_id)
                if step.item_previous_owner_id:
                    previous_value = {
                        "mode": "owned",
                        "entity_id": step.item_previous_owner_id,
                    }
                elif step.item_previous_location_id:
                    previous_value = {
                        "mode": "located",
                        "entity_id": step.item_previous_location_id,
                    }
                else:
                    previous_value = {"mode": "unpositioned"}
                participants = [item_id]
                if step.item_previous_owner_id:
                    participants.append(UUID(step.item_previous_owner_id))
                await self._ensure_baseline(
                    campaign_id,
                    semantic_type_id=item_type,
                    subject_entity_id=item_id,
                    value=previous_value,
                    event_key=f"baseline:item_position:{item_id}",
                    description="Исходное положение предмета установлено по сохранённому состоянию мира.",
                    participant_ids=participants,
                    location_id=(
                        UUID(step.item_previous_location_id)
                        if step.item_previous_location_id
                        else None
                    ),
                )
                seeded_items.add(item_id)

    async def _transition_event(self, transition: SceneTransition) -> CanonicalEventCreate:
        campaign_id = UUID(transition.campaign_id)
        player_id = await self._player_id(campaign_id)
        effects: list[TruthEventEffectCreate] = []
        if transition.transition_type == "location_transition" and transition.target_location_id:
            if player_id is None:
                raise ValueError("location transition has no campaign player entity")
            semantic_type_id = await self._location_type(campaign_id)
            effects.append(
                self._set_fluent_effect(
                    player_id,
                    semantic_type_id,
                    {"entity_id": transition.target_location_id},
                )
            )

        participants = [player_id] if player_id else []
        return CanonicalEventCreate(
            event_key=f"scene_transition:{transition.id}",
            event_type=self._transition_event_type(transition.transition_type),
            description=transition.reason or "Переход выполнен.",
            source_kind="executor_receipt",
            source_turn_id=(UUID(transition.trigger_turn_id) if transition.trigger_turn_id else None),
            world_time=transition.time_after,
            location_id=(UUID(transition.target_location_id) if transition.target_location_id else None),
            participant_ids=participants,
            payload={
                "transition_id": transition.id,
                "transition_type": transition.transition_type,
                "source_scene_id": transition.source_scene_id,
                "target_scene_id": transition.target_scene_id,
                "source_location_id": transition.source_location_id,
                "target_location_id": transition.target_location_id,
                "elapsed_time": transition.elapsed_time,
                "time_after": transition.time_after,
            },
            effects=effects,
            evidence=[
                TruthEventEvidenceCreate(
                    evidence_type="structured_receipt",
                    source_ref=f"scene_transition:{transition.id}",
                    source_turn_id=(
                        UUID(transition.trigger_turn_id) if transition.trigger_turn_id else None
                    ),
                )
            ],
        )

    async def _step_event(
        self,
        sequence: ActionSequence,
        step: ActionStep,
    ) -> CanonicalEventCreate:
        campaign_id = UUID(sequence.campaign_id)
        player_id = await self._player_id(campaign_id)
        transition = (
            await self._session.get(SceneTransition, step.transition_id)
            if step.transition_id
            else None
        )
        effects: list[TruthEventEffectCreate] = []

        if (
            step.status == "completed"
            and transition is not None
            and transition.transition_type == "location_transition"
            and transition.target_location_id
        ):
            if player_id is None:
                raise ValueError("movement step has no campaign player entity")
            effects.append(
                self._set_fluent_effect(
                    player_id,
                    await self._location_type(campaign_id),
                    {"entity_id": transition.target_location_id},
                )
            )

        item_id = UUID(step.item_id) if step.item_id else None
        if step.status == "completed" and item_id is not None and step.item_operation:
            if step.item_result_owner_id:
                value = {"mode": "owned", "entity_id": step.item_result_owner_id}
            elif step.item_result_location_id:
                value = {"mode": "located", "entity_id": step.item_result_location_id}
            else:
                value = {"mode": "unpositioned"}
            effects.append(
                self._set_fluent_effect(
                    item_id,
                    await self._item_position_type(campaign_id),
                    value,
                )
            )

        # An autonomous dispatch belongs to the recorded keeper, if any.
        # A player turn can advance the clock without the hero handling the item.
        actor_id = player_id
        if step.item_operation == "dispatch":
            actor_id = UUID(step.item_previous_owner_id) if step.item_previous_owner_id else None
        participants: list[UUID] = []
        for participant in (
            actor_id,
            item_id,
            UUID(step.item_result_owner_id) if step.item_result_owner_id else None,
        ):
            if participant is not None and participant not in participants:
                participants.append(participant)

        location_id = None
        if transition is not None and transition.target_location_id:
            location_id = UUID(transition.target_location_id)
        elif step.item_result_location_id:
            location_id = UUID(step.item_result_location_id)

        return CanonicalEventCreate(
            event_key=f"action_sequence:{sequence.id}:step:{step.step_index}",
            event_type=self._step_event_type(step, transition),
            description=self._observed_step_outcome(step),
            source_kind="executor_receipt",
            source_turn_id=UUID(sequence.trigger_turn_id),
            world_time=(transition.time_after if transition is not None else None),
            location_id=location_id,
            participant_ids=participants,
            payload={
                "sequence_id": sequence.id,
                "step_id": step.id,
                "step_index": step.step_index,
                "status": step.status,
                "action_type": step.action_type,
                "resolution": step.resolution,
                "transition_id": step.transition_id,
                "source_scene_id": step.source_scene_id,
                "target_scene_id": step.target_scene_id,
                "item_id": step.item_id,
                "item_operation": step.item_operation,
                "item_previous_owner_id": step.item_previous_owner_id,
                "item_previous_location_id": step.item_previous_location_id,
                "item_result_owner_id": step.item_result_owner_id,
                "item_result_location_id": step.item_result_location_id,
                "blocking_reason": step.blocking_reason,
            },
            effects=effects,
            evidence=[
                TruthEventEvidenceCreate(
                    evidence_type="structured_receipt",
                    source_ref=f"action_step:{step.id}",
                    source_turn_id=UUID(sequence.trigger_turn_id),
                    content=self._observed_step_outcome(step),
                )
            ],
        )

    @staticmethod
    def _observed_step_outcome(step: ActionStep) -> str:
        # A planned successful outcome is not evidence when execution blocked that step.
        # All downstream semantic readers must see the execution verdict, not the stale plan.
        if step.status != "completed":
            # Internal executor errors belong in diagnostics, not public canon.
            localized = {
                "blocked": "Действие заблокировано.",
                "skipped": "Действие пропущено.",
                "undone": "Действие отменено.",
            }
            public_reason = (getattr(step, "public_blocking_reason", None) or "").strip()
            if public_reason:
                return f"{step.status.upper()}: {public_reason}"
            reason = (getattr(step, "blocking_reason", None) or "").strip()
            internal_prefixes = (
                "cannot reposition item", "cannot place an item",
                "cannot give an item", "recipient must be physically present",
                "inventory step ", "inventory recipient ",
                "item is not physically present",
            )
            if reason and not reason.casefold().startswith(internal_prefixes):
                return f"{step.status.upper()}: {reason}"
            return f"{step.status.upper()}: {localized.get(step.status, 'Действие не выполнено.')}"
        return step.observable_outcome or step.intent or "Действие выполнено."

    async def _ensure_baseline(
        self,
        campaign_id: UUID,
        *,
        semantic_type_id: UUID,
        subject_entity_id: UUID,
        value: dict,
        event_key: str,
        description: str,
        participant_ids: list[UUID],
        location_id: UUID | None,
    ) -> None:
        current = (
            await self._session.execute(
                select(FluentAssertion.id).where(
                    FluentAssertion.campaign_id == str(campaign_id),
                    FluentAssertion.subject_entity_id == str(subject_entity_id),
                    FluentAssertion.semantic_type_id == str(semantic_type_id),
                    FluentAssertion.is_current.is_(True),
                )
            )
        ).scalar_one_or_none()
        if current is not None:
            return
        await self._reducer.append_and_reduce(
            campaign_id,
            CanonicalEventCreate(
                event_key=event_key,
                event_type="state_baseline",
                description=description,
                source_kind="legacy_baseline",
                location_id=location_id,
                participant_ids=participant_ids,
                payload={"semantic_type_id": str(semantic_type_id)},
                effects=[
                    self._set_fluent_effect(
                        subject_entity_id,
                        semantic_type_id,
                        value,
                        authority="legacy_baseline",
                    )
                ],
                evidence=[
                    TruthEventEvidenceCreate(
                        evidence_type="structured_previous_state",
                        source_ref=event_key,
                    )
                ],
            ),
        )

    async def _location_type(self, campaign_id: UUID) -> UUID:
        return await self._ensure_core_fluent(
            campaign_id,
            system_key=CORE_ENTITY_LOCATION,
            label="Entity location",
            description="Current physical location entity for an entity.",
            value_schema={"type": "entity_ref"},
        )

    async def _item_position_type(self, campaign_id: UUID) -> UUID:
        return await self._ensure_core_fluent(
            campaign_id,
            system_key=CORE_ITEM_POSITION,
            label="Item position",
            description="Current owner or physical location of an item.",
            value_schema={
                "oneOf": [
                    {"mode": "owned", "entity_id": "entity_ref"},
                    {"mode": "located", "entity_id": "entity_ref"},
                    {"mode": "unpositioned"},
                ]
            },
        )

    async def _player_id(self, campaign_id: UUID) -> UUID | None:
        campaign = await self._session.get(Campaign, str(campaign_id))
        if campaign is None or not campaign.player_character_id:
            return None
        return UUID(campaign.player_character_id)

    async def _ensure_core_fluent(
        self,
        campaign_id: UUID,
        *,
        system_key: str,
        label: str,
        description: str,
        value_schema: dict,
    ) -> UUID:
        row = (
            await self._session.execute(
                select(SemanticType).where(
                    SemanticType.campaign_id == str(campaign_id),
                    SemanticType.system_key == system_key,
                )
            )
        ).scalar_one_or_none()
        if row is not None:
            if row.kind != "fluent" or row.cardinality != "single":
                raise ValueError(f"core semantic slot has incompatible schema: {system_key}")
            return UUID(row.id)

        row = SemanticType(
            campaign_id=str(campaign_id),
            system_key=system_key,
            kind="fluent",
            canonical_label=label,
            description=description,
            cardinality="single",
            value_schema_json=json.dumps(
                value_schema,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            created_by_event_id=None,
        )
        self._session.add(row)
        await self._session.flush()
        return UUID(row.id)

    @staticmethod
    def _set_fluent_effect(
        subject_entity_id: UUID,
        semantic_type_id: UUID,
        value: dict,
        *,
        authority: str = "executor_receipt",
    ) -> TruthEventEffectCreate:
        return TruthEventEffectCreate(
            effect_type=TruthEffectType.SET_FLUENT,
            payload={
                "subject_entity_id": str(subject_entity_id),
                "semantic_type_id": str(semantic_type_id),
                "value": value,
                "authority": authority,
            },
        )

    @staticmethod
    def _transition_event_type(transition_type: str) -> str:
        if transition_type == "location_transition":
            return "movement"
        if transition_type == "time_transition":
            return "time_advance"
        return "scene_transition"

    @staticmethod
    def _step_event_type(step: ActionStep, transition: SceneTransition | None) -> str:
        if step.status == "blocked":
            return "action_blocked"
        if transition is not None:
            if transition.transition_type == "location_transition":
                return "movement"
            if transition.transition_type == "time_transition":
                return "time_advance"
        if step.item_operation:
            return "item_transfer"
        return "structured_action"


__all__ = [
    "CORE_ENTITY_LOCATION",
    "CORE_ITEM_POSITION",
    "StructuredReceiptEventCompiler",
]
