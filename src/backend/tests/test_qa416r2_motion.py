from uuid import uuid4

import pytest
from pydantic import ValidationError

from tests.test_qa220_regressions import _auth
from tests.test_qa415_repair import _judge

pytestmark = pytest.mark.interagent_contract_enforced


def test_dispatch_authorizes_only_item_motion_never_an_actor_trip():
    auth = _auth()
    item = auth.item_states[0]
    step = dict(action_type="inventory", item_operation="dispatch", item_id=str(item.item_id),
                status="completed", observable_outcome="Ключ выдан и покинул здание.")
    auth.action_sequence = {"steps": [step]}
    item.owner_id = item.owner_name = None
    text = "Ключ покинул здание."
    claim = {"sentence": "S0", "dispatched_item_id": str(item.item_id)}
    assert _judge(auth, text, location_change_claims=[claim]).verdict == "pass"
    assert _judge(auth, text + " Осип ушёл.", location_change_claims=[claim, "S1"]).verdict == "repair_required"
    assert _judge(auth, text, location_change_claims=[claim], violations=[
        {"violation_type": "invalid_movement", "sentence": "S0"}]).verdict == "repair_required"
    with pytest.raises(ValidationError):
        _judge(auth, text, location_change_claims=[dict(claim, dispatched_item_id=str(uuid4()))])
    step["status"] = "blocked"
    with pytest.raises(ValidationError):
        _judge(auth, text, location_change_claims=[claim])
