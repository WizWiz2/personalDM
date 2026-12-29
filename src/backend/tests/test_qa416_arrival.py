"""An arrival is a step reference, not its parent location or permission to teleport."""
import pytest
from pydantic import ValidationError

from app.db.tables import Character, Campaign
from app.models.player_intent import TurnOutcomeDecision
from app.models.scene_state import LocationExitCreate
from app.services.scene_state_service import SceneStateService
from tests.test_qa223_regressions import _execute
from tests.test_qa415_geography import _contract, _step, _travel
from tests.test_qa415_inline_profiles import HALLWAY
from tests.test_qa415_presence import _success
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.product_contract


def _inspect(ref):
    return _step("observation", required_location_id=ref, spatial_effect="local", expected_effect="ordinary")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["known", "new", "parent", "blocked", "second"])
async def test_inspection_uses_the_reached_room_only(file_db, case):
    async with file_db() as session:
        cid, scene, _, hall, pier = await _world(session)
        hero = (await session.get(Campaign, str(cid))).player_character_id
        locations = {str(hall): "Зал", str(pier): "Пристань"}
        with pytest.raises(ValidationError):
            _contract([_inspect("arrival")], locations)
        actions = [_travel(pier)]
        outcomes = [_success(0, "Герой вышел к воде.")]
        if case in ("new", "parent"):
            actions[0].update(place=f"new_in:{hall}", destination_location="Галерея")
            outcomes[0]["destination"] = dict(HALLWAY, action_index=0)
        if case == "blocked":
            outcomes[0] = dict(action_index=0, resolution="blocked", blocking_reason="Выход закрыт.")
        if case == "second":
            await SceneStateService(session).create_exit(cid, pier, LocationExitCreate(to_location_id=hall, label="Зал", bidirectional=True))
            actions.append(_travel(hall))
            outcomes.append(_success(1, "Герой вернулся."))
        actions.append(_inspect(str(hall) if case == "parent" else "arrival"))
        outcomes.append(_success(len(outcomes), "На перилах видна трещина."))
        contract = _contract(actions, locations)
        if case != "parent":
            assert contract.actions[-1].required_arrival_index == len(actions) - 2
        report = await _execute(session, cid, scene, contract, TurnOutcomeDecision(action_outcomes=outcomes))
        step = report.steps[-1]
        assert step.status == {"parent": "blocked", "blocked": "skipped"}.get(case, "completed")
        assert step.source_location_id == report.steps[-2].target_location_id == step.target_location_id
        if case in ("new", "parent"):
            assert step.target_location_id not in (hall, pier, None)
        await session.commit()
    async with file_db() as check:
        assert (await check.get(Character, hero)).current_location_id == str(step.target_location_id)
