"""R4-D2: public startup and managed narration must share a cast of people, not names."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.db.engine import get_session
from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Entity, Turn
from app.main import app
from app.models.session_zero_interview import SessionZeroInterviewModelDecision
from app.models.turn import ChatMessage, TurnCreate
from app.models.turn_authority import CastPerson, TurnAuthority
from app.providers.llm_provider import LLMProvider
from app.services import provisional_narration
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline, NarrationSentenceRepair
from app.services.playtest_trace import PlaytestTraceService
from app.services.role_model_router import RoleModelRouter
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_authority_validator import TurnAuthorityValidator, findings_model
from tests.test_session_zero_opening_handoff import START_PATCH
from tests.test_streaming_validation import _Provider
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced


def test_distinct_people_bind_distinct_entities_or_reject():
    text = "Часовщик Лев смотрит в окно. Его тёзка Лев, повар, сидит рядом."
    auth = TurnAuthority(campaign_id=uuid4(), trigger_turn_id=uuid4(), player_input="Жду.", physical_cast=[
        CastPerson(id=uuid4(), name="Лев", role="часовщик"), CastPerson(id=uuid4(), name="Лев", role="повар")])
    assert auth.narrator_payload()["physical_cast"] == auth.validator_payload()["physical_cast"]
    wire = findings_model(auth, text)
    for ref, expected in [("C0", "repair_required"), (None, "repair_required"), ("C1", "pass")]:
        data = wire.model_validate({"physical_people": [{"sentence":"S0","cast_ref":"C0"},
            {"sentence":"S1","cast_ref":ref}]}).model_dump()
        result = TurnAuthorityValidator._interpret(auth, text, data)
        assert result.verdict == expected
        if result.violations:
            assert result.violations[0].evidence == text.split(". ", 1)[1]
    with pytest.raises(ValidationError):
        wire.model_validate({})
    harmless = "В толпе обсуждают отсутствующего повара."
    assert TurnAuthorityValidator._interpret(auth, harmless,
        findings_model(auth, harmless).model_validate({"physical_people":[]}).model_dump()).verdict == "pass"


def test_debugger_reads_legacy_persisted_opening_attempt_without_managed_audit_row():
    tid = str(uuid4())
    prose = "В зале тихо."
    old = {"id": tid, "role": "assistant", "content": prose, "context_snapshot": {"session_zero_opening": True,
        "provider_telemetry": {"opening_raw_draft": prose, "opening_validation": {"status":"passed","attempts":[
            {"candidate_text":prose,"validation":{"verdict":"pass","violations":[]}}]}}}}
    trace = PlaytestTraceService._trace_from_snapshot({"turns":[old]}, tid)
    assert trace["validator"]["status"] == "passed"
    assert trace["validator"]["audit"]["attempts"][0]["verdict"] == "pass"


@pytest.mark.asyncio
async def test_public_start_rejects_phantom_in_raw_and_repair_and_reports_both(file_db, monkeypatch):
    async def session_dep():
        async with file_db() as session:
            yield session
            await session.commit()

    async def resolve(self, *args):
        return SimpleNamespace(config=SimpleNamespace(model_name="fixture"), api_key=None, source="test")

    first = "Часовщик Лев проверяет циферблат."
    second = "Его тёзка Лев, повар, сидит рядом."
    bad = first + " " + second + (" Над каменным полом лежит полоска света." * 12)
    wire_checks = []

    async def stream(self, *args, **kwargs):
        yield bad

    async def generate(self, provider, selection, messages, *, response_model, **kw):
        if response_model is SessionZeroInterviewModelDecision:
            return {"assistant_message": "Начинаем.", "conversation_disposition": "start_game",
                    "tool_calls": [{"name": "update_session_zero", "patch": {
                        **START_PATCH, "world": {**START_PATCH["world"], "starting_situation": bad,
                            "starter_npcs": [{"name": "Лев", "role": "часовщик", "name_kind": "personal"}]}}},
                                   {"name": "finalize_session_zero"}]}
        frame = json.loads(messages[1].content.split("[TURN FACTS]\n", 1)[1].split("\n\n", 1)[0])
        cast = frame["physical_cast"]
        [key] = [k for k, p in cast.items() if p.get("role") == "часовщик"]
        assert not any(p.get("role") == "повар" for p in cast.values())
        wire_checks.append(cast)
        return {"physical_people": [{"sentence":"S0", "cast_ref":key}, {"sentence":"S1", "cast_ref":key}]}

    monkeypatch.setitem(app.dependency_overrides, get_session, session_dep)
    monkeypatch.setattr(RoleModelRouter, "resolve", resolve)
    monkeypatch.setattr(RoleModelRouter, "generate_json", generate)
    monkeypatch.setattr(LLMProvider, "generate_stream", stream)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/campaigns", json={"name":"Контроль состава"})).json()["id"]
        start = await http.post(f"/api/campaigns/{cid}/session-zero/interview/answer", json={
            "message": "Я Александр. Здесь только часовщик Лев. Начинаем."})
        assert start.status_code == 200 and start.json()["completed"], start.text
        assert len(wire_checks) == 2 and wire_checks[0] == wire_checks[1]
        async with file_db.second_engine()() as observer:
            [turn] = (await observer.scalars(select(Turn).where(Turn.campaign_id == cid,
                         Turn.role == "assistant", Turn.parent_turn_id.is_(None)))).all()
            assert first not in turn.content and "повар" not in turn.content and "часовщик" in turn.content
            stored = json.loads(turn.context_snapshot)["provider_telemetry"]
            assert stored["opening_physical_cast"] == wire_checks[0]
            assert stored["opening_fallback"] == "validation_exhausted"
            assert stored["opening_validation"]["attempts"][0]["candidate_text"] == bad
            audit = await http.get(f"/api/campaigns/{cid}/debugger/turns/{turn.id}")
            assert audit.status_code == 200, audit.text
            attempts = audit.json()["validator"]["audit"]["attempts"]
            assert [a["verdict"] for a in attempts] == ["repair_required", "repair_required"]


@pytest.mark.asyncio
async def test_managed_pipeline_keeps_first_checked_sentence_and_repairs_only_phantom(file_db, monkeypatch):
    first = "Часовщик Йонас неспешно вытирает руки и поправляет оправу очков."
    second = "Его тёзка, старший повар, ждёт рядом."
    clean = "На стойке лежит свет от окна."
    seen = []
    monkeypatch.setattr(provisional_narration, "publish", lambda _, text: seen.append(text))
    async with file_db() as session:
        cid, scene, mechanic, hall, pier = await _world(session)
        row = await session.get(Entity, str(mechanic))
        row.custom_fields = json.dumps({"role": "часовщик"})
        await SceneRepository(session).add_participant(scene, mechanic)
        request = await TurnRepository(session).create(cid, TurnCreate(role="user", content="Жду.", scene_id=scene))
        auth = await TurnAuthorityService(session).build(campaign_id=cid, trigger_turn_id=request.id,
            player_input="Жду.", source_scene_id=scene, target_scene_id=scene, plan=None, acting_character_id=None)
        [ref] = [key for key, member in auth.cast_catalog().items() if member.get("role") == "часовщик"]
        assert auth.cast_catalog()[ref]["id"] == str(mechanic)
        selection = SimpleNamespace(config=SimpleNamespace(model_name="fixture"), api_key=None, source="test")

        async def generate(provider, selected, messages, *, response_model, **kw):
            if response_model is NarrationSentenceRepair:
                return {"replacement": clean}
            candidate = messages[1].content.split("[CANDIDATE NARRATION]\n", 1)[1].split("\n\n", 1)[0]
            if second in candidate:
                return {"physical_people": [{"sentence":"S0" if first in candidate else "prefix","cast_ref":ref},
                                        {"sentence":"S1" if first in candidate else "S0","cast_ref":ref}]}
            return {"physical_people": [{"sentence":"S0","cast_ref":ref}] if first in candidate else []}

        router = SimpleNamespace(resolve=AsyncMock(return_value=selection), generate_json=generate)
        result = await AuthorityNarrationPipeline(session, router, _Provider([first+" ", second], [])).generate(
            campaign_id=cid, trigger_turn_id=request.id, scene_id=scene, authority=auth,
            narrator_messages=[ChatMessage(role="system",content="Пиши.")], narrator_selection=selection)
        assert seen and seen[0] == first
        assert all(first in update and second not in update for update in seen)
        assert result.validation_status == "repaired"
        assert result.text == first + " " + clean


@pytest.mark.asyncio
async def test_offscreen_namesake_never_receives_visible_persons_beat(file_db):
    from app.db.repositories.entity_repo import EntityRepository
    from app.models.character import CharacterCreate
    async with file_db() as session:
        cid, scene, visible, hall, pier = await _world(session)
        await SceneRepository(session).add_participant(scene, visible)
        other = await EntityRepository(session).create_character(cid, CharacterCreate(
            canonical_name="Йонас", current_location_id=pier, custom_fields={"role":"капитан"}))
        authority = await TurnAuthorityService(session).build(campaign_id=cid, trigger_turn_id=uuid4(),
            player_input="Жду.", source_scene_id=scene, target_scene_id=scene, plan=None,
            acting_character_id=other.id)
        assert all(person.id != other.id for person in authority.physical_cast)
        assert authority.acting_character_id is None and authority.beat_owner_id is None
        # A legacy request which names only the addressee can resolve the sole physically
        # eligible namesake, never the first same-name row elsewhere in the campaign.
        from app.models.addressed_response import AddressedResponse
        from app.services.turn_authority_planner import CoordinatedTurnPlan
        plan = CoordinatedTurnPlan(player_intent="Обращаюсь к Йонасу.", resolution="conversation",
                                  addressed_response_requested=True, addressed_response=AddressedResponse(speaker_name="Йонас"))
        question = await TurnAuthorityService(session).build(campaign_id=cid, trigger_turn_id=uuid4(),
            player_input=plan.player_intent, source_scene_id=scene, target_scene_id=scene, plan=plan,
            acting_character_id=None)
        assert question.beat_owner_id == question.addressed_response.speaker_id == visible
