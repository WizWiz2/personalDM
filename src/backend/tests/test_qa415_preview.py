"""QA-415 / D-28: a polling gap must not erase the server-side preview."""

import json
import runpy
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db.tables import Turn
from app.services import provisional_narration as preview
from app.services.playtest_trace import PlaytestTraceService
from app.services.authority_narration_pipeline import (
    AuthorityNarrationPipeline,
    AuthorityNarrationResult,
)
from tests.test_turn_saga_world_move import _play, _seams, _world

pytestmark = pytest.mark.interagent_contract_enforced


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "changed", "missing", "replaced"])
async def test_preview_survives_cleanup_and_is_counted_without_polling(
    file_db, tmp_path, monkeypatch, mode
):
    async with file_db() as session:
        cid, scene, npc, _, pier = await _world(session)
    _seams(monkeypatch, npc, pier)
    final = "Йонас кивает. Он уже у пристани."
    opening = "Йонас кивает."

    async def generate(self, **kw):
        key = kw["trigger_turn_id"]
        preview.publish_outcome(key, ["Кивок."])
        unrelated = uuid4()
        preview.publish(unrelated, "Другая игра.")
        preview.clear(unrelated)
        if mode != "missing":
            preview.publish(key, opening if mode != "replaced" else "Он молчит.")
            preview.publish(key, final if mode != "changed" else opening + " Он стоит.")
        return AuthorityNarrationResult(text=final, telemetry={})

    monkeypatch.setattr(AuthorityNarrationPipeline, "generate", generate)
    assert final in await _play(file_db, cid, scene)
    async with file_db() as check:
        assistant = (
            await check.execute(
                select(Turn).where(Turn.campaign_id == str(cid), Turn.role == "assistant")
            )
        ).scalar_one()
        preview.clear(assistant.parent_turn_id)
        context = json.loads(assistant.context_snapshot)
        timings = context["stage_timings"]
        assert 0 <= timings["provisional_outcome_ms"] <= timings["total_before_publication_ms"]
        if mode == "missing":
            assert "provisional_text_ms" not in timings
        else:
            assert (
                timings["provisional_outcome_ms"]
                <= timings["provisional_text_ms"]
                <= timings["total_before_publication_ms"]
            )
        delivery = context["server_preview"]
        trace = PlaytestTraceService._trace_from_snapshot(
            {
                "turns": [
                    {
                        "id": assistant.id,
                        "role": "assistant",
                        "content": final,
                        "context_snapshot": context,
                    }
                ]
            },
            assistant.id,
        )
        assert trace["timing"]["stage_timings"] == timings
        assert trace["timing"]["server_preview"] == delivery
        if mode == "success":
            assert delivery["first_chars"] == len(opening)
            assert delivery["last_chars"] == len(final)
        assert delivery["prefix_preserved"] is (None if mode == "missing" else mode == "success")
    metrics = runpy.run_path(str(Path(__file__).resolve().parents[3] / "scripts/soak_metrics.py"))[
        "metrics"
    ]
    report = metrics(tmp_path / "campaign.db", str(cid))
    bucket = {"success": "preserved", "missing": "missing"}.get(mode, "changed")
    assert report["server_preview"] == {bucket: 1}


def test_old_turns_do_not_count_as_missed_previews():
    performance = runpy.run_path(
        str(Path(__file__).resolve().parents[3] / "scripts/soak_metrics.py")
    )["_performance"]
    report = performance(
        [
            {"content": "Уже вечер.", "context_snapshot": "{}"},
            {"content": "", "context_snapshot": "{}"},
        ],
        [],
        [],
    )
    assert report["server_preview"] == {"unmeasured": 1}


def test_first_text_timing_is_fixed_across_extensions(monkeypatch):
    from app.services.turn_performance import PerformanceTrace

    trace = PerformanceTrace(started=10)
    clock = iter([10.25, 10.5, 11])
    monkeypatch.setattr("app.services.turn_performance.perf_counter", lambda: next(clock))
    trace.record_preview("provisional_outcome_ms")
    trace.record_preview("provisional_text_ms", text="А.")
    trace.record_preview("provisional_text_ms", text="А. Б.", previous="А.")
    assert trace.snapshot(now=12)["preview_timings"] == {
        "provisional_outcome_ms": 250,
        "provisional_text_ms": 500,
    }
