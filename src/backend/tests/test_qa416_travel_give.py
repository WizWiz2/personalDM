"""A destination occupant is a recipient candidate, never an actor at departure."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.tables import Campaign, Item
from app.models.character import CharacterCreate
from app.models.player_intent import TurnOutcomeDecision
from app.models.turn import ChatMessage
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.player_intent_interpreter import (
    PlayerIntentContractDraft, PlayerIntentInterpreter, _intent_wire_model, normalize_intent_draft,
)
from app.services.presence_service import PresenceService
from app.services.turn_intent_pipeline import TurnIntentPlanningPipeline
from tests.test_coin_merge_back import _item
from tests.test_qa223_regressions import _execute
from tests.test_qa415_geography import _step, _travel
from tests.test_qa415_presence import _success
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.product_contract


def _act(hero, item, op, **extra):
    return dict(actor_id=str(hero), action_type="inventory", contribution_kind="world_action",
                evidence_quote="Передаю пакет.", intent="Действие с пакетом.", item_id=str(item),
                inventory_operation=op, **extra)


def _freeze(data, hero, places):
    draft = PlayerIntentContractDraft.model_validate(data)
    syntax = SimpleNamespace(action_roles=[], uniform_action_role=None, information_request_only=False)
    PlayerIntentInterpreter(None, SimpleNamespace(analyze=lambda *args: syntax))._apply_ownership(
        draft, draft.summary, str(hero))
    PlayerIntentInterpreter._check_places(draft, places)
    return normalize_intent_draft(draft, draft.summary)


def test_custody_acquisition_does_not_repeat_but_reacquisition_after_release_survives():
    hero, npc, item = (str(uuid4()) for _ in range(3))
    take = _act(hero, item, "take")
    give = _act(hero, item, "give", inventory_target_id=npc)
    place = _act(hero, item, "place", item_placement_detail="на полке")
    look = dict(_step("observation", spatial_effect="local", expected_effect="ordinary"), actor_id=hero)
    draft = dict(summary="Передаю пакет.", actions=[take, place, take, take, give, look],
                 inquiries=[dict(source="inspection", question="Что вижу?", action_index=5)])
    contract = _freeze(draft, hero, {})
    assert [a.inventory_operation for a in contract.actions] == ["take", "place", "take", "give", None]
    assert contract.inquiries[0].action_index == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["accepted", "refused", "left"])
async def test_give_to_a_known_destination_occupant_is_scoped_and_rechecked(file_db, case):
    async with file_db() as session:
        cid, scene, npc, hall, pier = await _world(session)
        hero = (await session.get(Campaign, str(cid))).player_character_id
        await SceneRepository(session).add_participant(scene, npc)
        await PresenceService(session).move_to_location(cid, npc, pier, expected_origin=hall)
        unseen = await EntityRepository(session).create_character(cid, CharacterCreate(
            canonical_name="Йонас", current_location_id=pier))
        item = await _item(session, cid, "Пакет", None, location=hall)
        await session.commit()
        names, catalog = await TurnIntentPlanningPipeline(session, None)._location_catalog(cid)
        assert catalog[str(pier)]["known_occupants"] == {str(npc): "Йонас"}
        ctx = [ChatMessage(role="system", content=(
            f"Controlled character: {hero}\nPhysically present characters: Ирма [id={hero}]\n"
            f"Objects physically here: Пакет [id={item}]"))]
        wire = _intent_wire_model(ctx, names, location_catalog=catalog)
        take = _act(hero, item, "take")
        move = dict(_travel(pier), actor_id=hero)
        give = _act(hero, item, "give", inventory_target_id=str(npc))
        def parse(actions):
            return wire.model_validate(dict(summary="Беру пакет, иду на пристань и отдаю Йонасу.",
                                            actions=actions)).model_dump(mode="json")

        for wrong in ([take, give, move], [take, dict(move, place=str(hall)), give],
                      [take, move, dict(give, inventory_target_id=str(unseen.id))],
                      [dict(take, actor_id=str(npc)), move, give]):
            with pytest.raises(ValidationError):
                parse(wrong)
        contract = _freeze(parse([take, move, take, give]), hero, names)
        assert [a.inventory_operation for a in contract.actions] == ["take", None, "give"]
        assert contract.actions[-1].inventory_target_id == npc
        if case == "left":
            await PresenceService(session).move_to_location(cid, npc, hall, expected_origin=pier)
        decision = TurnOutcomeDecision(action_outcomes=[
            _success(0, "Пакет поднят."), _success(1, "Герой у воды."),
            dict(_success(2, "Йонас отказывается." if case == "refused" else "Йонас берёт пакет."),
                 npc_response="refused" if case == "refused" else "accepted")])
        report = await _execute(session, cid, scene, contract, decision)
        assert [s.status for s in report.steps[:2]] == ["completed", "completed"]
        assert report.steps[-1].status == ("completed" if case == "accepted" else "blocked")
        await ActionSequenceExecutor(session).mark_applied(report.sequence_id)
        await session.commit()
    async with file_db() as check:
        held = await check.get(Item, item)
        assert held.current_owner_id == (str(npc) if case == "accepted" else hero)
        assert held.current_location_id is None
        await ActionSequenceExecutor(check).undo_applied(report.sequence_id)
        await check.commit()
    async with file_db() as check:
        restored = await check.get(Item, item)
        assert (restored.current_owner_id, restored.current_location_id) == (None, str(hall))
