from uuid import uuid4

import pytest

from app.db.tables import Item
from app.models.player_intent import PlayerIntentContract, TurnOutcomeDecision
from app.services.item_state_authority import load_item_states
from app.services.turn_outcome_resolver import _outcome_wire_model
from app.providers.llm_provider import LLMProvider
from tests.test_qa219_regressions import _world
from tests.test_qa223_regressions import _execute

pytestmark = pytest.mark.product_contract


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["paraphrase", "substitution", "unbound"])
async def test_optional_offer_cannot_replace_frozen_give_or_abort_other_actions(db_session, case):
    cid, _, _, hero, npc, item, scene = await _world(db_session)
    held = await db_session.get(Item, str(item))
    held.current_owner_id, held.current_location_id = str(hero), None
    text = "Передаю письмо на хранение."
    act = dict(action_type="inventory", inventory_operation="give", item_id=item,
               inventory_target_id=npc, intent=text)
    if case == "unbound":
        act = dict(action_type="service", intent="Спрашиваю об условиях.")
    contract = PlayerIntentContract(summary=text, actions=[
        dict(action_type="observation", intent="Осматриваю стол."), act])
    d = TurnOutcomeDecision(action_outcomes=[
        dict(action_index=0, resolution="auto_success", observable_outcome="Стол пуст."),
        dict(action_index=1, resolution="auto_success", observable_outcome="Письмо принято.", npc_response="accepted")],
        player_item_handoffs=[dict(item_id=item, recipient_id=uuid4() if case=="substitution" else npc,
            after_action_index=1, offer_evidence=text if case=="substitution" else "Я отдаю письмо.",
            evidence="Письмо принято.")])
    report = await _execute(db_session, cid, scene, contract, d)
    assert report.steps[0].status == "completed" and len(report.steps)==2
    assert held.current_owner_id == str(hero if case=="unbound" else npc)
    assert report.steps[-1].status == ("blocked" if case=="unbound" else "completed")
    if case != "unbound":
        assert report.steps[-1].item_result_owner_id == npc
        model = _outcome_wire_model(2, handoff_states=await load_item_states(db_session,cid),
                                    controlled_id=str(npc), present_ids={str(hero),str(npc)},
                                    frozen_gives={str(item)})
        assert "player_item_handoffs" not in LLMProvider._compact_schema(model.model_json_schema())["properties"]
