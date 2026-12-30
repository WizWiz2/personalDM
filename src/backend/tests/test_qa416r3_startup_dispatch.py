"""Session Zero -> physical ledger -> dispatch -> undo, across DB sessions (QA416r3).

The test drives the public finalizer with a frozen interview, not a private bootstrap
helper. The wait decision and narration are fixed; all world writes are the real ones.
"""
import json
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import select

from app.db.campaign_setup_table import CampaignSetup
from app.db.tables import Entity, Event, Item, Turn
from app.db.truth_engine_table import TruthEventRecord
from app.models.campaign import CampaignCreate
from app.models.session_zero import SessionZeroUpdate
from app.models.session_zero_interview import SessionZeroInterviewModelDecision, SessionZeroInterviewState
from app.models.turn_authority import TurnAuthority
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline, AuthorityNarrationResult
from app.services.campaign_service import CampaignService
from app.services.scene_state_service import SceneStateService
from app.services.session_zero_interview import SessionZeroInterviewService
from app.services.session_zero_service import SessionZeroService
from app.services.turn_saga import TurnSaga
from app.services.turn_undo_service import TurnUndoService
from app.services.world_momentum_service import WorldMomentumService
from tests.test_qa415_event_deadlines import _plan
from tests.test_turn_saga_world_move import _play

pytestmark = [pytest.mark.product_contract, pytest.mark.session_zero_enforced]

CARGO = "Холодильный контейнер"
LOCAL = "Судовой журнал"
OPENING = "Штурманская рубка"
HOLD = "Нижний грузовой отсек"
SHELF = "В запертом стеллаже"
SCHEDULE = [
    {"source": "Лоцманский журнал", "due_event": {"kind": "arrival", "outcome": "Прибыл лоцман."},
     "consequence": "Лоцман зарегистрирован."},
    {"source": "Накладная", "due_event": {"kind": "departure", "outcome": "Отошёл катер."},
     "consequence": "Получатель вывез холодильный контейнер."},
]


async def _finish(file_db, *, cargo, review=False, schedule=SCHEDULE, locations=(), local_name=LOCAL):
    async with file_db() as session:
        cid = (await CampaignService(session).create_campaign(CampaignCreate(name="Рейс"))).id
        setup = SessionZeroService(session)
        interview = SessionZeroInterviewState.model_validate({"draft": {
            "world": {"setting_name": "Ночной рейс", "starting_location_name": OPENING,
                      "starting_situation": "До прибытия лоцмана в рубке дежурит штурман.",
                      "starter_presence_confirmed": True, "starter_locations": list(locations),
                      "scheduled_deadlines": schedule,
                      "starter_items": [{"canonical_name": local_name, "initial_placement": "На столе"},
                                        {"canonical_name": CARGO, **cargo}]},
            "character": {"name": "Нина", "description": "Старший штурман.",
                          "first_goal": "Сверить накладную."}}})
        await setup.update(cid, SessionZeroUpdate(custom_fields={
            SessionZeroInterviewService.STATE_KEY: interview.model_dump(mode="json")}))
        await session.commit()
        service = SessionZeroInterviewService(session)
        if review:
            from app.services.role_model_router import ModelRole
            async def resolve(_campaign, role):
                return object() if role == ModelRole.SESSION_ZERO else None
            service._router.resolve = resolve
            service._agent.respond = AsyncMock(return_value=SessionZeroInterviewModelDecision(
                assistant_message="Начинаем.", conversation_disposition="start_game"))
            service._router.generate_json = AsyncMock(return_value={"new_locations": [HOLD], "items": [
                {"item_index": 0, "holder": "unowned", "npc_index": None, "dispatch_at": None,
                 "location_at": None, "source": "Журнал остаётся на столе."},
                {"item_index": 1, "holder": "unowned", "npc_index": None, "dispatch_at": 1,
                 "location_at": 0, "source": "Контейнер вывозит катер из грузового отсека."}]})
            decision = await service.answer(cid, "Журнал здесь. Контейнер в нижнем грузовом отсеке. "
                                             "Когда отойдёт катер, его заберут. Начинаем.")
            assert decision.ready_to_finalize
        completed = await service.finalize(cid)
        return cid, completed.scene.id, completed.scene.location_id


async def _id(session, cid, name, kind):
    return (await session.scalars(select(Entity.id).where(
        Entity.campaign_id == str(cid), Entity.entity_type == kind,
        Entity.canonical_name == name))).one()


@pytest.mark.asyncio
@pytest.mark.parametrize("review", [False, True], ids=["legacy-opening", "public-remote"])
async def test_frozen_second_deadline_dispatch_then_undo(file_db, monkeypatch, review):
    spec = {"initial_placement": SHELF}
    if not review:
        spec["dispatch_at"] = 1
    cid, scene, opening = await _finish(file_db, cargo=spec, review=review)
    async with file_db() as observer:
        cargo = await _id(observer, cid, CARGO, "item")
        book = await _id(observer, cid, LOCAL, "item")
        first, shipment = await WorldMomentumService(observer).scheduled_deadlines(cid)
        assert shipment.get("dispatches"), "The public start lost the agreed shipment"
        origin = await _id(observer, cid, HOLD, "location") if review else str(opening)
        assert (origin != str(opening)) == review
        state = await SceneStateService(observer).get(cid, scene)
        assert (UUID(cargo) in state.object_ids) != review
        assert UUID(book) in state.object_ids
        assert not first.get("dispatches")
        assert shipment["dispatches"] == [{"item_id": cargo, "origin_id": str(origin), "keeper_id": None}]
        assert (await observer.get(Item, cargo)).current_location_id == str(origin)

    async def plan(self, **kw):
        snapshot = await WorldMomentumService(self._session).snapshot(cid, scene)
        index = next(i for i, s in enumerate(snapshot["sources"]) if
                     s.get("deadline_id") == shipment["deadline_id"])
        return await _plan(self._session, cid, scene, index), {}

    async def narrate(self, **kw):
        return AuthorityNarrationResult(text="Катер уходит с грузом.", telemetry={})

    monkeypatch.setattr(TurnSaga, "_plan", plan)
    monkeypatch.setattr(AuthorityNarrationPipeline, "generate", narrate)
    await _play(file_db, cid, scene)

    async with file_db() as observer:
        turn = (await observer.scalars(select(Turn).where(
            Turn.campaign_id == str(cid), Turn.role == "assistant", Turn.parent_turn_id.is_not(None), Turn.status == "active"))).one()
        truth = TurnAuthority.model_validate(json.loads(turn.context_snapshot)["turn_authority"])
        assert str(truth.world_move.deadline_id) == shipment["deadline_id"]
        [transfer] = truth.world_move.dispatches
        assert (str(transfer.item_id), str(transfer.origin_id)) == (cargo, origin)
        [receipt] = [r for r in truth.inventory_receipts() if r.get("item_operation") == "dispatch"]
        assert (receipt["item_id"], receipt["item_previous_location_id"],
                receipt["item_result_location_id"]) == (cargo, origin, None)
        physical = await observer.get(Item, cargo)
        assert (physical.current_location_id, physical.current_owner_id, physical.placement_detail) == (
            None, None, None)
        assert (await observer.get(Item, book)).current_location_id == str(opening)
        assert await WorldMomentumService(observer).scheduled_deadlines(cid) == [first]
        receipts = await observer.scalars(select(TruthEventRecord).where(
            TruthEventRecord.source_turn_id == turn.parent_turn_id,
            TruthEventRecord.source_kind == "executor_receipt", TruthEventRecord.status == "active"))
        [receipt] = [r for r in receipts if json.loads(r.payload_json).get("item_id") == cargo
                     and json.loads(r.payload_json).get("item_operation") == "dispatch"]
        receipt_id = receipt.event_id
        assert await TurnUndoService(observer).undo_last_pair(cid)
        await observer.commit()

    async with file_db() as observer:
        physical = await observer.get(Item, cargo)
        assert (physical.current_location_id, physical.current_owner_id, physical.placement_detail) == (
            str(origin), None, SHELF)
        state = await SceneStateService(observer).get(cid, scene)
        assert (UUID(cargo) in state.object_ids) != review
        assert UUID(book) in state.object_ids
        assert (await observer.get(TruthEventRecord, receipt_id)).status == "reverted"
        assert await observer.get(Event, shipment["deadline_id"]) is None
        assert await WorldMomentumService(observer).scheduled_deadlines(cid) == [first, shipment]



@pytest.mark.asyncio
async def test_deadline_can_bind_remote_item_by_slot_despite_identical_display_names(file_db):
    schedule = [SCHEDULE[0], {**SCHEDULE[1], "dispatch_items": [1]}]
    cid, scene, opening = await _finish(file_db, schedule=schedule, locations=[HOLD],
                                        cargo={"location_at": 0}, local_name=CARGO)
    async with file_db() as observer:
        hold = await _id(observer, cid, HOLD, "location")
        items = (await observer.scalars(select(Item).join(Entity, Entity.id == Item.entity_id).where(
            Entity.campaign_id == str(cid), Entity.canonical_name == CARGO))).all()
        assert len(items) == 2
        [local] = [i.entity_id for i in items if i.current_location_id == str(opening)]
        [remote] = [i.entity_id for i in items if i.current_location_id == hold]
        first, shipment = await WorldMomentumService(observer).scheduled_deadlines(cid)
        assert not first.get("dispatches")
        assert shipment["dispatches"] == [{"item_id": remote, "origin_id": hold, "keeper_id": None}]
        state = await SceneStateService(observer).get(cid, scene)
        assert UUID(local) in state.object_ids and UUID(remote) not in state.object_ids
        setup = await SessionZeroService(observer).get(cid)
        assert setup.custom_fields["starter_items"][1]["dispatch_at"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("cargo", "target"), [
    ({"location_at": 0}, [1]),  # empty location catalog
    ({}, [2]),                  # missing item slot
    ({"present_at_start": False}, [1]),
    ({"held_by_player": True}, [1]),
    ({"dispatch_at": 0}, [1]),  # two different deadlines claim the same item
    ({"dispatch_at": 3}, []),   # stale deadline index in an imported draft
])
async def test_invalid_start_cannot_publish_partial_canon(file_db, cargo, target):
    schedule = [SCHEDULE[0], {**SCHEDULE[1], "dispatch_items": target}]
    with pytest.raises(ValueError):
        await _finish(file_db, schedule=schedule, cargo=cargo)
    async with file_db() as observer:
        [setup] = (await observer.scalars(select(CampaignSetup))).all()
        assert setup.status == "draft"
        assert not (await observer.scalars(select(Entity.id).where(
            Entity.campaign_id == setup.campaign_id))).all()
        assert not (await observer.scalars(select(Turn.id).where(
            Turn.campaign_id == setup.campaign_id))).all()
