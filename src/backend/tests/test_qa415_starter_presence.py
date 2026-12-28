"""Direct Session Zero must establish the cast before the first turn, by ID."""
import pytest


def _setup(client, **custom):
    cid = client.post("/api/campaigns", json={"name": "Архив"}).json()["id"]
    url = f"/api/campaigns/{cid}"
    place = client.post(f"{url}/locations", json={"canonical_name": "Читальный зал"}).json()["id"]
    hero = client.post(f"{url}/characters", json={"canonical_name": "Лина"}).json()["id"]
    npc = client.post(f"{url}/characters", json={"canonical_name": "Архивариус"}).json()["id"]
    setup = client.put(f"{url}/session-zero", json={
        "starting_situation": "Архивариус здесь. Курьер обещал доставить письмо.",
        "starting_location_id": place, "player_character_id": hero, "custom_fields": custom,
    })
    assert setup.status_code == 200, setup.text
    return url, place, hero, npc


def test_direct_start_binds_only_the_selected_character_before_turn_one(client):
    url, place, hero, npc = _setup(client)
    other = client.post(f"{url}/characters", json={"canonical_name": "Курьер"}).json()["id"]
    for _ in range(2):
        completed = client.post(f"{url}/session-zero/complete", json={"starter_npc_ids": [npc]})
        assert completed.status_code == 200, completed.text
        scene_id = completed.json()["scene"]["id"]
        ids = client.get(f"/api/scenes/{scene_id}/participants").json()
        assert sorted(ids) == sorted([hero, npc])
        assert client.get(f"/api/characters/{npc}").json()["current_location_id"] == place
        assert client.get(f"/api/characters/{other}").json()["current_location_id"] is None


@pytest.mark.parametrize("selection", [{}, {"starter_npc_ids": []}])
def test_prose_alone_never_materializes_a_participant(client, selection):
    url, _, hero, _ = _setup(client)
    completed = client.post(f"{url}/session-zero/complete", json=selection)
    assert completed.status_code == 200, completed.text
    scene_id = completed.json()["scene"]["id"]
    assert client.get(f"/api/scenes/{scene_id}/participants").json() == [hero]


@pytest.mark.parametrize("case", ["foreign", "elsewhere", "hero", "location", "duplicate", "confirmed_interview"])
def test_invalid_starting_cast_rolls_back_the_whole_start(client, case):
    custom = {}
    if case == "confirmed_interview":
        custom["session_zero_interview"] = {"draft": {"world": {
            "starter_presence_confirmed": True, "starter_npcs": [],
        }}}
    url, place, hero, npc = _setup(client, **custom)
    if case == "foreign":
        bad = _setup(client)[3]
    elif case == "elsewhere":
        second = client.post(f"{url}/locations", json={"canonical_name": "Улица"}).json()["id"]
        bad = client.post(f"{url}/characters", json={
            "canonical_name": "Курьер", "current_location_id": second,
        }).json()["id"]
    else:
        bad = {"hero": hero, "location": place}.get(case, npc)
    ids = [npc] if case == "confirmed_interview" else [npc, bad]
    result = client.post(f"{url}/session-zero/complete", json={"starter_npc_ids": ids})
    assert result.status_code == 400, result.text
    setup = client.get(f"{url}/session-zero").json()
    assert setup["status"] != "completed" and setup["current_scene_id"] is None
    assert client.get(f"/api/characters/{npc}").json()["current_location_id"] is None
    if case == "elsewhere":
        assert client.get(f"/api/characters/{bad}").json()["current_location_id"] == second
