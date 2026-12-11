"""A sentence that fails mid-stream is repaired while the narrator keeps writing (roadmap P1.5b)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.models.turn import ChatMessage
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline
from app.services.turn_authority_validator import TurnAuthorityValidator
from tests.test_four_bans import _authority
from tests.test_streaming_validation import FIRST, SECOND, THIRD, _fail, _pass

pytestmark = pytest.mark.interagent_contract_enforced

REPLACEMENT = "Рэт стоит у двери и ждёт ответа."
TAIL = ["Дежурный ", "молчит, ", "потом ", "кашляет ", "и ", "отворачивается."]


class _SlowProvider:
    def __init__(self, seen):
        self.seen, self.last_telemetry = seen, {}

    async def generate_stream(self, *_args, **_kwargs):
        for token in [FIRST, THIRD + " ", SECOND, *TAIL]:
            yield token
            await asyncio.sleep(0.02)
        self.seen.append(("stream_end", None))


async def _turn(db_session, monkeypatch, failing: set[str]):
    from app.db.repositories.turn_repo import TurnRepository
    from app.models.campaign import CampaignCreate
    from app.models.turn import TurnCreate
    from app.services import streaming_validation
    from app.services.campaign_service import CampaignService

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Eager repair"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Стучу в дверь."),
    )
    await db_session.commit()
    seen: list = []

    async def validate(_self, _selection, _authority, candidate_text, context_prefix=""):
        seen.append(("validate", candidate_text, context_prefix))
        hit = next((sentence for sentence in failing if sentence in candidate_text), None)
        return _fail(hit) if hit else _pass()

    class _Router:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="control"), source="test")

        async def generate_json(self, *_args, **_kwargs):
            seen.append(("repair", None))
            return {"replacement": REPLACEMENT}

    monkeypatch.setattr(TurnAuthorityValidator, "validate", validate)
    monkeypatch.setattr(streaming_validation, "BATCH_CHARS", 80)
    result = await AuthorityNarrationPipeline(db_session, _Router(), provider=_SlowProvider(seen)).generate(
        campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
        narrator_messages=[ChatMessage(role="system", content="Narrate.")],
        narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="narrator"), api_key=None,
                                           source="test"),
        authority=_authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id),
    )
    return result, seen


@pytest.mark.asyncio
async def test_a_mid_stream_failure_is_repaired_before_the_stream_ends(db_session, monkeypatch):
    result, seen = await _turn(db_session, monkeypatch, {THIRD})
    end = seen.index(("stream_end", None))
    recheck = ("validate", REPLACEMENT, FIRST.strip())
    assert seen.index(("repair", None)) < end
    assert seen.index(recheck) < end  # the replacement is already judged too
    assert seen.count(("repair", None)) == 1
    assert result.validation_status == "repaired"
    assert result.text.startswith((FIRST + REPLACEMENT + " " + SECOND).strip())


@pytest.mark.asyncio
async def test_an_eager_repair_is_dropped_when_the_whole_draft_needs_more(db_session, monkeypatch):
    """A second failure later in the stream makes the single-sentence repair inapplicable."""
    from app.services.authority_narration_pipeline import NarrationRefused

    try:
        result, _seen = await _turn(
            db_session, monkeypatch, {THIRD, "Дежурный молчит, потом кашляет и отворачивается."},
        )
        text = result.text
    except NarrationRefused:
        text = ""
    assert REPLACEMENT not in text
