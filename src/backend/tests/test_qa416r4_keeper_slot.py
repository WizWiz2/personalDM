"""K4/D9: choosing a keeper slot survives duplicate labels at public game start."""
import json
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select

from app.db.engine import get_session
from app.db.tables import Entity, Item, Turn
from app.db.truth_engine_table import TruthEventRecord
from app.main import app
from app.models.session_zero_interview import SessionZeroInterviewModelDecision
from app.models.turn_authority import TurnAuthority
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline, AuthorityNarrationResult
from app.services.role_model_router import ModelRole, RoleModelRouter
from app.services.turn_saga import TurnSaga
from app.services.turn_undo_service import TurnUndoService
from app.services.world_momentum_service import WorldMomentumService
from tests.test_qa415_event_deadlines import _plan
from tests.test_turn_saga_world_move import _play

pytestmark = [pytest.mark.product_contract, pytest.mark.session_zero_enforced]


@pytest.mark.asyncio
async def test_public_start_keeps_exact_npc_slot_through_dispatch_and_undo(file_db, monkeypatch):
    async def session_dep():
        async with file_db() as session:
            yield session
            await session.commit()

    monkeypatch.setitem(app.dependency_overrides, get_session, session_dep)
    world = {
        "setting_name": "Паром", "starting_location_name": "Склад",
        "starting_situation": "Два экспедитора проверяют журнал.",
        "starter_presence_confirmed": True,
        "starter_npcs": [
            {"role": "Механик", "present_at_start": False},
            {"role": "Экспедитор", "name_kind": "provisional", "description": "Актовый экспедитор."},
            {"role": "Экспедитор", "name_kind": "provisional", "description": "Грузовой экспедитор."},
        ],
        "scheduled_deadlines": [
            {"source": "Накладная", "due_event": {"kind": "arrival", "outcome": "Катер пришёл."},
             "consequence": "Грузовой экспедитор передаёт ящик получателю."},
        ],
        "starter_items": [{"canonical_name": "Ящик", "initial_placement": "На стойке"}],
    }

    async def resolve(self, cid, role):
        return object() if role == ModelRole.SESSION_ZERO else None

    async def generate(self, provider, selection, messages, *, response_model, **kw):
        if response_model is SessionZeroInterviewModelDecision:
            return {"assistant_message": "Начинаем.", "conversation_disposition": "start_game",
                    "tool_calls": [{"name": "update_session_zero", "patch": {
                        "world": world, "character": {"name": "Лина", "description": "Пассажирка",
                                                       "first_goal": "Проверить накладную."}}},
                                   {"name": "finalize_session_zero"}]}
        return response_model.model_validate({"items": [{"item_index": 0, "holder": "npc",
            "npc_index": 2, "location_at": None, "dispatch_at": 0,
            "source": "Второй экспедитор распоряжается ящиком."}]}).model_dump()

    original_resolve, original_generate = RoleModelRouter.resolve, RoleModelRouter.generate_json
    monkeypatch.setattr(RoleModelRouter, "resolve", resolve)
    monkeypatch.setattr(RoleModelRouter, "generate_json", generate)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        response = await http.post("/api/campaigns", json={"name": "Проверка двух хранителей"})
        assert response.status_code == 201, response.text
        cid = UUID(response.json()["id"])
        response = await http.post(f"/api/campaigns/{cid}/session-zero/interview/answer",
            json={"message": "Я пассажирка Лина. У двух экспедиторов общая стойка, "
                             "но грузовой держит ящик и отдаёт его при прибытии катера. Начинаем."})
        assert response.status_code == 200, response.text
        assert response.json()["completed"], response.text
        first = await http.post(f"/api/campaigns/{cid}/session-zero/complete")
        second = await http.post(f"/api/campaigns/{cid}/session-zero/complete")
        assert first.status_code == second.status_code == 200
        assert first.json()["scene"]["id"] == second.json()["scene"]["id"]
        scene = UUID(first.json()["scene"]["id"])

    async with file_db.second_engine()() as observer:
        npcs = (await observer.scalars(select(Entity).where(Entity.campaign_id == str(cid),
                          Entity.entity_type == "character"))).all()
        [keeper] = [row for row in npcs if row.description == "Грузовой экспедитор."]
        [other] = [row for row in npcs if row.description == "Актовый экспедитор."]
        assert keeper.id != other.id and len(npcs) == 3
        [item] = (await observer.scalars(select(Item))).all()
        item_id = item.entity_id
        [deadline] = await WorldMomentumService(observer).scheduled_deadlines(cid)
        assert item.current_owner_id == keeper.id
        assert deadline["dispatches"][0]["keeper_id"] == keeper.id
        keeper_id = keeper.id

    monkeypatch.setattr(RoleModelRouter, "resolve", original_resolve)
    monkeypatch.setattr(RoleModelRouter, "generate_json", original_generate)

    async def plan(self, **kw):
        return await _plan(self._session, cid, scene), {}

    async def narrate(self, **kw):
        return AuthorityNarrationResult(text="Катер прибыл.", telemetry={})

    monkeypatch.setattr(TurnSaga, "_plan", plan)
    monkeypatch.setattr(AuthorityNarrationPipeline, "generate", narrate)
    await _play(file_db, cid, scene)
    async with file_db.second_engine()() as observer:
        turn = (await observer.scalars(select(Turn).where(Turn.campaign_id == str(cid),
            Turn.role == "assistant", Turn.parent_turn_id.is_not(None), Turn.status == "active"))).one()
        authority = TurnAuthority.model_validate(json.loads(turn.context_snapshot)["turn_authority"])
        [transfer] = authority.world_move.dispatches
        assert str(transfer.item_id) == item_id and str(transfer.keeper_id) == keeper_id
        [receipt] = [r for r in authority.inventory_receipts() if r.get("item_operation") == "dispatch"]
        assert receipt["item_previous_owner_id"] == keeper_id
        assert receipt["item_result_owner_id"] is None
        row = await observer.get(Item, item_id)
        assert row.current_owner_id is row.current_location_id is None
        records = (await observer.scalars(select(TruthEventRecord).where(
            TruthEventRecord.source_turn_id == turn.parent_turn_id, TruthEventRecord.status == "active"))).all()
        [event] = [r for r in records if json.loads(r.payload_json).get("item_operation") == "dispatch"]
        event_id = event.event_id
        assert await TurnUndoService(observer).undo_last_pair(cid)
        await observer.commit()
    async with file_db.second_engine()() as observer:
        restored = await observer.get(Item, item_id)
        assert restored.current_owner_id == keeper_id
        assert restored.placement_detail == "На стойке"
        assert (await observer.get(TruthEventRecord, event_id)).status == "reverted"
        assert await WorldMomentumService(observer).scheduled_deadlines(cid) == [deadline]

