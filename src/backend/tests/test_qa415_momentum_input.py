"""P3. Carry one copy of each scheduled effect, bound by ID, without mutating telemetry."""
from copy import deepcopy
from uuid import uuid4

import pytest

from app.models.session_zero import SessionZeroUpdate
from app.services.session_zero_service import SessionZeroService
from app.services.world_momentum_service import WorldMomentumService
from tests.test_qa415_event_deadlines import DUE
from tests.test_turn_saga_world_move import _world


@pytest.mark.asyncio
async def test_same_label_deadlines_keep_distinct_effects_and_every_thread_reference(db_session):
    cid, scene, _, _, _ = await _world(db_session)
    await SessionZeroService(db_session).update(cid, SessionZeroUpdate(custom_fields={"scheduled_deadlines": [
        DUE, {**DUE, "consequence": "Открыто движение по мосту."},
        {"source": DUE["source"], "due_phase": "morning", "consequence": "Лавки открываются."},
    ]}))
    snapshot = await WorldMomentumService(db_session).snapshot(cid, scene)
    assert len(snapshot["scheduled_deadlines"]) == 3
    snapshot["automatic_deadline"] = snapshot["scheduled_deadlines"][-1]
    snapshot["sources"].append(dict(thread_id="thread_3", te2_thread_id=str(uuid4()),
        actor_id=str(uuid4()), source=DUE["source"], available_destinations=[], offscreen=False,
        waiting_for_deadline_id=snapshot["scheduled_deadlines"][1]["deadline_id"]))
    before = deepcopy(snapshot)
    from app.services.world_momentum_service import initiative_input
    compact = initiative_input(snapshot)
    assert snapshot == before
    assert [s["thread_id"] for s in compact["sources"]] == [s["thread_id"] for s in before["sources"]]
    assert compact["sources"][-1] == before["sources"][-1]
    assert compact["automatic_deadline_id"] == before["automatic_deadline"]["deadline_id"]
    assert "scheduled_deadlines" not in compact and "automatic_deadline" not in compact
    for expected, actual in zip(before["scheduled_deadlines"], compact["sources"]):
        assert {k: actual.get(k) for k in expected} == expected
