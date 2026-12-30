"""QA416R6 snapshot: admin rebuild must never delete canonical events to replay projections."""
import pytest
from sqlalchemy import select

from app.db.truth_engine_table import FluentAssertion, TruthEventEffect, TruthEventRecord
from app.services.campaign_archive import CampaignArchiveService
from app.services.truth_engine import WorldReducer
from tests.test_truth_engine_foundation import _world, _semantic_type, _set_fluent


@pytest.mark.asyncio
async def test_verified_rebuild_keeps_canonical_events_effects_and_supersession(
    file_db, tmp_path, monkeypatch,
):
    monkeypatch.setattr("app.services.campaign_archive.settings.DATABASE_URL",
                        f"sqlite+aiosqlite:///{tmp_path}/campaign.db")
    monkeypatch.setattr("app.services.campaign_archive.settings.DATA_DIR", str(tmp_path))
    async with file_db() as s:
        cid, (subject, _, _) = await _world(s)
        slot = await _semantic_type(s, cid, kind="fluent", cardinality="single")
        reducer = WorldReducer(s)
        first = await reducer.append_and_reduce(cid, _set_fluent("a", subject, slot, "v1"))
        second = await reducer.append_and_reduce(cid, _set_fluent("b", subject, slot, "v2"))
        await s.commit()
        before = await projection(s)
        report = await CampaignArchiveService(s).rebuild_canon(cid, apply=True)
        assert report["verified"] and report["applied"] and not report["verification_differences"]

    async with file_db() as reader:
        assert before == await projection(reader)
        events, effects, assertions = before
        assert [v[0] for v in events] == [str(first.event_id), str(second.event_id)]
        assert len(effects) == len(assertions) == 2
        assert {v[-1] for v in assertions} == {None, str(second.event_id)}


async def projection(s):
    return [
        (await s.execute(select(
            TruthEventRecord.event_id, TruthEventRecord.status, TruthEventRecord.sequence
        ).order_by(TruthEventRecord.sequence))).tuples().all(),
        (await s.execute(select(
            TruthEventEffect.id, TruthEventEffect.event_id, TruthEventEffect.payload_json
        ).order_by(TruthEventEffect.id))).tuples().all(),
        (await s.execute(select(
            FluentAssertion.id, FluentAssertion.value_json, FluentAssertion.valid_from_event_id,
            FluentAssertion.is_current, FluentAssertion.valid_until_event_id,
        ).order_by(FluentAssertion.id))).tuples().all(),
    ]
