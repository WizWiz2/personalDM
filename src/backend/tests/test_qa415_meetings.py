"""D-35: agreement, autonomous movement and fulfillment are different events."""
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.db.truth_engine_table import WorldThread
from app.models.game_master import InitiativePolicy
from app.models.player_intent import PlayerIntentContract
from app.models.turn import ChatMessage
from app.models.turn_authority import OpenedThread, WorldThreadClosure
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from app.services.world_momentum_service import WorldMomentumService
from tests.test_k13_world_threads_by_id import _publish
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced
SUMMARY = "Йонас согласился ждать у дальнего причала."
NEWS = "Йонас передал, что успевает к условленному часу."


class Router:
    def __init__(self, **draft):
        self.draft = draft

    async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
        return response_model.model_validate({
            "action_outcomes": [], "npc_introductions": [], "observable_consequences": ["Наступила тишина."], **self.draft
        }).model_dump(mode="json")


async def _plan(session, cid, scene, npc, pier, selection=None, **draft):
    snapshot = await WorldMomentumService(session).snapshot(cid, scene)
    if snapshot["sources"]:
        draft["thread_reviews"] = {
            s["thread_id"]: {"status": "active", "evidence": "E0"} for s in snapshot["sources"]
        }
    if selection is not None:
        draft["world_move"]["thread_id"] = next(
            s["thread_id"] for s in snapshot["sources"] if s.get("te2_thread_id") == str(selection))
    contract = PlayerIntentContract(summary="Жду известий.")
    decision = await TurnOutcomeResolver(Router(**draft)).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content=f"Physically present characters: Йонас [id={npc}]")],
        contract.summary, contract, initiative=(InitiativePolicy(), snapshot),
        known_cast={str(npc): "Йонас"}, known_places={str(pier): "Пристань"},
    )
    return await ActionPlanCompiler(session).compile(cid, contract, decision)


async def _authority(session, cid, scene, plan):
    return await TurnAuthorityService(session).build(
        campaign_id=cid, trigger_turn_id=uuid4(), player_input="Жду известий.",
        source_scene_id=scene, target_scene_id=scene, plan=plan, acting_character_id=None,
    )


@pytest.mark.asyncio
async def test_closed_thread_cannot_borrow_a_namesakes_authority(db_session):
    cid, scene, npc, _, pier = await _world(db_session)
    for _ in range(2):
        await _publish(db_session, cid, scene, "Договорились.", opened_threads=[OpenedThread(summary=SUMMARY)])
    selected = UUID(await db_session.scalar(select(WorldThread.id)))
    plan = await _plan(db_session, cid, scene, npc, pier, selected,
                       world_move={"kind": "information", "outcome": NEWS})
    assert (await _authority(db_session, cid, scene, plan)).world_move is not None
    await _publish(db_session, cid, scene, "Отменяем первую встречу.", world_thread_closures=[
        WorldThreadClosure(thread_id=selected, source=SUMMARY, status="superseded", evidence="Отмена.")])
    authority = await _authority(db_session, cid, scene, plan)
    assert authority.world_move is None
    assert NEWS not in authority.outcome_preview()
    assert plan.world_move.thread_id == selected


async def _agree(session):
    from app.db.repositories.scene_repo import SceneRepository
    cid, scene, npc, hall, pier = await _world(session)
    await SceneRepository(session).add_participant(scene, npc)
    plan = await _plan(session, cid, scene, npc, pier, opened_threads=[{
        "summary": SUMMARY, "related": [],
        "meeting": {"actor_id": str(npc), "location_id": str(pier)}
    }])
    authority = await _authority(session, cid, scene, plan)
    await _publish(session, cid, scene, "Жди меня на пристани.", opened_threads=authority.opened_threads)
    tid = await session.scalar(select(WorldThread.id).where(WorldThread.campaign_id == str(cid)))
    return cid, scene, npc, hall, pier, tid


@pytest.mark.asyncio
async def test_meeting_persists_actor_route_and_place_without_moving_anyone(file_db):
    from app.db.tables import Character
    from app.services.truth_engine import WorldReducer
    from app.services.turn_undo_service import TurnUndoService
    async with file_db() as session:
        cid, scene, npc, hall, pier, tid = await _agree(session)
    for rebuild in (False, True):
        async with file_db() as check:
            if rebuild:
                await WorldReducer(check).rebuild(cid)
                await check.commit()
            candidates = await WorldMomentumService(check).threads(cid, scene)
            meeting = next(s for s in candidates if s.get("te2_thread_id") == tid)
            assert meeting["actor_id"] == str(npc)
            assert meeting["meeting_location_id"] == str(pier)
            assert meeting["actor_location_id"] == str(hall)
            assert [edge["destination_location_id"] for edge in meeting["available_destinations"]] == [str(pier)]
            assert (await check.get(Character, str(npc))).current_location_id == str(hall)
    async with file_db() as undo:
        assert await TurnUndoService(undo).undo_last_pair(cid)
        await undo.commit()
    async with file_db() as check:
        assert await check.get(WorldThread, tid) is None
        assert (await check.get(Character, str(npc))).current_location_id == str(hall)


def test_meeting_references_are_closed_over_present_npcs_and_known_places():
    from pydantic import ValidationError
    from app.services.turn_outcome_resolver import _outcome_wire_model
    hero, npc, absent, place = (str(uuid4()) for _ in range(4))
    wire = _outcome_wire_model(0, known_cast={hero: "Ирма", npc: "Йонас", absent: "Дежурный"},
                               controlled_id=hero, present_ids={hero, npc}, known_places=(place,))
    def parse(who, where):
        return wire.model_validate({"action_outcomes": [], "npc_introductions": [],
            "observable_consequences": [NEWS], "opened_threads": [{"summary": SUMMARY,
            "meeting": {"actor_id": who, "location_id": where}}]})
    assert str(parse(npc, place).opened_threads[0].meeting.actor_id) == npc
    for who, where in [(hero, place), (absent, place), (npc, str(uuid4()))]:
        with pytest.raises(ValidationError):
            parse(who, where)


async def _visit(session, cid, place):
    from app.db.repositories.scene_repo import SceneRepository
    from app.models.scene import SceneCreate
    from app.services.scene_lifecycle import SceneLifecycleService
    scene = await SceneRepository(session).create(cid, SceneCreate(title="Причал", location_id=place))
    await SceneLifecycleService(session).activate(cid, scene.id)
    await session.commit()
    return scene.id


@pytest.mark.asyncio
async def test_resolved_requires_both_in_the_agreed_scene_but_cancellation_does_not(file_db):
    from app.services.presence_service import PresenceService
    from app.services.turn_undo_service import TurnUndoService
    async with file_db() as session:
        cid, scene, npc, hall, pier, tid = await _agree(session)
        plan = await _plan(session, cid, scene, npc, pier)
        closure = WorldThreadClosure(thread_id=tid, source=SUMMARY, actor_id=npc,
                                     status="resolved", evidence="Мы встретились.")
        plan.world_thread_closures = [closure]
        assert not (await _authority(session, cid, scene, plan)).world_thread_closures
        await _publish(session, cid, scene, "Ещё ждём.", world_thread_closures=[closure])
    async with file_db() as session:
        assert (await session.get(WorldThread, tid)).status == "open"
        scene = await _visit(session, cid, pier)
        assert not (await _authority(session, cid, scene, plan)).world_thread_closures
        cancel = closure.model_copy(update={"status": "superseded", "evidence": "Встречу отменили."})
        plan.world_thread_closures = [cancel]
        assert (await _authority(session, cid, scene, plan)).world_thread_closures == [cancel]
        await PresenceService(session).move_to_scene(scene, npc)
        plan.world_thread_closures = [closure]
        assert (await _authority(session, cid, scene, plan)).world_thread_closures == [closure]
        await _publish(session, cid, scene, "Встретились.", world_thread_closures=[closure])
    async with file_db() as session:
        assert (await session.get(WorldThread, tid)).status == "resolved"
        assert await TurnUndoService(session).undo_last_pair(cid)
        await session.commit()
    async with file_db() as session:
        assert (await session.get(WorldThread, tid)).status == "open"
