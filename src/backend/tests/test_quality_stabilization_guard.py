from __future__ import annotations

from app.services.quality_stabilization_guard import _PLANNER_CALL_BUDGET


def test_planner_budget_makes_30_call_cascade_impossible() -> None:
    assert _PLANNER_CALL_BUDGET == 12
    assert _PLANNER_CALL_BUDGET < 30
