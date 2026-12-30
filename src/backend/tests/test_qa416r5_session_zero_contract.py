"""Reproduce R4-D1 at the public interview and world-read boundaries."""
import json
from uuid import UUID, uuid5

import httpx
import pytest
from sqlalchemy import select

from app.db.engine import get_session
from app.db.tables import Entity, Item, Turn
from app.main import app
from app.models.session_zero_interview import SessionZeroInterviewModelDecision
from app.services.role_model_router import ModelRole, RoleModelRouter

pytestmark = [pytest.mark.product_contract, pytest.mark.session_zero_enforced]


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting_first", [False, True])
async def test_remote_responsibility_and_two_same_name_people(file_db, monkeypatch, conflicting_first):
    async def session_dep():
        async with file_db() as session:
            yield session
            await session.commit()

    monkeypatch.setitem(app.dependency_overrides, get_session, session_dep)
    world = {
        "genre": "детектив", "starting_location_name": "Таможня",
        "starting_situation": "Два тёзки ждут в комнате таможни.",
        "starter_presence_confirmed": True,
        "starter_npcs": [
            {"name_kind": "personal", "name": "Алекс Мор", "role": "Смотритель"},
            {"name_kind": "personal", "name": "Алекс Мор", "role": "Лоцман"},
        ],
        "starter_locations": ["Архив"],
        "starter_items": [{"canonical_name": "Альбом", "initial_placement": "В шкафу"}],
        "scheduled_deadlines": [
            {"source": "Первый сигнал", "due_event": {"kind": "other", "outcome": "Смена пришла."},
             "consequence": "В журнале отмечают смену."},
            {"source": "Второй сигнал", "due_event": {"kind": "arrival", "outcome": "Катер пришёл."},
             "consequence": "Альбом увозят в архив округа."},
        ],
    }
    binding = {"item_index": 0, "location_at": 0, "dispatch_at": 1, "source": "Альбом в архиве."}
    # The historic model reply assigned two physical places to the same item.
    review = ([dict(binding, holder="npc", npc_index=0)] if conflicting_first else []) + [
        dict(binding, holder="unowned", npc_index=None, responsible_at=0)]

    async def resolve(self, cid, role):
        return object() if role == ModelRole.SESSION_ZERO else None

    async def generate(self, provider, selection, messages, *, response_model, **kw):
        if response_model is SessionZeroInterviewModelDecision:
            correcting = conflicting_first and len(review) == 1
            patch = world if not correcting else {**world, "starter_items": [
                {**world["starter_items"][0], "initial_placement": "В левом шкафу"}]}
            return {"assistant_message": "Начинаем.", "explicit_correction": correcting, "conversation_disposition": "start_game",
                    "tool_calls": [{"name": "update_session_zero", "patch": {
                        "world": patch, "character": {"name": "Яна", "description": "Ревизор",
                                                       "first_goal": "Проверить бумаги."}}},
                                   {"name": "finalize_session_zero"}]}
        return response_model.model_validate({"items": [review.pop(0)]}).model_dump()

    monkeypatch.setattr(RoleModelRouter, "resolve", resolve)
    monkeypatch.setattr(RoleModelRouter, "generate_json", generate)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        campaign = await http.post("/api/campaigns", json={"name": "Инспекция"})
        cid = UUID(campaign.json()["id"])
        base = f"/api/campaigns/{cid}/session-zero/interview"
        original = "Два тёзки в таможне. Альбом в архиве, за него отвечает смотритель. Старт."
        res = await http.post(base + "/answer", json={"message": original})
        assert res.status_code == 200, res.text
        if conflicting_first:
            result = res.json()
            assert not result["completed"] and not result["decision"]["ready_to_finalize"]
            assert result["decision"]["missing_topics"] == ["world.starter_item_custody"]
            state = (await http.get(base)).json()["state"]
            assert state["pending_user_message"] is None
            assert [m["content"] for m in state["messages"] if m["role"] == "user"] == [original]
            assert "Альбом" in state["messages"][-1]["content"]
            async with file_db.second_engine()() as obs:
                assert not list(await obs.scalars(select(Entity.id).where(Entity.campaign_id == str(cid))))
                assert not list(await obs.scalars(select(Turn.id).where(Turn.campaign_id == str(cid))))
            res = await http.post(base + "/answer", json={"message": "Альбом лежит в левом шкафу в архиве. Смотритель лишь отвечает за него."})
            assert res.status_code == 200, res.text
        result = res.json()
        assert result["completed"]
        assert len(result["state"]["draft"]["world"]["starter_npcs"]) == 2
        completed = await http.post(f"/api/campaigns/{cid}/session-zero/complete")
        assert completed.status_code == 200
        scene_id = completed.json()["scene"]["id"]
        scene = await http.get(f"/api/campaigns/{cid}/scenes/{scene_id}/state")
        assert scene.status_code == 200
        names_and_ids = zip(scene.json()["participant_names"], scene.json()["participant_ids"])
        assert {pid for name, pid in names_and_ids if name == "Алекс Мор"} == {
            str(uuid5(cid, f"session-zero:npc:{n}")) for n in (0, 1)}
        assert review == []
    async with file_db.second_engine()() as obs:
        rows = list(await obs.scalars(select(Entity).where(Entity.campaign_id == str(cid))))
        npcs = [r for r in rows if r.canonical_name == "Алекс Мор"]
        assert len(npcs) == 2 and len({r.id for r in npcs}) == 2
        roles = {json.loads(r.custom_fields)["role"]: r.id for r in npcs}
        [album] = [r for r in rows if r.canonical_name == "Альбом"]
        [archive] = [r for r in rows if r.canonical_name == "Архив"]
        physical = await obs.get(Item, album.id)
        assert album.id == str(uuid5(cid, "session-zero:item:0"))
        assert physical.placement_detail == ("В левом шкафу" if conflicting_first else "В шкафу")
        assert physical.current_owner_id is None and physical.current_location_id == archive.id
        fields = json.loads(album.custom_fields)
        assert fields["responsible_character_id"] == roles["Смотритель"] != roles["Лоцман"]
        assert fields["dispatch_keeper"] is None
        assert fields["dispatch_origin"] == archive.id
        assert fields["dispatch_deadline"] == str(uuid5(cid, "session-zero:deadline:1"))


def test_reordered_or_single_ambiguous_update_never_overwrites_a_castmate():
    from app.models.session_zero_interview import SessionZeroStarterNPC
    from app.services.starter_identity import StarterRosterConflict, merge_starter_roster
    people = [SessionZeroStarterNPC(role=role, name="Алекс", name_kind="personal")
              for role in ("Курьер", "Архивист")]
    with pytest.raises(StarterRosterConflict):
        merge_starter_roster(people, [people[1]], explicit_correction=False)
    corrected = merge_starter_roster(people, [people[0]], explicit_correction=True)
    assert corrected[0] == people[0]
    assert corrected[1].role == "Архивист" and not corrected[1].present_at_start


@pytest.mark.parametrize("fields", [
    {"agreed_personal_name": "Вера", "temporary_name": True},
    {"agreed_personal_name": "Анна", "temporary_name": False},
    {"temporary_name": False},
])
def test_provisional_or_unrelated_label_cannot_claim_confirmed_homonym_exception(fields):
    from app.services.entity_identity import identity_key
    from app.services.name_identity_contract import repair_persisted_character_identity
    repaired = repair_persisted_character_identity(canonical_name="Вера", custom_fields=fields,
        role="Проводница", occupied_canonical_keys={identity_key("Вера")})
    assert repaired.canonical_name != "Вера" and repaired.needs_name


def test_item_slot_correction_preserves_siblings_and_explicitly_switches_physical_holder():
    from app.models.session_zero_interview import SessionZeroStarterItem
    from app.services.starter_item_custody import OpeningAgreementConflict, correct_starter_items
    first = SessionZeroStarterItem(canonical_name="Ключ", description="Первый ключ", held_by_player=True)
    second = SessionZeroStarterItem(canonical_name="Ключ", description="Запасной ключ", dispatch_at=1)
    with pytest.raises(OpeningAgreementConflict):
        correct_starter_items([first, second], [second])
    corrected = correct_starter_items([first, second], [
        SessionZeroStarterItem(canonical_name="Ключ", keeper_at=0),
        SessionZeroStarterItem(canonical_name="Ключ", present_at_start=False),
    ])
    assert len(corrected) == 2
    assert corrected[0].description == first.description
    assert corrected[0].keeper_at == 0 and not corrected[0].held_by_player
    assert not corrected[1].present_at_start and corrected[1].dispatch_at == 1
