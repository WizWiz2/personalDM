"""A scheduled removal is a physical receipt before the first public projection."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.db.tables import Campaign, EventParticipant, Item, Turn
from app.db.truth_engine_table import TruthEventRecord
from app.models.turn_authority import TurnAuthority
from app.models.session_zero_interview import SessionZeroDeadline, SessionZeroInterviewDraft, SessionZeroStarterItem, SessionZeroStarterNPC
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline, AuthorityNarrationResult
from app.services.playable_bootstrap import PlayableBootstrapService
from app.services.starter_item_custody import reconcile_starter_item_custody
from app.services.turn_saga import TurnSaga
from app.services.turn_undo_service import TurnUndoService
from app.services.world_momentum_service import WorldMomentumService
from tests.test_qa415_event_deadlines import _setup, _plan, DUE
from tests.test_turn_saga_world_move import _play

pytestmark = pytest.mark.product_contract


@pytest.mark.asyncio
@pytest.mark.parametrize("intercept,fail,keeper", [
    (False, False, False), (False, False, True), (True, False, False), (False, True, False),
])
async def test_dispatch_uses_exact_starting_item_and_undo_restores_placement(file_db, monkeypatch, intercept, fail, keeper):
    due = dict(DUE, consequence="Получатель забирает свёрток за пределы пристани.")
    draft = SessionZeroInterviewDraft()
    draft.world.scheduled_deadlines = [SessionZeroDeadline.model_validate(due)]
    draft.world.starter_items = [SessionZeroStarterItem(canonical_name="Свёрток", initial_placement="На полке")]

    if keeper:
        draft.world.starter_npcs = [
            SessionZeroStarterNPC(role="Кладовщик", name="Йонас", name_kind="personal", present_at_start=True)
        ]

    async def bind(*args, **kwargs):
        return {"items": [{"item_index": 0, "location_at": None, "holder": "npc" if keeper else "unowned",
                           "npc_index": 0 if keeper else None,
                           "dispatch_at": 0, "source": "Выдача по расписанию"}]}

    frozen = await reconcile_starter_item_custody(SimpleNamespace(generate_json=bind), None, None, draft, [])
    async with file_db() as session:
        cid, scene, hall, _ = await _setup(session, [due])
        hero = (await session.get(Campaign, str(cid))).player_character_id
        from app.db.tables import Character
        npc_id = (await session.scalars(select(Character.entity_id).where(
            Character.entity_id != hero))).one()
        from uuid import UUID
        key = await PlayableBootstrapService(session)._ensure_structured_item(
            cid, hall, hero, frozen.world.starter_items[0], keeper_id=UUID(npc_id) if keeper else None)
        initial = await session.get(Item, str(key))
        owner, location = initial.current_owner_id, initial.current_location_id
        assert bool(owner) == keeper
        if intercept:
            item = await session.get(Item, str(key))
            item.current_location_id, item.current_owner_id = None, hero
        await session.commit()

    async def plan(self, **kwargs):
        return await _plan(self._session, cid, scene), {}

    async def generate(self, **kwargs):
        if fail:
            raise RuntimeError("dispatch-prose-failure")
        return AuthorityNarrationResult(text="С берега доносится гудок.", telemetry={})

    monkeypatch.setattr(TurnSaga, "_plan", plan)
    monkeypatch.setattr(AuthorityNarrationPipeline, "generate", generate)
    result = await _play(file_db, cid, scene)
    if fail:
        assert "dispatch-prose-failure" in result
        async with file_db() as other:
            restored = await other.get(Item, str(key))
            assert (restored.current_location_id, restored.placement_detail) == (str(hall), "На полке")
            assert await WorldMomentumService(other).scheduled_deadlines(cid)
            assert not await other.scalar(select(Turn).where(Turn.role == "assistant", Turn.status == "active"))
        return
    assert "Generation failed" not in result, result
    async with file_db() as session:
        turn = await session.scalar(select(Turn).where(Turn.role == "assistant", Turn.status == "active"))
        authority = json.loads(turn.context_snapshot)["turn_authority"]
        held = await session.get(Item, str(key))
        [snapshot] = [s for s in authority["item_states"] if s["item_id"] == str(key)]
        if intercept:
            assert authority["world_move"] is None
            assert held.current_owner_id == hero and snapshot["owner_id"] == hero
            assert await WorldMomentumService(session).scheduled_deadlines(cid)
            return
        bound = TurnAuthority.model_validate(authority)
        for payload in [bound.validator_payload(), bound.narrator_payload()]:
            assert not payload.get("objects_here")
            assert payload["inventory_receipts"][-1]["item_operation"] == "dispatch"
            assert "I0" in payload["unavailable_items"]
        assert snapshot["location_id"] is None and held.current_location_id is None
        assert snapshot["placement_detail"] is None and held.placement_detail is None
        assert authority["world_move"]["dispatches"][0]["item_id"] == str(key)
        records = list(await session.scalars(select(TruthEventRecord).where(
            TruthEventRecord.source_kind == "executor_receipt", TruthEventRecord.status == "active")))
        [event] = [r for r in records if json.loads(r.payload_json).get("item_id") == str(key)]
        assert json.loads(event.payload_json)["item_operation"] == "dispatch"
        participants = set(await session.scalars(select(EventParticipant.entity_id).where(
            EventParticipant.event_id == event.event_id)))
        assert participants == {str(key), owner} - {None}
        assert await TurnUndoService(session).undo_last_pair(cid)
        await session.commit()
    async with file_db() as session:
        item = await session.get(Item, str(key))
        assert (item.current_owner_id, item.current_location_id, item.placement_detail) == (owner, location, "На полке")
        assert await WorldMomentumService(session).scheduled_deadlines(cid)
