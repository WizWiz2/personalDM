from __future__ import annotations

from datetime import datetime
from typing import ClassVar, Literal
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.action_sequence_table import ActionSequence, ActionStep
from app.db.repositories.scene_repo import SceneRepository
from app.db.scene_location_table import SceneLocationLink
from app.db.scene_transition_table import SceneTransition
from app.db.tables import (
    Campaign,
    Character,
    Entity,
    Item,
    ItemContentDisclosure,
    ItemCreationEffect,
    ItemPropertyEffect,
    Scene,
)
from app.models.action_sequence import ActionSequenceExecution, ExecutedActionStep
from app.models.item_state import ItemContentRevelation, ItemPropertyChange
from app.services.action_item_creation import (
    UnitSourceError, check_unit_sources, create_step_items, merge_units, undo_step_items, unmerge_units,
)
from app.services.initial_world_state import InitialWorldStateService
from app.services.item_content_authority import is_registered_record, revealed_item_contents
from app.services.scene_bridge_service import SceneBridgeService
from app.services.scene_lifecycle import SceneLifecycleService
from app.services.scene_transition_executor import (
    SceneTransitionExecutor,
    _destination_profile,
    release_transition_target,
)
from app.services.turn_planner import ActionSequencePlan, ActionStepPlan


class DispatchStep(ActionStepPlan):
    """Internal only. Planners cannot select dispatch as a player inventory verb."""
    inventory_operation: Literal["dispatch"] = "dispatch"
    origin_id: UUID
    keeper_id: UUID | None = None


class InventoryExecutionError(RuntimeError):
    """A deterministic typed inventory operation could not be applied safely."""

    REASONS: ClassVar[dict[str, str]] = {
        "Inventory step is missing its typed item operation": "Не указан предмет или действие с ним.",
        "Inventory step references an item outside the campaign": "Предмет не относится к этой кампании.",
        "Inventory step has no player character": "Не определён персонаж игрока.",
        "Player character already holds this item": "Этот предмет уже находится у героя.",
        "Item is held by a character; taking it requires a handoff": "Предмет находится у другого персонажа; нужна передача.",
        "Item is not physically present in the current scene": "Предмет находится в другом месте и сейчас недоступен.",
        "Reposition requires exact new placement": "Нужно уточнить новое положение предмета.",
        "Cannot reposition item outside current location": "Нельзя переложить предмет, недоступный в текущем месте.",
        "Cannot place an item the player does not hold": "Герой не держит этот предмет и не может его выложить.",
        "Cannot place an item in a scene without a location": "Не определено место, куда можно положить предмет.",
        "Inventory giver must be a character in the campaign": "Передающий персонаж не определён в кампании.",
        "Inventory giver must be another character physically present": "Для передачи другой персонаж должен находиться рядом.",
        "Item is not owned by the claimed inventory giver": "Указанный передающий персонаж не владеет предметом.",
        "Cannot give an item the player does not hold": "Герой не владеет предметом и не может его передать.",
        "Inventory recipient must be a character in the campaign": "Получатель предмета не определён в кампании.",
        "Recipient must be physically present in the current location": "Получателя нет рядом; передача невозможна.",
        "Inventory actor must be physically present in the campaign": "Исполнителя нет рядом; действие с предметом не состоялось.",
    }

    @property
    def public_reason(self) -> str:
        return self.REASONS.get(str(self), "Предмет сейчас недоступен для выбранного действия.")


class ActionSequenceExecutor:
    """Apply an ordered player intention before narration.

    Only planner steps explicitly classified as ``auto_success`` are applied. The
    first check, choice, or structural obstacle stops the sequence; later steps are
    recorded as skipped. Scene boundaries remain prepared until narration succeeds.
    """

    def __init__(self, session: AsyncSession):
        self._session = session
        self._scenes = SceneRepository(session)
        self._transitions = SceneTransitionExecutor(session)
        self._bridges = SceneBridgeService(session)

    async def existing_for_turn(
        self,
        campaign_id: UUID,
        trigger_turn_id: UUID,
    ) -> ActionSequenceExecution | None:
        row = (
            await self._session.execute(
                select(ActionSequence).where(
                    ActionSequence.campaign_id == str(campaign_id),
                    ActionSequence.trigger_turn_id == str(trigger_turn_id),
                    ActionSequence.status.in_(("prepared", "applied")),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        await self._ensure_final_scene_consistency(row)
        return await self.get(UUID(row.id))

    async def execute(
        self,
        campaign_id: UUID,
        source_scene_id: UUID | None,
        trigger_turn_id: UUID,
        plan: ActionSequencePlan,
        *,
        route_discovery_turn_id: UUID | None = None,
        reserve_inventory: bool = False,
    ) -> ActionSequenceExecution:
        existing = await self.existing_for_turn(campaign_id, trigger_turn_id)
        if existing:
            return existing
        # A retry reuses the failed turn's ID: its compensated sequence gives way to the new attempt.
        stale = select(ActionSequence.id).where(ActionSequence.trigger_turn_id == str(trigger_turn_id))
        await self._session.execute(delete(ActionStep).where(ActionStep.sequence_id.in_(stale)))
        await self._session.execute(delete(ActionSequence).where(ActionSequence.trigger_turn_id == str(trigger_turn_id)))
        if not plan.steps and not reserve_inventory:
            raise ValueError("Action sequence has no steps")

        # A replay baseline must predate *all* structured physical mutations.
        # In particular it cannot first be captured by an asynchronous Scribe
        # after a successful hand-off, or undo would erase the recipient.
        if any(
            step.action_type == "inventory" and step.resolution == "auto_success"
            for step in plan.steps
        ):
            await InitialWorldStateService(self._session).ensure_snapshot(campaign_id)

        sequence = ActionSequence(
            campaign_id=str(campaign_id),
            trigger_turn_id=str(trigger_turn_id),
            source_scene_id=str(source_scene_id) if source_scene_id else None,
            final_scene_id=str(source_scene_id) if source_scene_id else None,
            status="prepared",
            summary=plan.summary,
            planned_steps=len(plan.steps),
            completed_steps=0,
        )
        self._session.add(sequence)
        await self._session.flush()

        current_scene_id = source_scene_id
        blocked = False
        failed_items: set[str] = set()
        for index, step in enumerate(plan.steps):
            db_step = ActionStep(
                sequence_id=sequence.id,
                step_index=index,
                source_action_index=step.source_action_index,
                action_type=step.action_type,
                intent=step.intent,
                resolution=step.resolution,
                safe_mundane=step.safe_mundane,
                status="planned",
                observable_outcome=step.observable_outcome,
                blocking_reason=step.blocking_reason,
                public_blocking_reason=step.public_blocking_reason,
                source_scene_id=(
                    str(current_scene_id) if current_scene_id else None
                ),
            )
            self._session.add(db_step)
            if step.action_type == "inventory" and step.item_id is not None:
                # Capture intent before the resolver's blocked/requires-choice branch,
                # not only when an operation reaches the physical executor.
                entity = await self._session.get(Entity, str(step.item_id))
                item = await self._session.get(Item, str(step.item_id))
                db_step.item_operation = step.inventory_operation
                if entity and item and entity.campaign_id == str(campaign_id):
                    db_step.item_id = str(step.item_id)
                    db_step.item_name = entity.canonical_name
                    db_step.item_previous_owner_id = item.current_owner_id
                    db_step.item_previous_location_id = item.current_location_id
                    db_step.item_previous_placement_detail = item.placement_detail

            if blocked or (step.item_id is not None and str(step.item_id) in failed_items):
                db_step.status = "skipped"
                db_step.target_scene_id = (
                    str(current_scene_id) if current_scene_id else None
                )
                continue

            if step.resolution != "auto_success":
                db_step.status = "blocked"
                db_step.observable_outcome = None
                db_step.public_blocking_reason = (
                    step.public_blocking_reason or "Нужно уточнить следующий шаг, прежде чем продолжить."
                )
                db_step.blocking_reason = (
                    step.blocking_reason
                    or "Нужно уточнение, выбор или новое действие игрока."
                )
                db_step.target_scene_id = (
                    str(current_scene_id) if current_scene_id else None
                )
                sequence.blocked_step_index = index
                blocked = True
                continue

            if any(item.taken_from_item_id for item in step.item_creations):
                campaign = await self._session.get(Campaign, str(campaign_id))
                location = await self._scenes.get_location_id(current_scene_id) if current_scene_id else None
                try:
                    await check_unit_sources(
                        self._session, campaign_id, campaign.player_character_id, location, step.item_creations,
                        selected_id=step.split_subject_id, requested_actor_id=step.split_actor_id,
                    )
                except UnitSourceError as exc:
                    db_step.status = "blocked"
                    db_step.observable_outcome = None
                    db_step.blocking_reason = db_step.public_blocking_reason = str(exc)
                    db_step.target_scene_id = db_step.source_scene_id
                    if sequence.blocked_step_index is None:
                        sequence.blocked_step_index = index
                    failed_items.update(str(item.reserved_item_id) for item in step.item_creations)
                    continue

            for change in [*step.item_property_changes, *step.item_revelations]:
                item = await self._session.get(Item, str(change.item_id))
                entity = await self._session.get(Entity, str(change.item_id))
                location = await self._scenes.get_location_id(current_scene_id) if current_scene_id else None
                holder = await self._session.get(Character, item.current_owner_id) if item and item.current_owner_id else None
                denied_read = None
                if (isinstance(change, ItemContentRevelation) and item and entity
                        and is_registered_record(item.registered_text, entity.custom_fields)):
                    # Seeing the holder in the same room isn't permission to read their pocket.
                    # A preceding confirmed pickup/handoff changes current_owner_id in this transaction.
                    if item.current_owner_id:
                        campaign = await self._session.get(Campaign, str(campaign_id))
                        if not campaign or item.current_owner_id != campaign.player_character_id:
                            denied_read = "Предмет у другого персонажа. Сначала нужен доступ к документу."
                    active = (await revealed_item_contents(self._session, campaign_id)).get(str(change.item_id))
                    source = item.registered_text or (active[0] if active else None)
                    if not source or change.content != source or (active and active[0] != source):
                        denied_read = "Точный текст документа не подтверждён."
                if (denied_read or not item or not entity or entity.campaign_id != str(campaign_id) or not location
                        or (item.current_location_id != str(location)
                            and (not holder or holder.current_location_id != str(location)))):
                    # The source did not happen: never retain its prose or property results.
                    db_step.status = "blocked"
                    db_step.observable_outcome = None
                    db_step.blocking_reason = db_step.public_blocking_reason = denied_read or "Предмет недоступен в текущем месте."
                    db_step.target_scene_id = str(current_scene_id) if current_scene_id else None
                    sequence.blocked_step_index = index
                    blocked = True
                    break
            if blocked:
                continue

            if step.transition.required:
                allow_route_discovery = False
                require_existing_route = False
                transition_plan = step.transition
                compiled = step.transition.destination_location_id or _destination_profile(
                    step.transition.bridge_summary
                )
                if step.transition.transition_type == "location_transition" and compiled:
                    # Compiled identity or a profiled new place: the compiler is the route authority.
                    allow_route_discovery = True
                elif step.transition.transition_type == "location_transition":
                    # Not compiled: only an existing route may carry it; no new topology.
                    require_existing_route = True
                try:
                    applied = await self._transitions.apply(
                        campaign_id,
                        current_scene_id,
                        None,
                        transition_plan,
                        allow_route_discovery=allow_route_discovery,
                        require_existing_route=require_existing_route,
                        route_discovery_turn_id=route_discovery_turn_id or trigger_turn_id,
                    )
                except ValueError as exc:
                    db_step.status = "blocked"
                    db_step.blocking_reason = str(exc)
                    db_step.observable_outcome = None
                    db_step.public_blocking_reason = "Переход не состоялся; ты остаёшься на прежнем месте."
                    db_step.target_scene_id = (
                        str(current_scene_id) if current_scene_id else None
                    )
                    sequence.blocked_step_index = index
                    blocked = True
                    continue
                if applied is None:
                    raise RuntimeError("Required action step produced no transition")
                db_step.transition_id = str(applied.transition_id)
                db_step.source_scene_id = (
                    str(applied.source_scene_id)
                    if applied.source_scene_id
                    else None
                )
                db_step.target_scene_id = str(applied.target_scene_id)
                current_scene_id = applied.target_scene_id
            else:
                db_step.target_scene_id = (
                    str(current_scene_id) if current_scene_id else None
                )

            if step.action_type == "inventory":
                try:
                    await self._apply_inventory_step(
                        campaign_id,
                        current_scene_id,
                        trigger_turn_id,
                        step,
                        db_step,
                    )
                except InventoryExecutionError as exc:
                    # A failed item precondition is local to that item: persist a blocked
                    # step and skip only later steps on the same item. Independent steps
                    # (e.g. leaving after a payment that cannot happen) still resolve.
                    db_step.status = "blocked"
                    db_step.blocking_reason = exc.public_reason
                    db_step.observable_outcome = None
                    db_step.public_blocking_reason = exc.public_reason
                    db_step.target_scene_id = (
                        str(current_scene_id) if current_scene_id else None
                    )
                    if sequence.blocked_step_index is None:
                        sequence.blocked_step_index = index
                    failed_items.add(str(step.item_id))
                    continue

            db_step.status = "completed"
            if step.item_creations:
                await self._session.flush()
                campaign = await self._session.get(Campaign, str(campaign_id))
                creation_location = await self._scenes.get_location_id(current_scene_id) if current_scene_id else None
                if not campaign or not campaign.player_character_id or not creation_location:
                    raise ValueError("An item creation requires an authoritative actor and location")
                await create_step_items(self._session, campaign_id, campaign.player_character_id,
                                        creation_location, trigger_turn_id, db_step.id, step.item_creations)
            if step.item_property_changes:
                await self._session.flush()
            for change in step.item_property_changes:
                self._session.add(ItemPropertyEffect(
                    source_step_id=db_step.id, item_id=str(change.item_id),
                    property_name=change.property_name, value=change.value,
                ))
            if step.item_revelations:
                # Persist the discovery in the same transaction as its source act.
                # A repeated read refers to the first active disclosure and cannot
                # overwrite it. Sequence rollback/undo retires the source.
                await self._session.flush()
                known = await revealed_item_contents(self._session, campaign_id)
                for revelation in step.item_revelations:
                    if str(revelation.item_id) not in known:
                        self._session.add(ItemContentDisclosure(
                            source_step_id=db_step.id, item_id=str(revelation.item_id),
                            content=revelation.content,
                        ))
                        known[str(revelation.item_id)] = (revelation.content, db_step.id)
            sequence.completed_steps += 1

        # Keep produced identities addressable throughout their ordered actions.
        # Coalesce each final stack once, after give/store/reposition have finished.
        await self._session.flush()
        final_inventory = {}
        for row in (await self._session.execute(select(ActionStep).where(
            ActionStep.sequence_id == sequence.id, ActionStep.status == "completed",
            ActionStep.item_id.is_not(None),
        ).order_by(ActionStep.step_index))).scalars():
            final_inventory[row.item_id] = row.item_operation
        for item_id, operation in final_inventory.items():
            if operation not in {"take", "reposition", "receive", None}:
                await merge_units(self._session, await self._session.get(Item, item_id))

        sequence.final_scene_id = (
            str(current_scene_id) if current_scene_id else None
        )
        await self._session.flush()
        return await self.get(UUID(sequence.id))

    async def append_inventory_steps(
        self, sequence_id: UUID, steps: list[ActionStepPlan],
    ) -> ActionSequenceExecution:
        """Steps whose recipient exists only after this turn's materialization (QA-413 D-3), run by
        the same inventory rules in the same prepared sequence, so rollback and undo cover them."""
        sequence = await self._session.get(ActionSequence, str(sequence_id))
        if not sequence or sequence.status != "prepared":
            raise ValueError("Only a prepared action sequence can receive more steps")
        scene_id = UUID(sequence.final_scene_id) if sequence.final_scene_id else None
        index = sequence.planned_steps
        for step in steps:
            db_step = ActionStep(
                sequence_id=sequence.id, step_index=index, source_action_index=step.source_action_index,
                action_type="inventory", intent=step.intent, resolution=step.resolution,
                safe_mundane=step.safe_mundane, status="planned", observable_outcome=step.observable_outcome,
                source_scene_id=sequence.final_scene_id, target_scene_id=sequence.final_scene_id,
            )
            self._session.add(db_step)
            try:
                await self._apply_inventory_step(
                    UUID(sequence.campaign_id), scene_id, UUID(sequence.trigger_turn_id), step, db_step)
                db_step.status = "completed"
                sequence.completed_steps += 1
                if not isinstance(step, DispatchStep):
                    await merge_units(self._session, await self._session.get(Item, str(step.item_id)))
            except InventoryExecutionError as exc:
                db_step.status = "blocked"
                db_step.observable_outcome = None
                db_step.blocking_reason = db_step.public_blocking_reason = exc.public_reason
            index += 1
        sequence.planned_steps = index
        await self._session.flush()
        return await self.get(UUID(sequence.id))

    async def _apply_inventory_step(
        self,
        campaign_id: UUID,
        scene_id: UUID | None,
        trigger_turn_id: UUID,
        step,
        db_step: ActionStep,
    ) -> None:
        """Apply a planner-resolved item transfer and record a compensating snapshot."""
        if step.item_id is None or step.inventory_operation is None:
            raise InventoryExecutionError("Inventory step is missing its typed item operation")
        item = await self._session.get(Item, str(step.item_id))
        entity = await self._session.get(Entity, str(step.item_id))
        campaign = await self._session.get(Campaign, str(campaign_id))
        if not item or not entity or entity.status == "destroyed" or entity.campaign_id != str(campaign_id):
            raise InventoryExecutionError("Inventory step references an item outside the campaign")
        if not campaign or not campaign.player_character_id:
            raise InventoryExecutionError("Inventory step has no player character")

        # Keep the actual attempted identity and preconditions even on a blocked
        # step, so audit cannot misattribute a failure to a similar named item.
        db_step.item_id = str(step.item_id)
        db_step.item_name = entity.canonical_name
        db_step.item_operation = step.inventory_operation
        db_step.item_previous_owner_id = item.current_owner_id
        db_step.item_previous_location_id = item.current_location_id
        db_step.item_previous_placement_detail = item.placement_detail

        location_id = (
            await self._scenes.get_location_id(scene_id) if scene_id else None
        )
        requested_actor_id = getattr(step, "inventory_actor_id", None)
        actor_id = str(requested_actor_id or campaign.player_character_id)
        if requested_actor_id:
            actor_entity = await self._session.get(Entity, actor_id)
            actor = await self._session.get(Character, actor_id)
            if (not actor_entity or actor_entity.campaign_id != str(campaign_id)
                    or not actor or not location_id or actor.current_location_id != str(location_id)):
                raise InventoryExecutionError("Inventory actor must be physically present in the campaign")
        operation = step.inventory_operation
        if isinstance(step, DispatchStep):
            if step.keeper_id:
                keeper = await self._session.get(Character, str(step.keeper_id))
                if (not keeper or str(step.keeper_id) == campaign.player_character_id
                        or keeper.current_location_id != str(step.origin_id)
                        or item.current_owner_id != str(step.keeper_id)):
                    raise InventoryExecutionError("Scheduled keeper no longer has custody at origin")
            elif item.current_owner_id or item.current_location_id != str(step.origin_id):
                raise InventoryExecutionError("Scheduled item is no longer at origin")
            result_location = result_owner = None
        elif operation in {"take", "store"}:
            if item.current_owner_id == actor_id and operation == "take":
                raise InventoryExecutionError("Player character already holds this item")
            if item.current_owner_id is not None and item.current_owner_id != actor_id:
                raise InventoryExecutionError(
                    "Item is held by a character; taking it requires a handoff"
                )
            if not location_id or (item.current_owner_id is None and item.current_location_id != str(location_id)):
                raise InventoryExecutionError("Item is not physically present in the current scene")
            result_owner, result_location = actor_id, None
        elif operation == "reposition":
            detail = (getattr(step, "item_placement_detail", None) or "").strip()
            if not detail:
                raise InventoryExecutionError("Reposition requires exact new placement")
            # Reposition changes placement, never custody. Holding an item up,
            # turning it over or tucking it away is not limited to named containers.
            # Releasing it to the room is a separate place/drop operation.
            if item.current_owner_id == actor_id:
                result_owner, result_location = actor_id, None
            elif location_id and item.current_owner_id is None and item.current_location_id == str(location_id):
                result_owner, result_location = None, str(location_id)
            else:
                raise InventoryExecutionError("Cannot reposition item outside current location")
        elif operation in {"drop", "place"}:
            # F26: a "place" or "drop" plan cannot move an object merely because
            # the planner can refer to its ID. Only the current holder can release it.
            # An item already lying free here is only set down more exactly, like a reposition
            # (QA-413 D-4: «кладу медяк… оставляю на стойке» blocked its second place).
            set_down_more_exactly = (
                operation == "place" and (getattr(step, "item_placement_detail", None) or "").strip()
                and item.current_owner_id is None and location_id is not None
                and item.current_location_id == str(location_id)
            )
            if item.current_owner_id != actor_id and not set_down_more_exactly:
                raise InventoryExecutionError("Cannot place an item the player does not hold")
            if not location_id:
                raise InventoryExecutionError("Cannot place an item in a scene without a location")
            result_owner, result_location = None, str(location_id)
        elif operation == "receive":
            # A willing NPC handoff is an authoritative custody transfer, not
            # an asynchronous Scribe guess. The giver must physically own the
            # object and be present with the player in the target scene.
            giver_id = str(step.inventory_target_id or "")
            giver_entity = await self._session.get(Entity, giver_id)
            giver = await self._session.get(Character, giver_id)
            if not giver or not giver_entity or giver_entity.campaign_id != str(campaign_id):
                raise InventoryExecutionError("Inventory giver must be a character in the campaign")
            if giver_id == actor_id or not location_id or giver.current_location_id != str(location_id):
                raise InventoryExecutionError("Inventory giver must be another character physically present")
            if item.current_owner_id != giver_id or item.current_location_id is not None:
                raise InventoryExecutionError("Item is not owned by the claimed inventory giver")
            result_owner, result_location = actor_id, None
        else:  # give
            if item.current_owner_id != actor_id:
                raise InventoryExecutionError("Cannot give an item the player does not hold")
            target = await self._session.get(Entity, str(step.inventory_target_id))
            if not target or target.campaign_id != str(campaign_id) or target.entity_type != "character":
                raise InventoryExecutionError("Inventory recipient must be a character in the campaign")
            recipient = await self._session.get(Character, str(step.inventory_target_id))
            if not location_id or not recipient or recipient.current_location_id != str(location_id):
                raise InventoryExecutionError("Recipient must be physically present in the current location")
            result_owner, result_location = str(step.inventory_target_id), None

        db_step.item_id = str(step.item_id)
        db_step.item_name = entity.canonical_name
        db_step.item_operation = operation
        db_step.item_previous_owner_id = item.current_owner_id
        db_step.item_previous_location_id = item.current_location_id
        db_step.item_previous_placement_detail = item.placement_detail
        db_step.item_result_owner_id = result_owner
        db_step.item_result_location_id = result_location
        db_step.item_result_placement_detail = (
            step.item_placement_detail.strip() if getattr(step, "item_placement_detail", None) else None
        )
        item.current_owner_id = result_owner
        item.current_location_id = result_location
        item.placement_detail = db_step.item_result_placement_detail
        await self._session.flush()

    async def get(self, sequence_id: UUID) -> ActionSequenceExecution:
        sequence = await self._session.get(ActionSequence, str(sequence_id))
        if not sequence:
            raise ValueError("Action sequence not found")
        steps = (
            await self._session.execute(
                select(ActionStep)
                .where(ActionStep.sequence_id == sequence.id)
                .order_by(ActionStep.step_index)
            )
        ).scalars().all()
        property_rows = (await self._session.execute(
            select(ItemPropertyEffect).where(ItemPropertyEffect.source_step_id.in_([step.id for step in steps]))
        )).scalars().all()
        property_effects = {}
        for effect in property_rows:
            property_effects.setdefault(effect.source_step_id, []).append(effect)
        creation_rows = (await self._session.execute(select(ItemCreationEffect, Entity.canonical_name)
            .join(Entity, Entity.id == ItemCreationEffect.item_id)
            .where(ItemCreationEffect.source_step_id.in_([step.id for step in steps])))).all()
        creation_effects = {}
        for effect, name in creation_rows:
            creation_effects.setdefault(effect.source_step_id, []).append({
                "item_id": effect.item_id, "item_name": name, "item_operation": "create",
                "item_result_owner_id": effect.owner_id, "item_result_location_id": effect.location_id,
                "item_result_placement_detail": effect.placement_detail,
            })
        scenes = {scene for step in steps for scene in (step.source_scene_id, step.target_scene_id) if scene}
        locations = dict((await self._session.execute(select(SceneLocationLink.scene_id, SceneLocationLink.location_id)
            .where(SceneLocationLink.scene_id.in_(scenes)))).all())
        return ActionSequenceExecution(
            sequence_id=UUID(sequence.id),
            campaign_id=UUID(sequence.campaign_id),
            trigger_turn_id=UUID(sequence.trigger_turn_id),
            status=sequence.status,
            source_scene_id=(
                UUID(sequence.source_scene_id)
                if sequence.source_scene_id
                else None
            ),
            final_scene_id=(
                UUID(sequence.final_scene_id)
                if sequence.final_scene_id
                else None
            ),
            summary=sequence.summary,
            planned_steps=sequence.planned_steps,
            completed_steps=sequence.completed_steps,
            blocked_step_index=sequence.blocked_step_index,
            steps=[self._step_read(step, property_effects.get(step.id, ()),
                                   creation_effects.get(step.id, ()), locations) for step in steps],
        )

    async def mark_applied(self, sequence_id: UUID) -> bool:
        sequence = await self._session.get(ActionSequence, str(sequence_id))
        if not sequence:
            return False
        if sequence.status == "applied":
            await self._ensure_final_scene_consistency(sequence)
            return True
        if sequence.status != "prepared":
            return False

        steps = (
            await self._session.execute(
                select(ActionStep).where(ActionStep.sequence_id == sequence.id)
            )
        ).scalars().all()
        for step in steps:
            if not step.transition_id:
                continue
            if not await self._transitions.mark_applied(UUID(step.transition_id)):
                return False

        # Applying the sequence is the atomic boundary visible to the rest of the
        # game. Reassert the final scene and physical participant locations instead
        # of assuming no intermediate lifecycle operation drifted them.
        await self._ensure_final_scene_consistency(sequence)
        sequence.status = "applied"
        sequence.applied_at = datetime.utcnow()
        await self._session.flush()
        return True

    async def rollback_prepared(self, sequence_id: UUID) -> bool:
        sequence = await self._session.get(ActionSequence, str(sequence_id))
        if not sequence or sequence.status != "prepared":
            return False
        await self._compensate(sequence, "rolled_back")
        return True

    async def undo_applied(self, sequence_id: UUID) -> bool:
        sequence = await self._session.get(ActionSequence, str(sequence_id))
        if not sequence or sequence.status != "applied":
            return False
        await self._compensate(sequence, "undone")
        return True

    async def find_applied_for_turn(
        self,
        campaign_id: UUID,
        trigger_turn_id: UUID,
    ) -> ActionSequenceExecution | None:
        row = (
            await self._session.execute(
                select(ActionSequence).where(
                    ActionSequence.campaign_id == str(campaign_id),
                    ActionSequence.trigger_turn_id == str(trigger_turn_id),
                    ActionSequence.status == "applied",
                )
            )
        ).scalar_one_or_none()
        return await self.get(UUID(row.id)) if row else None

    async def _ensure_final_scene_consistency(
        self,
        sequence: ActionSequence,
    ) -> None:
        if not sequence.final_scene_id:
            return
        final_scene_id = UUID(sequence.final_scene_id)
        campaign_id = UUID(sequence.campaign_id)
        scene = await self._session.get(Scene, sequence.final_scene_id)
        if not scene or scene.campaign_id != sequence.campaign_id:
            raise ValueError("Action sequence final scene is missing from campaign")

        await self._restore_scene_participant_locations(final_scene_id)
        await SceneLifecycleService(self._session).activate(
            campaign_id,
            final_scene_id,
        )
        # The player may not be listed as a SceneParticipant. Keep physical
        # location consistent with the authoritative scene on sequence apply.
        location_id = await self._scenes.get_location_id(final_scene_id)
        campaign = await self._session.get(Campaign, str(campaign_id))
        if location_id and campaign and campaign.player_character_id:
            player = await self._session.get(Character, campaign.player_character_id)
            if player:
                player.current_location_id = str(location_id)

    async def _compensate(
        self,
        sequence: ActionSequence,
        final_status: str,
    ) -> None:
        steps = (
            await self._session.execute(
                select(ActionStep)
                .where(ActionStep.sequence_id == sequence.id)
                .order_by(ActionStep.step_index.desc())
            )
        ).scalars().all()
        for step in steps:
            if step.transition_id:
                transition = await self._session.get(
                    SceneTransition,
                    step.transition_id,
                )
                if transition and transition.status in {"prepared", "applied"}:
                    await self._compensate_transition(
                        transition,
                        final_status,
                    )
            # Only completed steps changed inventory. Blocked and skipped steps
            # have no physical effects and must not restore stale snapshots.
            completed = step.status == "completed"
            applied_inventory = completed and bool(step.item_id)
            if step.status in {"completed", "blocked", "skipped"}:
                step.status = final_status
            if applied_inventory:
                item = await self._session.get(Item, step.item_id)
                if item:
                    await unmerge_units(self._session, item)
                    item.current_owner_id = step.item_previous_owner_id
                    item.current_location_id = step.item_previous_location_id
                    item.placement_detail = step.item_previous_placement_detail
            if completed:
                await undo_step_items(self._session, step.id)

        sequence.status = final_status
        sequence.undone_at = datetime.utcnow()
        await self._session.flush()

    async def _compensate_transition(
        self,
        transition: SceneTransition,
        final_status: str,
    ) -> None:
        campaign_id = UUID(transition.campaign_id)
        if transition.source_scene_id:
            source_scene_id = UUID(transition.source_scene_id)
            await self._restore_scene_participant_locations(source_scene_id)
            await SceneLifecycleService(self._session).activate(
                campaign_id,
                source_scene_id,
            )
            # F-39: scene participants do not necessarily include the player.
            # Restore the playable character explicitly on sequence undo.
            source_location_id = await self._scenes.get_location_id(source_scene_id)
            campaign = await self._session.get(Campaign, transition.campaign_id)
            if source_location_id and campaign and campaign.player_character_id:
                player = await self._session.get(Character, campaign.player_character_id)
                if player:
                    player.current_location_id = str(source_location_id)
        else:
            campaign = await self._session.get(Campaign, transition.campaign_id)
            if campaign:
                campaign.current_scene_id = None
                if campaign.player_character_id:
                    player = await self._session.get(
                        Character,
                        campaign.player_character_id,
                    )
                    if player:
                        player.current_location_id = None

        await release_transition_target(self._session, transition)
        transition.status = final_status
        transition.undone_at = datetime.utcnow()
        await self._bridges.mark_status(UUID(transition.id), final_status)

    async def _restore_scene_participant_locations(self, scene_id: UUID) -> None:
        location_id = await self._scenes.get_location_id(scene_id)
        if not location_id:
            return
        for participant_id in await self._scenes.get_participants(scene_id):
            character = await self._session.get(Character, str(participant_id))
            if character:
                character.current_location_id = str(location_id)
        await self._session.flush()

    @staticmethod
    def prompt_contract(execution: ActionSequenceExecution) -> str:
        lines = [
            "[EXECUTED ACTION SEQUENCE]",
            f"Sequence status: {execution.status}",
            f"Completed steps: {execution.completed_steps}/{execution.planned_steps}",
        ]
        for step in execution.steps:
            label = f"{step.step_index + 1}. {step.intent}"
            if step.status == "completed":
                lines.append(
                    f"{label} -> COMPLETED: "
                    f"{step.observable_outcome or 'completed as planned'}"
                )
            elif step.status == "blocked":
                lines.append(
                    f"{label} -> BLOCKED: "
                    f"{step.blocking_reason or 'requires player input'}"
                )
            else:
                lines.append(f"{label} -> {step.status.upper()}")
            if step.status == "completed" and step.item_id:
                if step.item_result_owner_id:
                    position = f"owned by entity {step.item_result_owner_id}"
                elif step.item_result_location_id:
                    position = f"at location {step.item_result_location_id}"
                else:
                    position = "without a recorded physical position"
                lines.append(
                    f"   ITEM STATE: {step.item_name or step.item_id} "
                    f"({step.item_operation or 'transfer'}) is now {position}. "
                    "This state is authoritative and must not be contradicted."
                )
        lines.extend(
            [
                "Hard rules:",
                "- Completed steps already happened in the listed order.",
                "- Narrate completed mundane steps compactly; do not reopen them.",
                "- Do not insert an unseeded interruption, threat, visitor, accident, "
                "or complication between completed safe-mundane steps.",
                "- If a step is BLOCKED, only earlier completed steps happened. Stop at "
                "that blocker and return the decision or obstacle to the player.",
                "- Never narrate a SKIPPED later step as completed.",
            ]
        )
        return "\n".join(lines) + "\n"

    @staticmethod
    def _step_read(step: ActionStep, property_effects=(), creation_effects=(), locations=None) -> ExecutedActionStep:
        return ExecutedActionStep(
            step_index=step.step_index,
            source_action_index=step.source_action_index,
            source_location_id=(locations or {}).get(step.source_scene_id),
            target_location_id=(locations or {}).get(step.target_scene_id),
            created_items=list(creation_effects),
            item_property_changes=[ItemPropertyChange(
                item_id=effect.item_id, property_name=effect.property_name, value=effect.value,
                action_index=step.source_action_index if step.source_action_index is not None else step.step_index,
            ) for effect in property_effects],
            action_type=step.action_type,
            intent=step.intent,
            resolution=step.resolution,
            safe_mundane=step.safe_mundane,
            status=step.status,
            observable_outcome=step.observable_outcome,
            blocking_reason=step.blocking_reason,
            public_blocking_reason=step.public_blocking_reason,
            transition_id=(UUID(step.transition_id) if step.transition_id else None),
            source_scene_id=(
                UUID(step.source_scene_id) if step.source_scene_id else None
            ),
            target_scene_id=(
                UUID(step.target_scene_id) if step.target_scene_id else None
            ),
            item_id=UUID(step.item_id) if step.item_id else None,
            item_name=step.item_name,
            item_operation=step.item_operation,
            item_previous_placement_detail=step.item_previous_placement_detail,
            item_result_placement_detail=step.item_result_placement_detail,
            item_previous_owner_id=(
                UUID(step.item_previous_owner_id) if step.item_previous_owner_id else None
            ),
            item_previous_location_id=(
                UUID(step.item_previous_location_id) if step.item_previous_location_id else None
            ),
            item_result_owner_id=(
                UUID(step.item_result_owner_id) if step.item_result_owner_id else None
            ),
            item_result_location_id=(
                UUID(step.item_result_location_id) if step.item_result_location_id else None
            ),
        )
