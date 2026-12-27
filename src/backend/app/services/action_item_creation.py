"""Materialize and compensate item creation at its executed source step."""
import json

from sqlalchemy import delete, func, select, update

from app.db.tables import Character, Entity, Item, ItemContentDisclosure, ItemCreationEffect, ItemPropertyEffect
from app.services.item_content_authority import revealed_item_contents


class UnitSourceError(ValueError):
    """A disputed split cannot transfer or create units."""


async def check_unit_sources(session, campaign_id, player_id, location_id, introductions,
                             *, selected_id=None, requested_actor_id=None):
    """Check the whole batch before changing any source or creating its first child."""
    remaining = {}
    for item in introductions:
        source_id = item.taken_from_item_id
        if source_id is None:
            continue
        if selected_id is not None and str(source_id) != str(selected_id):
            raise UnitSourceError("Источник не совпадает с выбранным предметом.")
        key = str(source_id)
        if key not in remaining:
            source = await session.get(Item, key)
            entity = await session.get(Entity, key)
            if not source or not entity or entity.campaign_id != str(campaign_id) or entity.status == "destroyed":
                raise UnitSourceError("Предмет больше недоступен.")
            if source.current_owner_id:
                actor = requested_actor_id or player_id
                if source.current_owner_id != str(actor):
                    raise UnitSourceError("Предмет находится у другого персонажа.")
                if requested_actor_id:
                    owner = await session.get(Character, str(requested_actor_id))
                    if not owner or not location_id or owner.current_location_id != str(location_id):
                        raise UnitSourceError("Владелец находится в другом месте.")
            elif not location_id or source.current_location_id != str(location_id):
                raise UnitSourceError("Предмет находится в другом месте.")
            remaining[key] = source.quantity
        count = remaining[key] if remaining[key] is not None else item.source_quantity_before
        if count is not None:
            if item.quantity > count:
                raise UnitSourceError("В выбранном предмете недостаточно единиц.")
            remaining[key] = count - item.quantity


async def take_units(session, introduction) -> str | None:
    """Move typed units out of their source item by ID; fail closed when a known count lacks them.

    A source whose count was never typed (a purse "with some change") is an uncounted reserve: the
    units leave it and it stays uncounted. Failing there lost the whole turn (QA-412 N-2).
    """
    if introduction.taken_from_item_id is None:
        return None
    source = await session.get(Item, str(introduction.taken_from_item_id))
    if source is None:
        raise ValueError("Units can only be taken from an existing item")
    held = source.quantity if source.quantity is not None else introduction.source_quantity_before
    if held is None:
        return source.entity_id
    if introduction.quantity > held:
        raise ValueError("Units can only be taken from an item that typed-holds at least that many")
    source.quantity = held - introduction.quantity
    return source.entity_id


async def return_units(session, item_ids) -> None:
    """Undoing a split record gives its units back to the source it was taken from."""
    for item in (await session.execute(select(Item).where(
            Item.entity_id.in_([str(i) for i in item_ids]), Item.split_from_item_id.is_not(None)))).scalars():
        source = await session.get(Item, item.split_from_item_id)
        if source is not None and source.quantity is not None and item.quantity:
            source.quantity += item.quantity


async def merge_units(session, item) -> None:
    """Split units rejoin, by ID, their source or a sibling split held by the same owner."""
    if not item.split_from_item_id or not item.quantity or not item.current_owner_id:
        return
    entity = await session.get(Entity, item.entity_id)
    if entity is None or entity.status == "destroyed":
        return  # a merged receipt retains its quantity for undo, not for spending again
    candidates = (await session.execute(select(Item).join(Entity, Entity.id == Item.entity_id).where(
        (Item.entity_id == item.split_from_item_id) | (Item.split_from_item_id == item.split_from_item_id),
        Item.entity_id != item.entity_id, Entity.status != "destroyed",
        Item.current_owner_id == item.current_owner_id, Item.quantity.is_not(None),
    ).order_by(Item.entity_id != item.split_from_item_id, Entity.created_at, Entity.id))).scalars().all()
    target = next(iter(candidates), None)
    if target is None:
        return
    target.quantity += item.quantity
    item.split_from_item_id = target.entity_id
    entity.status = "destroyed"
    await session.flush()


async def unmerge_units(session, item) -> None:
    """Undo merge_units: the merged record becomes its own identity again."""
    entity = await session.get(Entity, item.entity_id)
    target = await session.get(Item, item.split_from_item_id) if item.split_from_item_id else None
    if entity is None or entity.status != "destroyed" or target is None or not item.quantity:
        return
    target.quantity -= item.quantity
    entity.status = "active"
    if target.split_from_item_id:
        item.split_from_item_id = target.split_from_item_id


async def create_step_items(session, campaign_id, player_id, location_id, turn_id, step_id, introductions):
    contents = await revealed_item_contents(session, campaign_id) if any(i.copy_of_item_id for i in introductions) else {}
    for introduction in introductions:
        if introduction.reserved_item_id is None:
            raise ValueError("Executable item creation requires a compiler-reserved identity")
        item_id = str(introduction.reserved_item_id)
        session.add(Entity(
            id=item_id, campaign_id=str(campaign_id), entity_type="item",
            canonical_name=introduction.canonical_name, aliases="[]", description=introduction.description,
            status="active", provenance="turn_authority", version=1,
            custom_fields=json.dumps({"introduced_by": "turn_authority", "introduction_turn_id": str(turn_id),
                                      "introduction_evidence": introduction.evidence}, ensure_ascii=False),
        ))
        await session.flush()
        session.add(Item(
            entity_id=item_id,
            current_owner_id=str(player_id) if introduction.owned_by_player else None,
            current_location_id=None if introduction.owned_by_player else str(location_id),
            placement_detail=introduction.placement_detail, is_unique=True,
            quantity=introduction.quantity, split_from_item_id=await take_units(session, introduction),
        ))
        await session.flush()
        session.add(ItemCreationEffect(source_step_id=str(step_id), item_id=item_id,
            owner_id=str(player_id) if introduction.owned_by_player else None,
            location_id=None if introduction.owned_by_player else str(location_id),
            placement_detail=introduction.placement_detail))
        content = (contents[str(introduction.copy_of_item_id)][0]
                   if str(introduction.copy_of_item_id) in contents else introduction.written_content)
        if content is not None:
            session.add(ItemContentDisclosure(source_step_id=str(step_id), item_id=item_id, content=content))
    await session.flush()


async def undo_step_items(session, source_step_id):
    ids = list((await session.execute(select(ItemCreationEffect.item_id).where(
        ItemCreationEffect.source_step_id == str(source_step_id)
    ))).scalars())
    if not ids:
        return
    # These subjects did not exist before this action. Their migration baselines
    # must not outlive the creation receipt, including unscoped rows in old saves.
    from app.db.truth_engine_table import TruthEventEffect, TruthEventRecord

    baseline_events = select(TruthEventEffect.event_id).where(
        func.json_extract(TruthEventEffect.payload_json, "$.subject_entity_id").in_(ids)
    )
    await session.execute(update(TruthEventRecord).where(
        TruthEventRecord.source_kind == "legacy_baseline",
        TruthEventRecord.event_id.in_(baseline_events),
    ).values(status="reverted"))
    await return_units(session, ids)
    # Explicit deletion also supports SQLite installations without FK cascades.
    for model in (ItemContentDisclosure, ItemPropertyEffect, ItemCreationEffect):
        await session.execute(delete(model).where(model.item_id.in_(ids)))
    await session.execute(delete(Item).where(Item.entity_id.in_(ids)))
    await session.execute(delete(Entity).where(Entity.id.in_(ids)))
