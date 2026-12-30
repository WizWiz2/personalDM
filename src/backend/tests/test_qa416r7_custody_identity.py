"""R6 att9: a namesake at a destination is not a transfer authority by name alone."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.tables import Campaign, Entity, Item
from app.models.character import CharacterCreate
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from tests.test_qa415_meetings import Router
from app.models.turn import ChatMessage
from app.models.turn_authority import CastPerson, TurnAuthority
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.player_intent_interpreter import PlayerIntentInterpreter
from app.services.presence_service import PresenceService
from app.services.turn_authority_validator import TurnAuthorityValidator, findings_model
from app.services.turn_intent_pipeline import TurnIntentPlanningPipeline
from tests.test_coin_merge_back import _item
from tests.test_qa223_regressions import _execute
from tests.test_qa415_geography import _travel
from tests.test_qa415_presence import _success
from tests.test_qa416_travel_give import _act
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.product_contract


async def _interpret(ctx, text, actions, places, catalog):
    syntax = SimpleNamespace(action_roles=[], uniform_action_role=None, information_request_only=False)
    analyzer = SimpleNamespace(stated_acts=lambda _: (), analyze=lambda *_: syntax)
    return await PlayerIntentInterpreter(Router(summary=text, actions=actions), analyzer).interpret(
        SimpleNamespace(), ctx, text, location_references=places, location_catalog=catalog)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["correct", "swapped", "unqualified", "unknown", "disagreed", "refused"])
async def test_namesake_transfer_after_travel(file_db, mode):
    async with file_db() as s:
        cid, scene, doctor, home, pier = await _world(s)
        hero = (await s.get(Campaign, str(cid))).player_character_id
        other = await EntityRepository(s).create_character(cid, CharacterCreate(
            canonical_name="Мартын Соколов", current_location_id=home))
        cook = other.id
        for pid, role in ((doctor, "корабельный врач"), (cook, "корабельный повар")):
            e = await s.get(Entity, str(pid))
            e.canonical_name = "Мартын Соколов"
            e.custom_fields = json.dumps({"role":role}, ensure_ascii=False)
            await SceneRepository(s).add_participant(scene, pid)
            await PresenceService(s).move_to_location(cid, pid, pier, expected_origin=home)
        bag = await _item(s, cid, "Мешок", None, owner=hero)
        await s.commit()
        names, cat = await TurnIntentPlanningPipeline(s, None)._location_catalog(cid)
        ctx = [ChatMessage(role="system", content=(
            f"Controlled character: {hero}\nPhysically present characters: Ирма [id={hero}]\n"
            f"Player-owned items: Мешок [id={bag}]"))]
        turn = "Иду на пристань и отдаю мешок повару Мартыну Соколову."
        target = str(doctor if mode in {"swapped", "unqualified"} else cook) if mode != "unknown" else "unresolved"
        give = _act(hero, bag, "give", inventory_target_id=target,
                    **({} if mode == "unqualified" else {"inventory_target_role":
                        "корабельный повар" if mode != "unknown" else None}))
        give.update(evidence_quote=turn, intent="Вручить мешок повару Мартыну Соколову")
        contract = await _interpret(ctx, turn, [dict(_travel(pier), actor_id=hero), give], names, cat)
        draft = dict(action_outcomes=[
            _success(0, "Ирма у воды."), dict(_success(1, "Врач принимает мешок."),
            npc_response="refused" if mode == "refused" else "accepted")],
            observable_consequences=["Врач принимает мешок."])
        if contract.actions[1].inventory_target_role:
            draft["custody_review"] = {"A1": mode != "disagreed"}
        decision = await TurnOutcomeResolver(Router(**draft)).resolve(
            SimpleNamespace(), ctx, turn, contract, known_places=names,
            known_cast={str(doctor): "Мартын Соколов", str(cook): "Мартын Соколов"})
        report = await _execute(s, cid, scene, contract, decision)
        assert [step.status for step in report.steps] == ["completed", "completed" if mode == "correct" else "blocked"]
        if mode == "correct":
            assert "корабельный повар" in report.steps[-1].observable_outcome
            assert report.steps[-1].item_result_owner_id == cook
        await ActionSequenceExecutor(s).mark_applied(report.sequence_id)
        await s.commit()
    async with file_db() as s:
        assert (await s.get(Item, bag)).current_owner_id == (str(cook) if mode == "correct" else hero)
        await ActionSequenceExecutor(s).undo_applied(report.sequence_id)
        await s.commit()
    async with file_db() as s:
        assert (await s.get(Item, bag)).current_owner_id == hero


@pytest.mark.parametrize("operation,side", [("give","recipient"), ("receive","giver")])
def test_claiming_other_namesake_in_prose_fails_even_with_no_generic_conflict(operation, side):
    doctor, cook, hero, bag = [uuid4() for _ in range(4)]
    auth = TurnAuthority(campaign_id=uuid4(), trigger_turn_id=uuid4(), player_input="Передача мешка.",
        player_character_id=hero, physical_cast=[CastPerson(id=doctor,name="Мартын",role="врач"),
        CastPerson(id=cook,name="Мартын",role="повар")], action_sequence={"steps":[{
            "action_type":"inventory","status":"completed","item_operation":operation,"item_name":"Мешок",
            "item_id":str(bag),"item_previous_owner_id":str(cook if side == "giver" else hero),
            "item_result_owner_id":str(cook if side == "recipient" else hero)}]})
    prose = "Врач принимает мешок." if side == "recipient" else "Врач отдаёт мешок."
    wire = findings_model(auth, prose)
    for ref, verdict in [("C0","repair_required"),(None,"repair_required"),("C1","pass")]:
        parsed = wire.model_validate(dict(physical_people=[],custody_rendering={"T0":[dict(sentence="S0",cast_ref=ref)]}))
        result = TurnAuthorityValidator._interpret(auth, prose, parsed.model_dump())
        assert result.verdict == verdict


@pytest.mark.asyncio
@pytest.mark.parametrize("matched", [True, False])
async def test_addressed_take_is_also_a_transfer_when_hero_owns_the_item(db_session, matched):
    cid, scene, doctor, home, _ = await _world(db_session)
    hero = (await db_session.get(Campaign, str(cid))).player_character_id
    cook = (await EntityRepository(db_session).create_character(cid, CharacterCreate(
        canonical_name="Мартын", current_location_id=home))).id
    for person, role in ((doctor, "врач"), (cook, "повар")):
        entity = await db_session.get(Entity, str(person))
        entity.canonical_name = "Мартын"
        entity.custom_fields = json.dumps({"role":role}, ensure_ascii=False)
        await SceneRepository(db_session).add_participant(scene, person)
    bag = await _item(db_session, cid, "Мешок", None, owner=hero)
    await db_session.flush()
    names, cat = await TurnIntentPlanningPipeline(db_session, None)._location_catalog(cid)
    ctx = [ChatMessage(role="system", content=(
        f"Controlled character: {hero}\nPhysically present characters: Ирма [id={hero}], "
        f"Мартын [id={cook}], Мартын [id={doctor}]\nPlayer-owned items: Мешок [id={bag}]"))]
    turn = "Прошу повара взять у меня мешок."
    action = _act(cook if matched else doctor, bag, "take", inventory_actor_role="повар")
    action.update(evidence_quote=turn, intent=turn)
    contract = await _interpret(ctx, turn, [action], names, cat)
    decision = await TurnOutcomeResolver(Router(action_outcomes=[
        dict(_success(0, "Врач забирает мешок."), npc_response="accepted")], custody_review={"A0":True}
    )).resolve(SimpleNamespace(), ctx, turn, contract)
    report = await _execute(db_session, cid, scene, contract, decision)
    assert report.steps[0].status == ("completed" if matched else "blocked")
    assert (await db_session.get(Item, bag)).current_owner_id == (str(cook) if matched else hero)


def test_same_or_absent_role_is_not_a_discriminator():
    from app.services.custody_identity import namesake_roles
    assert namesake_roles({"a":"Alex Mor","b":"Alex  Mor","c":"Элла"},
                          {"a":"Повар", "b":"повар"}) == {"a": None, "b": None}
    assert namesake_roles({"a":"Мартын", "b":"мартын"}, {"b":"врач"}) == {"a":None, "b":"врач"}
