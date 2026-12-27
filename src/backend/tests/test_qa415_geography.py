"""A stated position is a precondition, never permission to change rooms."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Character
from app.models.player_intent import ActionOutcomeDecision, TurnOutcomeDecision
from app.models.turn import TurnCreate
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.player_intent_interpreter import (
    PlayerIntentContractDraft,
    PlayerIntentInterpreter,
    _intent_wire_model,
    normalize_intent_draft,
)
from app.services.turn_authority_service import TurnAuthorityService
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced


def _step(kind, **fields):
    return dict(
        action_type=kind,
        actor_id="x",
        contribution_kind="world_action",
        intent="Жду на пристани.",
        evidence_quote="Жду",
        **fields,
    )


def _contract(actions, locations, catalog=None):
    parsed = _intent_wire_model([], locations).model_validate(
        {"summary": "Жду на пристани.", "actions": actions}
    )
    draft = PlayerIntentContractDraft.model_validate(parsed.model_dump())
    PlayerIntentInterpreter._check_places(draft, locations, catalog)
    return normalize_intent_draft(draft, draft.summary)


def _travel(target):
    return _step(
        "movement",
        spatial_effect="travel",
        destination_location="Пристань",
        movement_method="ordinary",
        place=str(target),
    )


def test_a_route_label_cannot_replace_an_explicit_place_id():
    pier, other = uuid4(), uuid4()
    contract = _contract(
        [_travel(pier)],
        {str(pier): "Пристань", str(other): "Гавань"},
        {str(other): {"exit_labels_from_current": ["Пристань"]}},
    )
    assert contract.actions[0].destination_location_id == pier


@pytest.mark.parametrize("kind", ["rest", "interaction"])
@pytest.mark.parametrize("travel", [False, True])
@pytest.mark.asyncio
async def test_action_at_a_named_place_needs_an_executed_route(file_db, kind, travel):
    async with file_db() as session:
        cid, scene, _, hall, pier = await _world(session)
        locations = {str(hall): "Зал", str(pier): "Пристань"}
        extra = (
            {"time_after": "morning"}
            if kind == "rest"
            else {"expected_effect": "ordinary", "spatial_effect": "local"}
        )
        local = _step(kind, required_location_id=str(pier), **extra)
        actions = ([_travel(pier)] if travel else []) + [local]
        contract = _contract(actions, locations)
        assert contract.actions[-1].required_location_id == pier
        with pytest.raises(ValidationError):
            _contract([{**local, "required_location_id": str(uuid4())}], locations)
        outcome = "Ожидание на пристани закончилось."
        decision = TurnOutcomeDecision(
            resolution="sequence",
            observable_consequences=[outcome],
            action_outcomes=[
                ActionOutcomeDecision(
                    action_index=i,
                    resolution="auto_success",
                    safe_mundane=True,
                    observable_outcome=outcome if i == len(actions) - 1 else "Выход к пристани.",
                )
                for i in range(len(actions))
            ],
        )
        plan = await ActionPlanCompiler(session).compile(cid, contract, decision)
        user = await TurnRepository(session).create(
            cid, TurnCreate(role="user", content=contract.summary, scene_id=scene)
        )
        executor = ActionSequenceExecutor(session)
        report = await executor.execute(cid, scene, user.id, plan.action_sequence)
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        await executor.mark_applied(report.sequence_id)
        await session.commit()
    async with file_db() as check:
        authority = await TurnAuthorityService(check).build(
            campaign_id=cid,
            trigger_turn_id=user.id,
            player_input=contract.summary,
            source_scene_id=scene,
            target_scene_id=report.final_scene_id,
            plan=plan,
            acting_character_id=None,
        )
        last = report.steps[-1]
        assert last.status == ("completed" if travel else "blocked")
        assert last.source_location_id == last.target_location_id == (pier if travel else hall)
        assert (outcome in authority.outcome_preview()) is travel
        assert (outcome in authority.observable_consequences) is travel
        assert (authority.scene_time == "morning") is (travel and kind == "rest")
        player = await check.get(Character, str(authority.player_character_id))
        assert player.current_location_id == str(pier if travel else hall)


def test_departure_exit_label_cannot_rebind_a_later_leg():
    pier, other = uuid4(), uuid4()
    contract = _contract(
        [_travel(pier), {**_travel(other), "place": "new"}],
        {str(pier): "Пристань", str(other): "Гавань"},
        {str(other): {"exit_labels_from_current": ["Пристань"]}},
    )
    assert contract.actions[0].destination_location_id == pier
    assert contract.actions[1].destination_location_id is None
    assert contract.actions[1].destination_location == "Пристань"


def test_short_places_bind_known_return_parent_and_local_site_only_in_this_catalog():
    from app.services.provider_request_timing import validate_structured

    pier, hall = str(uuid4()), str(uuid4())
    refs = {pier: "Зал", hall: "Зал"}
    wire = _intent_wire_model([], refs, (hall,))
    movement = {**_travel("L1"), "returns_to_earlier_scene": True}
    payload = {
        "summary": "Возвращаюсь в зал.",
        "actions": [
            movement,
            _step("rest", required_location_id="L1"),
            {**_travel("new_in:L0"), "returns_to_earlier_scene": False},
        ],
    }
    resolved = validate_structured(wire, payload)
    contract = normalize_intent_draft(
        PlayerIntentContractDraft.model_validate(resolved), payload["summary"]
    )
    assert str(contract.actions[0].destination_location_id) == hall
    assert str(contract.actions[1].required_location_id) == hall
    assert str(contract.actions[2].destination_parent_location_id) == pier
    for wrong in ("L0", "L2", "new_in:L1"):
        with pytest.raises(ValidationError):
            validate_structured(wire, {**payload, "actions": [{**movement, "place": wrong}]})
    other = _intent_wire_model([], {hall: "Зал", pier: "Зал"}, (pier,))
    assert validate_structured(other, payload)["actions"][0]["place"] == pier
