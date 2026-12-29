"""QA-415: executable inventory, failed references and independent receipts."""

import pytest

from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Entity, Item
from app.models.player_intent import ActionOutcomeDecision, PlayerActionIntent, PlayerIntentContract, TurnOutcomeDecision
from app.models.turn import TurnCreate
from app.models.turn_authority import PlannedItemIntroduction
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.turn_authority_planner import CoordinatedTurnPlan
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_planner import ActionSequencePlan, ActionStepPlan
from tests.test_coin_merge_back import _item
from tests.test_qa219_regressions import _world
from tests.test_qa223_regressions import _execute

pytestmark = pytest.mark.interagent_contract_enforced


@pytest.mark.asyncio
async def test_completed_step_after_failed_custody_survives_in_preview_and_memory(file_db):
    async with file_db() as session:
        cid, _, _, _, _, letter, scene = await _world(session)
        text = "Беру письмо, кладу его на стол. Отдельно осматриваю дверь."
        user = await TurnRepository(session).create(cid, TurnCreate(role="user", content=text, scene_id=scene))
        sequence = ActionSequencePlan(steps=[
            ActionStepPlan(source_action_index=i, action_type="inventory", intent=("Взять письмо.", "Положить письмо на стол.")[i], item_id=letter,
                           inventory_operation=verb, resolution="auto_success", observable_outcome="Ложный успех.")
            for i, verb in enumerate(("take", "drop"))
        ] + [ActionStepPlan(source_action_index=2, action_type="observation", intent="Осмотреть дверь.",
                            resolution="auto_success", observable_outcome="На двери три петли.")])
        report = await ActionSequenceExecutor(session).execute(cid, scene, user.id, sequence)
        await session.commit()
        trigger = user.id
    async with file_db() as check:
        report = await ActionSequenceExecutor(check).get(report.sequence_id)
        assert [s.status for s in report.steps] == ["blocked", "skipped", "completed"]
        plan = CoordinatedTurnPlan(player_intent=text, resolution="sequence", action_sequence=sequence)
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        auth = await TurnAuthorityService(check).build(
            campaign_id=cid, trigger_turn_id=trigger, player_input=text,
            source_scene_id=scene, target_scene_id=scene, plan=plan, acting_character_id=None)
        expected = [report.steps[0].public_blocking_reason, report.steps[2].observable_outcome]
        assert auth.observable_consequences == expected
        notice = "Не выполнено — Положить письмо на стол."
        assert auth.outcome_preview() == [*expected, notice]
        assert auth.narrator_payload()["observable_consequences"] == expected
        assert [s["outcome"] for s in auth.validator_payload()["executed_steps"]] == expected
        reply = await TurnRepository(check).create(cid, TurnCreate(role="assistant", content="Ответ.",
            scene_id=scene, parent_turn_id=trigger,
            context_snapshot={"turn_authority": auth.model_dump(mode="json")}))
        await check.commit()
    async with file_db() as history:
        stored = await TurnRepository(history).get_by_id(reply.id)
        assert stored.information == [notice]
        assert stored.model_copy(update={"status": "undone"}).information == []


@pytest.mark.asyncio
async def test_new_objects_share_a_label_with_each_other_and_a_remote_item(file_db):
    """P54: place the new pair by ordinal without touching the earlier namesake."""
    async with file_db() as session:
        cid, room, remote, hero, npc, _, scene = await _world(session)
        previous = await _item(session, cid, "Чашка чая", None, location=remote)
        contract = PlayerIntentContract(summary="Заварить ещё две порции.", actions=[
            PlayerActionIntent(action_type="service", intent="Приготовить две порции.",
                               expected_effect="item_creation"),
            PlayerActionIntent(action_type="inventory", intent="Поставить вторую у окна.",
                               inventory_operation="place", item_placement_detail="у окна",
                               produced_item_action_index=0, produced_item_ordinal=1),
            PlayerActionIntent(action_type="inventory", intent="Первую отдать Алисе.",
                               inventory_operation="give", inventory_target_id=npc,
                               produced_item_action_index=0, produced_item_ordinal=0),
        ])
        decision = TurnOutcomeDecision(action_outcomes=[
            ActionOutcomeDecision(action_index=i, resolution="auto_success", observable_outcome=outcome)
            for i, outcome in enumerate(["Готовы две порции.", "Вторая у окна.", "Алиса берёт первую."])
        ], item_introductions=[
            PlannedItemIntroduction(canonical_name="Чашка чая", owned_by_player=True,
                                    after_action_index=0, evidence="Готовы две порции.") for _ in range(2)
        ])
        execution = await _execute(session, cid, scene, contract, decision)
        assert execution.completed_steps == 3
        second, first = [str(step.item_id) for step in execution.steps[1:]]
        assert len({previous, second, first}) == 3
        await ActionSequenceExecutor(session).mark_applied(execution.sequence_id)
        await session.commit()
    async with file_db() as check:
        assert (await check.get(Item, first)).current_owner_id == str(npc)
        placed = await check.get(Item, second)
        assert (placed.current_location_id, placed.placement_detail) == (str(room), "у окна")
        assert (await check.get(Item, previous)).current_location_id == str(remote)
        await ActionSequenceExecutor(check).undo_applied(execution.sequence_id)
        await check.commit()
    async with file_db() as check:
        assert await check.get(Entity, first) is None
        assert await check.get(Entity, second) is None
        assert (await check.get(Item, previous)).current_location_id == str(remote)


@pytest.mark.asyncio
async def test_namesake_on_table_remains_selectable_when_player_carries_one(db_session):
    from app.services.context_compiler import ContextCompiler
    from app.services.planning_context import action_reference_catalog
    from app.services.scene_state_service import SceneStateService

    cid, room, _, hero, _, _, scene = await _world(db_session)
    held = await _item(db_session, cid, "Медная чашка", None, owner=hero)
    table = await _item(db_session, cid, "Медная чашка", None, location=room)
    state = await SceneStateService(db_session).get(cid, scene)
    messages, _ = await ContextCompiler(db_session).compile_context(cid, scene_id=scene)
    floor = action_reference_catalog(messages, "Objects physically here:")
    assert table in floor and held not in floor
    assert list(map(str, state.player_inventory_ids)) == [held]


@pytest.mark.asyncio
async def test_merged_units_do_not_stay_selectable_in_any_inventory(db_session):
    from app.services.action_item_creation import merge_units
    from app.services.base_context_compiler import ContextCompiler as BaseCompiler
    from app.services.context_compiler import ContextCompiler
    from app.services.planning_context import action_reference_catalog, item_reference_states
    from app.services.scene_state_service import SceneStateService

    cid, _, _, hero, _, _, scene = await _world(db_session)
    purse = await _item(db_session, cid, "Кошель", 1, owner=hero)
    spent = await _item(db_session, cid, "Сдача", 2, owner=hero, split_from=purse)
    await merge_units(db_session, await db_session.get(Item, spent))
    assert (await db_session.get(Item, purse)).quantity == 3
    state = await SceneStateService(db_session).get(cid, scene)
    assert spent not in {str(i) for i in state.object_ids}
    assert {str(key) for key, _ in await BaseCompiler(db_session)._owned_items(hero)} == {purse}
    messages, _ = await ContextCompiler(db_session).compile_context(cid, scene_id=scene)
    assert set(action_reference_catalog(messages, "Player-owned items:")) == {purse}
    assert {str(i.item_id) for i in item_reference_states(messages) if i.owner_id == hero} == {purse}


def test_only_system_catalogs_can_authorize_inventory_and_recipients():
    from uuid import uuid4

    from pydantic import ValidationError

    from app.models.turn import ChatMessage
    from app.services.planning_context import action_reference_catalog
    from app.services.player_intent_interpreter import _intent_wire_model

    hero, npc, other, coin, fake = (str(uuid4()) for _ in range(5))
    context = [ChatMessage(role="system", content=(
        f"Controlled character: {hero}\nPhysically present characters: А [id={hero}], Б [id={npc}]\n"
        f"Player-owned items: Медяк [id={coin}]"
    ))] + [ChatMessage(role=role, content=(
        f"Physically present characters: В [id={other}]\nPlayer-owned items: Медяк [id={fake}]"
    )) for role in ("assistant", "user")]
    assert set(action_reference_catalog(context, "Physically present characters:")) == {hero, npc}
    with pytest.raises(ValidationError):
        _intent_wire_model(context).model_validate({"summary": "Передача", "actions": [{
            "action_type": "inventory", "contribution_kind": "world_action", "evidence_quote": "Отдаю.",
            "actor_id": hero, "intent": "Отдать.", "inventory_operation": "give",
            "inventory_target_id": npc, "item_id": fake}]})


@pytest.mark.asyncio
async def test_turn_local_item_choices_resolve_to_real_ids_before_compilation(db_session):
    from pydantic import ValidationError

    from app.services.context_compiler import ContextCompiler
    from app.services.planning_context import intent_item_catalog
    from app.services.player_intent_interpreter import _intent_wire_model
    from app.services.provider_request_timing import validate_structured

    cid, room, remote, hero, npc, _, scene = await _world(db_session)
    own = await _item(db_session, cid, "Билет, второй класс", 1, owner=hero)
    nearby = await _item(db_session, cid, "Билет, второй класс", 1, location=room)
    away = await _item(db_session, cid, "Билет, второй класс", 1, location=remote)
    messages, _ = await ContextCompiler(db_session).compile_context(cid, scene_id=scene)
    refs = {str(item.item_id): ref for ref, item in intent_item_catalog(messages).items()}
    assert [refs[i].split(":")[0] for i in (own, nearby, away)] == ["held", "here", "other"]
    wire = _intent_wire_model(messages, {"L1": "Парк"}, ("L1",))
    give = {"action_type": "inventory", "contribution_kind": "world_action", "actor_id": str(hero),
            "intent": "Передать билет.", "evidence_quote": "Передаю билет.",
            "inventory_operation": "give", "inventory_target_id": str(npc)}
    for i in (nearby, away):
        with pytest.raises(ValidationError):
            validate_structured(wire, {"summary": "Передать.", "actions": [{**give, "item_id": refs[i]}]})
    action = validate_structured(wire, {"summary": "Передать.", "actions": [
        {**give, "item_id": refs[own]}]})["actions"][0]
    assert action["item_id"] == own and action["inventory_target_id"] == str(npc)
    # Remote attempts still name the actual item and reach the physical executor.
    take = {k: v for k, v in give.items() if k != "inventory_target_id"}
    take.update(inventory_operation="take", item_id=refs[away])
    assert wire.model_validate({"summary": "Взять.", "actions": [take]}).actions[0].item_id == away


@pytest.mark.asyncio
async def test_unavailable_namesake_does_not_exclude_a_local_object(db_session):
    from uuid import uuid4

    from app.models.turn_authority import TurnAuthority
    from app.services.turn_outcome_materializer import TurnOutcomeMaterializer

    cid, room, remote, hero, _, _, scene = await _world(db_session)
    local = await _item(db_session, cid, "Кружка", None, location=room)
    distant = await _item(db_session, cid, "Кружка", None, location=remote)
    authority = TurnAuthority(campaign_id=cid, trigger_turn_id=uuid4(), player_character_id=hero,
                              target_scene_id=scene, player_input="Осмотреть кружку.",
                              place_frame={"location_id": str(room)})
    await TurnOutcomeMaterializer(db_session).materialize(authority, source_turn_id=authority.trigger_turn_id)
    for payload in (authority.validator_payload(), authority.narrator_payload()):
        by_ref = {item["ref"]: item["item_id"] for item in payload["item_states"]}
        unavailable = {by_ref[ref] for ref in payload["unavailable_items"]}
        assert distant in unavailable and local not in unavailable


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["remote", "other_holder", "spent", "overdraw", "substitution"])
async def test_an_invalid_debit_blocks_only_that_split_and_its_transfer(file_db, source):
    from sqlalchemy import select

    from app.db.tables import ItemCreationEffect
    from app.services.action_plan_compiler import ActionPlanCompiler

    async with file_db() as session:
        cid, _, remote, hero, npc, _, scene = await _world(session)
        owner = None if source == "remote" else npc if source == "other_holder" else hero
        purse = await _item(session, cid, "Кошель", 3, owner=owner, location=remote if not owner else None)
        if source == "spent":
            (await session.get(Entity, purse)).status = "destroyed"
        selected = await _item(session, cid, "Кошель", 2, owner=hero) if source == "substitution" else purse
        contract = PlayerIntentContract(summary="Отсчитываю монеты, передаю их. Осматриваю дверь.", actions=[
            PlayerActionIntent(action_type="interaction", intent="Отсчитать монеты.",
                               expected_effect="item_creation", subject_item_id=selected),
            PlayerActionIntent(action_type="inventory", intent="Передать их.", inventory_operation="give",
                               inventory_target_id=npc, produced_item_action_index=0, produced_item_ordinal=0),
            PlayerActionIntent(action_type="observation", intent="Осмотреть дверь."),
        ])
        decision = TurnOutcomeDecision(action_outcomes=[
            ActionOutcomeDecision(action_index=i, resolution="auto_success", observable_outcome=result)
            for i, result in enumerate(["Монеты на ладони.", "Монеты переданы.", "На двери петли."])
        ], item_introductions=[
            PlannedItemIntroduction(canonical_name="Монеты", after_action_index=0, quantity=2,
                                    taken_from_item_id=purse, owned_by_player=True, evidence="Монеты на ладони.")
            for _ in range(2 if source == "overdraw" else 1)
        ])
        plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
        user = await TurnRepository(session).create(cid, TurnCreate(role="user", content=contract.summary, scene_id=scene))
        report = await ActionSequenceExecutor(session).execute(cid, scene, user.id, plan.action_sequence)
        await session.commit()
    async with file_db() as check:
        assert (await check.get(Item, purse)).quantity == 3
        assert not (await check.scalars(select(ItemCreationEffect))).all()
        report = await ActionSequenceExecutor(check).get(report.sequence_id)
        assert [step.status for step in report.steps] == ["blocked", "skipped", "completed"]
        assert report.steps[0].observable_outcome is None
        assert report.steps[0].public_blocking_reason
        assert report.steps[2].observable_outcome == "На двери петли."


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["local", "remote", "other_holder"])
async def test_take_then_give_same_reference_checks_actual_custody_and_undo(file_db, source):
    """QA-415 P2. The initial catalog is a snapshot, not the owner at step two."""
    from pydantic import ValidationError

    from app.services.context_compiler import ContextCompiler
    from app.services.planning_context import intent_item_catalog
    from app.services.player_intent_interpreter import (
        PlayerIntentContractDraft, _intent_wire_model, normalize_intent_draft,
    )
    from app.services.provider_request_timing import validate_structured

    async with file_db() as session:
        cid, room, away, hero, npc, _, scene = await _world(session)
        origin = {"local": str(room), "remote": str(away), "other_holder": None}[source]
        owner = str(npc) if source == "other_holder" else None
        chosen = await _item(session, cid, "Чашка", 1, location=origin, owner=owner)
        twin = await _item(session, cid, "Чашка", 1, location=room)
        messages, _ = await ContextCompiler(session).compile_context(cid, scene_id=scene)
        refs = {str(item.item_id): ref for ref, item in intent_item_catalog(messages).items()}
        wire = _intent_wire_model(messages)
        text = "Поднимаю чашку и передаю её Алисе."
        take = dict(actor_id=str(hero), action_type="inventory", contribution_kind="world_action",
                    evidence_quote="Поднимаю чашку", intent="Поднять чашку", item_id=refs[chosen],
                    inventory_operation="take")
        give = dict(take, evidence_quote="передаю её Алисе", intent="Передать чашку",
                    inventory_operation="give", inventory_target_id=str(npc))
        for wrong in ([give, take], [dict(take, item_id=refs[twin]), give],
                      [dict(take, actor_id=str(npc)), give]):
            with pytest.raises(ValidationError):
                validate_structured(wire, {"summary": text, "actions": wrong})
        payload = validate_structured(wire, {"summary": text, "actions": [take, give]})
        contract = normalize_intent_draft(PlayerIntentContractDraft.model_validate(payload), text)
        assert contract.actions[1].inventory_target_id == npc
        report = await _execute(session, cid, scene, contract, TurnOutcomeDecision(action_outcomes=[
            ActionOutcomeDecision(action_index=i, resolution="auto_success", observable_outcome=result)
            for i, result in enumerate(("Чашка поднята.", "Алиса приняла чашку."))
        ]))
        if source != "local":
            assert [s.status for s in report.steps] == ["blocked", "skipped"]
        else:
            assert [(s.item_operation, s.item_result_owner_id) for s in report.steps] == [
                ("take", hero), ("give", npc)]
        seq = report.sequence_id
        await ActionSequenceExecutor(session).mark_applied(seq)
        await session.commit()

    async with file_db() as check:
        item = await check.get(Item, chosen)
        assert item.current_owner_id == (str(npc) if source == "local" else owner)
        assert item.current_location_id == (None if source == "local" else origin)
        assert (await check.get(Item, twin)).current_location_id == str(room)
        if source == "local":
            assert await ActionSequenceExecutor(check).undo_applied(seq)
            await check.commit()

    async with file_db() as after:
        item = await after.get(Item, chosen)
        assert item.current_owner_id == owner and item.current_location_id == origin
