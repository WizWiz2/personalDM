"""P3. Active reviews need one grounding anchor. Only changes need dependencies."""

import pytest
from pydantic import ValidationError

from app.providers.llm_provider import LLMProvider
from app.services.turn_outcome_resolver import _outcome_wire_model, _review_dependencies


def _wire():
    return _outcome_wire_model(
        1, world_threads={"thread_0": True, "thread_1": False},
        thread_sources={"thread_0": {"source": "Открыть шлюз."}, "thread_1": {"source": "Прибыл паром."}},
        world_kinds=("npc_action",), review_evidence="Открыть шлюз.\nПрибыл паром.\nДверь заперта.")


def _data(first, second):
    return dict(action_outcomes=[dict(action_index=0, resolution="auto_success",
                                      observable_outcome="Шлюз открыт.")],
                thread_reviews={"thread_0": first, "thread_1": second},
                world_move=dict(thread_id="thread_0", kind="npc_action",
                                outcome="Оператор подходит к шлюзу."))


@pytest.mark.parametrize("anchor", ["E1", "E2", "A0", "E0", "E9", "A2", "uncertain"])
def test_active_review_preserves_only_supported_world_moves(anchor):
    model = _wire()
    decision = model.model_validate(_data(anchor, "uncertain"))
    active = anchor in {"E1", "E2", "A0"}
    review = decision.thread_reviews.thread_0
    assert (review.status == "active") == active
    assert (decision.world_move is not None) == active
    assert review.evidence == (anchor if active else None)
    assert decision.thread_reviews.thread_1.status == "uncertain"
    # Legacy traces and repair still pass expanded objects.
    assert model.model_validate(decision.model_dump(mode="json")) == decision


def test_closure_still_requires_evidence_and_each_thread_keeps_its_own_catalog():
    model = _wire()
    strict = LLMProvider._strict_schema(LLMProvider._compact_schema(model.model_json_schema()))
    assert set(strict["$defs"]["WorldThreadReviews"]["required"]) == {"thread_0", "thread_1"}
    outcome = model.model_validate(_data(dict(status="resolved", evidence="A0", requires=[]), "E1"))
    assert _review_dependencies(outcome.thread_reviews.thread_0.model_dump(), 1) == [0]
    assert outcome.thread_reviews.thread_1.status == "uncertain"
    assert outcome.world_move is None
    missing = _data("A0", "uncertain")
    del missing["thread_reviews"]["thread_0"]
    with pytest.raises(ValidationError):
        model.model_validate(missing)
