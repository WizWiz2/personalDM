"""R6-D2: an opening inscription is not invented by the model on first reading."""
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx

import pytest
from sqlalchemy import select
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Item, ItemContentDisclosure
from app.db.engine import get_session
from app.main import app
from app.models.player_intent import PlayerIntentContract
from app.models.session_zero_interview import SessionZeroInterviewModelDecision, SessionZeroStarterItem
from app.models.turn import TurnCreate
from app.services.playable_bootstrap import PlayableBootstrapService
from app.services.role_model_router import ModelRole, RoleModelRouter
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from app.services.item_state_authority import load_item_states
from tests.test_qa219_regressions import _world
from tests.test_qa415_meetings import Router

pytestmark = pytest.mark.interagent_contract_enforced

REGISTER = "Мартын Соколов — корабельный врач.\nМартын Соколов — корабельный повар."
FORGED = "02:30 — каюта №13 заперта по приказу старшего. Подпись: А. Руднев."


@pytest.mark.asyncio
@pytest.mark.parametrize("seed,reachable,proposes", [
    (REGISTER, True, True), (REGISTER, True, False), (REGISTER, False, True), (None, True, True),
])
async def test_first_read_only_discloses_registered_text_with_access_and_undo(file_db, seed, reachable, proposes):
    async with file_db() as session:
        cid, room, elsewhere, hero, _, _, scene = await _world(session)
        item = await PlayableBootstrapService(session)._ensure_structured_item(
            cid, room if reachable else elsewhere, hero, SessionZeroStarterItem(
                canonical_name="Вахтенная ведомость", description="Две строки, разный почерк.",
                **({"written_content": seed} if seed else {})), item_id=uuid4())
        states = await load_item_states(session, cid)
        assert not next(s for s in states if s.item_id == item).revealed_content
        assert REGISTER not in str([s.model_dump() for s in states])
        contract = PlayerIntentContract(summary="Читаю ведомость.", actions=[
            dict(action_type="observation", intent="Читаю ведомость.", expected_effect="item_read", subject_item_id=item)],
            inquiries=[dict(source="document", question="Что там написано?", action_index=0)])
        router = Router(answers={"Q0": {"status": "answered", "detail": FORGED}},
            action_outcomes=[dict(action_index=0, resolution="auto_success", safe_mundane=True, observable_outcome=FORGED)],
            observable_consequences=[FORGED], item_revelations=([
                dict(action_index=0, item_id=str(item), content=FORGED)] if proposes else []))
        decision = await TurnOutcomeResolver(router).resolve(SimpleNamespace(), [], contract.summary, contract)
        plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
        user = await TurnRepository(session).create(cid, TurnCreate(role="user", content=contract.summary, scene_id=scene))
        executor = ActionSequenceExecutor(session)
        report = await executor.execute(cid, scene, user.id, plan.action_sequence)
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        auth = await TurnAuthorityService(session).build(campaign_id=cid, trigger_turn_id=user.id,
            player_input=contract.summary, source_scene_id=scene, target_scene_id=scene, plan=plan, acting_character_id=None)
        await TurnOutcomeMaterializer(session).materialize(auth, source_turn_id=user.id)
        [answer] = auth.information_results
        assert FORGED not in str(auth.outcome_preview())
        assert FORGED not in str(auth.narrator_payload())
        if seed and reachable:
            assert answer.item_id == item and answer.status == "answered" and answer.detail == REGISTER
            assert (await session.scalars(select(ItemContentDisclosure.content))).all() == [REGISTER]
        else:
            assert answer.status == "unavailable"
            assert not (await session.scalars(select(ItemContentDisclosure.content))).all()
            assert REGISTER not in str(auth.narrator_payload())
        await executor.rollback_prepared(report.sequence_id)
        assert not next(s for s in await load_item_states(session, cid) if s.item_id == item).revealed_content

@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["user_literal", "setup_entries", "synopsis"])
async def test_public_session_zero_freezes_only_agreed_literal(file_db, monkeypatch, mode):
    async def session_dep():
        async with file_db() as session:
            yield session
            await session.commit()

    monkeypatch.setitem(app.dependency_overrides, get_session, session_dep)
    name = "Вахтенная ведомость"
    lines = REGISTER.splitlines()
    description = ("Две строки: " + " и ".join(f"«{line}»" for line in lines)
                   if mode == "setup_entries" else "Запись о двух членах экипажа.")
    start = f"Я сыщик Лина. В рубке лежит ведомость. Начинаем."
    if mode == "user_literal":
        start += "\nВ ведомости написано:\n" + REGISTER
    async def resolve(self, cid, role):
        return object() if role == ModelRole.SESSION_ZERO else None

    async def generate(self, provider, selection, messages, *, response_model, **kw):
        if response_model is SessionZeroInterviewModelDecision:
            return {"assistant_message": "Начинаем.", "conversation_disposition": "start_game",
                "tool_calls": [{"name": "update_session_zero", "patch": {"world":{
                    "setting_name":"Пароход", "starting_location_name":"Рубка",
                    "starting_situation":"Лина стоит у стола.", "starter_presence_confirmed": True,
                    "starter_items":[{"canonical_name":name, "description":description}]},
                    "character":{"name":"Лина", "description":"Сыщик", "first_goal":"Проверить бумаги."}}},
                    {"name":"finalize_session_zero"}]}
        return response_model.model_validate({"items":[{"item_index":0, "holder":"unowned", "npc_index":None,
            "location_at":None, "source":"Лежит на столе.", "inscription":REGISTER if mode != "synopsis" else FORGED}]}).model_dump()

    monkeypatch.setattr(RoleModelRouter, "resolve", resolve)
    monkeypatch.setattr(RoleModelRouter, "generate_json", generate)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        cid = UUID((await client.post("/api/campaigns", json={"name":"Ведомость"})).json()["id"])
        r = await client.post(f"/api/campaigns/{cid}/session-zero/interview/answer", json={"message":start})
        assert r.status_code == 200 and r.json()["completed"], r.text
        first = await client.post(f"/api/campaigns/{cid}/session-zero/complete")
        second = await client.post(f"/api/campaigns/{cid}/session-zero/complete")
        assert first.status_code == second.status_code == 200
        assert first.json()["scene"]["id"] == second.json()["scene"]["id"]
    async with file_db.second_engine()() as observer:
        [item] = (await observer.scalars(select(Item))).all()
        assert item.registered_text == (REGISTER if mode != "synopsis" else None)
        assert not (await observer.scalars(select(ItemContentDisclosure))).all()


    if mode == "setup_entries":
        await _play_via_gui(file_db, monkeypatch, cid, UUID(item.entity_id), first.json()["scene"]["id"])


async def _play_via_gui(file_db, monkeypatch, cid, item, scene):
    """Same detached endpoint used by PlayPage; only the model transport/intent is scripted."""
    import asyncio
    import json
    from app.db.tables import Turn
    from app.services.detached_turn_dispatcher import DetachedTurnDispatcher
    from app.services.turn_saga import TurnSaga
    from app.services.turn_undo_service import TurnUndoService
    from app.services import authority_narration_pipeline
    from tests.test_streaming_validation import _Provider
    from tests.test_round3_playability_recovery import _selection

    text = "Беру ведомость и читаю вслух."
    contract = PlayerIntentContract(summary=text, actions=[
        dict(action_type="inventory", inventory_operation="take", item_id=item, intent="Беру ведомость."),
        dict(action_type="observation", expected_effect="item_read", subject_item_id=item, intent="Читаю ведомость.")],
        inquiries=[dict(source="document", question="Что написано?", action_index=1)])
    async def plan(self, **kw):
        router = Router(answers={"Q0":{"status":"answered","detail":FORGED}},
            action_outcomes=[dict(action_index=index, resolution="auto_success", safe_mundane=True,
                observable_outcome=outcome) for index, outcome in enumerate(["Ведомость взята.",FORGED])],
            item_revelations=[dict(action_index=1, item_id=str(item), content=FORGED)])
        decision = await TurnOutcomeResolver(router).resolve(SimpleNamespace(), [], text, contract)
        return await ActionPlanCompiler(self._session).compile(cid, contract, decision, player_input=text), {}

    async def resolve(self, campaign, role, *args):
        return _selection(campaign) if role == ModelRole.NARRATOR else None

    monkeypatch.setattr(TurnSaga, "_plan", plan)
    monkeypatch.setattr(RoleModelRouter, "resolve", resolve)
    # No live model is required; losing validator routing must not publish the forged draft.
    monkeypatch.setattr(authority_narration_pipeline, "LLMProvider", lambda: _Provider([FORGED], []))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        sent = await client.post(f"/api/campaigns/{cid}/turns/async",
                                 json={"role":"user","content":text,"scene_id":scene})
        assert sent.status_code == 202, sent.text
        task = DetachedTurnDispatcher._tasks.get(str(cid))
        if task:
            await asyncio.wait_for(asyncio.shield(task), timeout=15)
        latest = await client.get(f"/api/campaigns/{cid}/turns/generation/latest")
        assert latest.json()["status"] == "completed", latest.text

    async with file_db.second_engine()() as observer:
        answer = (await observer.scalars(select(Turn).where(Turn.parent_turn_id == sent.json()["user_turn"]["id"],
                                                            Turn.role == "assistant"))).one()
        assert REGISTER in answer.content and FORGED not in answer.content
        assert (await observer.get(Item, str(item))).current_owner_id
        assert (await observer.scalars(select(ItemContentDisclosure.content))).all() == [REGISTER]
        snapshot = json.loads(answer.context_snapshot)["turn_authority"]
        assert snapshot["information_results"][0]["detail"] == REGISTER
        assert await TurnUndoService(observer).undo_last_pair(cid)
        await observer.commit()
    async with file_db.second_engine()() as observer:
        row = await observer.get(Item, str(item))
        assert not row.current_owner_id and row.registered_text == REGISTER
        assert not (await load_item_states(observer, cid))[0].revealed_content


def test_separate_quotes_on_one_line_can_cite_same_name_but_not_invent_a_signature():
    from app.models.turn_information import InformationResult
    from app.services.turn_authority_validator import TurnAuthorityValidator
    from tests.test_qa415_repair import _reading
    auth = _reading(documented=True)
    state = auth.item_states[0]
    lines = [line.rstrip(".") for line in REGISTER.splitlines()]
    state.revealed_content = "\n".join(lines)
    auth.information_results = [InformationResult(source="document", question="Что видно?", action_index=0,
        item_id=state.item_id, status="answered", detail=state.revealed_content)]
    text = "В ведомости: " + "; ".join(f"«{line}»" for line in lines) + "."
    claims = {"inquiry_rendering":{"Q0":[dict(kind="answer", faithful=True, sentence="S0", source="document",
                                               speaker_ref=None)]},
              "names_given":[{"quoted_from":"I0","name":"Мартын Соколов","sentence":"S0"}]}
    assert TurnAuthorityValidator._interpret(auth, text, claims).verdict == "pass"
    # A permissive control model may call a fabricated quote faithful and report no named people.
    claims["names_given"] = []
    assert TurnAuthorityValidator._interpret(auth, text.replace("повар", "старший вахтенный"),
                                              claims).verdict == "repair_required"

@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["other_holder", "forged_direct_step", "unbound_source"])
async def test_registered_revelation_needs_owner_source_and_frozen_subject(file_db, mode):
    from app.services.turn_planner import PlanContractError
    from app.models.item_state import ItemContentRevelation
    async with file_db() as session:
        cid, room, _, hero, npc, _, scene = await _world(session)
        spec = SessionZeroStarterItem(canonical_name="Ведомость", written_content=REGISTER)
        item = await PlayableBootstrapService(session)._ensure_structured_item(cid, room, hero, spec, item_id=uuid4())
        if mode == "other_holder":
            dbitem = await session.get(Item, str(item))
            dbitem.current_location_id, dbitem.current_owner_id = None, str(npc)
            await session.flush()
        text = "Читаю документ."
        contract = PlayerIntentContract(summary=text, actions=[dict(action_type="observation", intent=text,
            subject_item_id=None if mode == "unbound_source" else item)])
        from app.models.player_intent import ActionOutcomeDecision, TurnOutcomeDecision
        decision = TurnOutcomeDecision(action_outcomes=[ActionOutcomeDecision(action_index=0,
            resolution="auto_success", safe_mundane=True, observable_outcome=FORGED)],
            item_revelations=[ItemContentRevelation(action_index=0, item_id=item, content=FORGED)])
        if mode == "unbound_source":
            with pytest.raises(PlanContractError, match="frozen"):
                await ActionPlanCompiler(session).compile(cid, contract, decision)
            return
        plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
        if mode == "forged_direct_step":
            plan.action_sequence.steps[0].item_revelations[0].content = FORGED
        user = await TurnRepository(session).create(cid, TurnCreate(role="user", content=text, scene_id=scene))
        report = await ActionSequenceExecutor(session).execute(cid, scene, user.id, plan.action_sequence)
        assert report.steps[0].status == "blocked" and report.steps[0].observable_outcome is None
        assert not (await session.scalars(select(ItemContentDisclosure))).all()


@pytest.mark.asyncio
async def test_private_read_is_not_roomwide_testimony_but_pickup_remains_visible(file_db):
    from app.db.repositories.belief_repo import BeliefRepository
    from app.models.turn_authority import TurnAuthority
    from app.services.published_speech_memory import remember_published_speech
    async with file_db() as session:
        cid, _, _, hero, npc, item, scene = await _world(session)
        turns = TurnRepository(session)
        user = await turns.create(cid, TurnCreate(role="user", content="Беру и читаю.", scene_id=scene))
        assistant = await turns.create(cid, TurnCreate(role="assistant", content="Тихо.", scene_id=scene,
                                                       parent_turn_id=user.id))
        read = "Ведомость: " + REGISTER
        pickup = "Лист теперь у героя."
        auth = TurnAuthority(campaign_id=cid, trigger_turn_id=user.id, player_character_id=hero,
            player_input=user.content, action_sequence={"steps":[dict(step_index=0, source_action_index=0,
                status="completed", action_type="inventory", observable_outcome=pickup),
                dict(step_index=1, source_action_index=1, status="completed", action_type="interaction",
                     observable_outcome=read)]},
            observable_consequences=[pickup, read],
            information_results=[dict(source="document", question="Что там?", action_index=1, item_id=item,
                                      status="answered", detail=REGISTER)])
        await remember_published_speech(session, auth, assistant, {}, None, [hero, npc])
        beliefs = await BeliefRepository(session).get_for_character(npc)
        assert [belief.proposition for belief in beliefs] == [pickup]
