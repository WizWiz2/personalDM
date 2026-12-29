import json
import runpy
from pathlib import Path
from uuid import UUID

import pytest

from app.db.tables import GenerationRun, PostTurnJob
from app.services.llm_usage_tracker import (
    close_usage_context,
    record_provider_telemetry,
    set_usage_context,
)
from tests.test_post_turn_scheduling import create_turn_fixture


@pytest.mark.asyncio
async def test_soak_includes_background_retries_and_keeps_unknown_cost(file_db, tmp_path):
    metrics = runpy.run_path(str(Path(__file__).resolve().parents[3] / "scripts/soak_metrics.py"))[
        "metrics"
    ]
    async with file_db() as session:
        campaign, assistant = await create_turn_fixture(session)
        assistant.context_snapshot = json.dumps(
            {
                "turn_planner": {"telemetry": {"outcome_owner": "pending_choice"}},
                "stage_timings": {"barrier_wait_ms": 12, "planning_ms": 170},
            }
        )
        run = GenerationRun(
            campaign_id=campaign.id,
            user_turn_id=assistant.parent_turn_id,
            assistant_turn_id=assistant.id,
            status="completed",
            created_at=assistant.created_at,
        )
        session.add_all(
            [
                run,
                PostTurnJob(
                    campaign_id=campaign.id,
                    assistant_turn_id=assistant.id,
                    job_type="memory_scribe",
                    status="completed",
                ),
            ]
        )
        await session.commit()
        token = set_usage_context(
            campaign_id=UUID(campaign.id),
            user_turn_id=UUID(assistant.parent_turn_id),
            assistant_turn_id=UUID(assistant.id),
            bind=session.bind,
        )
        try:
            await record_provider_telemetry(
                {
                    "model": "gpt-5.6-luna",
                    "transport": "chatgpt_responses",
                    "model_role": "scribe",
                    "status": "structured_error",
                    "attempts": [
                        {"usage": {"input_tokens": 21, "output_tokens": 5}},
                        {"status": "error"},
                    ],
                }
            )
        finally:
            await close_usage_context(token)
    report = metrics(tmp_path / "campaign.db")
    assert report["estimated_usd"] is None and report["blocks"][0]["usd_per_run"] is None
    assert report["blocks"][0]["input_per_run"] == 21
    assert report["roles"]["scribe"]["requests"] == 2
    assert report["roles"]["scribe"]["retries"] == 1
    assert report["roles"]["scribe"]["statuses"] == {"structured_error": 1}
    assert report["outcome_paths"] == {"pending_choice": 1}
    assert report["timings"]["barrier_wait_ms"]["p50"] == 12
    assert report["jobs"]["memory_scribe"] == {"completed": 1}


def test_soak_separates_planner_phases_and_reports_missing_durations():
    performance = runpy.run_path(str(Path(__file__).resolve().parents[3] / "scripts/soak_metrics.py"))["_performance"]
    audit = {
        "intent_audit": [{"phase": "intent_generation", "telemetry": {"duration_ms": 80}},
                         {"phase": "semantic_ownership"}],
        "outcome_audit": [{"phase": "outcome", "telemetry": {"duration_ms": 70}},
                          {"phase": "outcome", "telemetry": {"duration_ms": 30}},
                          {"phase": "destination_profiles"}],
    }
    turns = [{"context_snapshot": json.dumps({"turn_planner": {"telemetry": audit}})},
             {"context_snapshot": "{}"}]
    assert performance(turns, [], [])["active_planner_calls_ms"] == {
        "intent_generation": {"n": 1, "missing": 0, "p50": 80, "p95": 80},
        "outcome": {"n": 1, "missing": 0, "p50": 70, "p95": 70},
        "outcome_repeat": {"n": 1, "missing": 0, "p50": 30, "p95": 30},
        "destination_profiles": {"n": 0, "missing": 1, "p50": None, "p95": None},
    }
