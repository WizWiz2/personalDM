"""The narrator streams; completed sentences are validated while it keeps writing (roadmap P1.2)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.models.narration_validation import NarrationValidationResult, NarrationViolation
from app.models.turn import ChatMessage
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline
from app.services.streaming_validation import StreamingValidation
from app.services.turn_authority_validator import TurnAuthorityValidator
from tests.test_four_bans import _authority

pytestmark = pytest.mark.interagent_contract_enforced

FIRST = "Дежурный приоткрывает тяжёлую дверь фабрики и долго смотрит на гостя сквозь щель. "
SECOND = "Из темноты коридора тянет холодом, сыростью и машинным маслом, где-то капает вода. "
THIRD = "Рэт решает уйти."


def _pass() -> NarrationValidationResult:
    return NarrationValidationResult(verdict="pass", violations=[])


def _fail(evidence: str) -> NarrationValidationResult:
    return NarrationValidationResult(verdict="repair_required", violations=[NarrationViolation(
        violation_type="player_agency", evidence=evidence, correction="Убери решение героя.")])


class _Calls:
    def __init__(self, verdicts=None):
        self.calls: list[tuple[str, str]] = []
        self.verdicts = verdicts or {}

    async def __call__(self, batch: str, prefix: str) -> NarrationValidationResult:
        self.calls.append((batch, prefix))
        await asyncio.sleep(0)
        return next((result for evidence, result in self.verdicts.items() if evidence in batch), _pass())


@pytest.mark.asyncio
async def test_completed_sentences_are_validated_before_the_stream_ends():
    calls = _Calls({THIRD: _fail(THIRD)})
    stream = StreamingValidation(calls, batch_chars=80)
    for token in (FIRST[:30], FIRST[30:], SECOND[:40]):
        stream.feed(token)
    await asyncio.sleep(0)
    assert calls.calls == [(FIRST.strip(), "")]  # dispatched mid-stream, nothing before it
    for token in (SECOND[40:], THIRD):
        stream.feed(token)
    result = await stream.finish(FIRST + SECOND + THIRD)
    # Batching may vary with validator speed; each character is checked once and only
    # preceding prose is passed as context.
    covered = ""
    for batch, prefix in calls.calls:
        assert prefix == covered
        covered = (covered + " " + batch).strip()
    assert covered == (FIRST + SECOND + THIRD).strip()
    assert result.verdict == "repair_required"
    assert [item.evidence for item in result.violations] == [THIRD]


@pytest.mark.asyncio
async def test_a_short_draft_is_one_whole_validation():
    calls = _Calls()
    stream = StreamingValidation(calls, batch_chars=400, first_batch_chars=400)
    for token in (FIRST, SECOND):
        stream.feed(token)
    result = await stream.finish(FIRST + SECOND)
    assert calls.calls == [((FIRST + SECOND).strip(), "")]
    assert result.verdict == "pass"


@pytest.mark.asyncio
async def test_the_first_sentence_is_checked_on_its_own():
    """QA-412 R1: a first batch of half the draft left the verified prefix ~0.5 s before publish."""
    calls = _Calls()
    stream = StreamingValidation(calls)
    stream.feed("Тихо. ")
    stream.feed(SECOND[:20])
    await asyncio.sleep(0)
    assert calls.calls == [("Тихо.", "")]
    stream.feed(SECOND[20:])
    await stream.finish("Тихо. " + SECOND)
    assert calls.calls[1] == (SECOND.strip(), "Тихо.")


@pytest.mark.asyncio
async def test_a_draft_that_is_not_what_was_streamed_is_not_vouched_for():
    """Truncation recovery merges a continuation the stream never saw: validate it whole instead."""
    calls = _Calls()
    stream = StreamingValidation(calls, batch_chars=80)
    for token in (FIRST, SECOND):
        stream.feed(token)
    assert await stream.finish(FIRST + "Совсем другой текст.") is None


class _Provider:
    """Streams the draft; the validator must already be working when the last token is sent."""

    def __init__(self, tokens, seen):
        self.tokens, self.seen, self.last_telemetry = tokens, seen, {}

    async def generate_stream(self, *_args, **_kwargs):
        for token in self.tokens:
            yield token
            await asyncio.sleep(0)
        self.seen.append(("stream_end", None))


@pytest.mark.asyncio
async def test_pipeline_publishes_a_draft_checked_batch_by_batch(db_session, monkeypatch):
    from app.db.repositories.turn_repo import TurnRepository
    from app.models.campaign import CampaignCreate
    from app.models.turn import TurnCreate
    from app.services import streaming_validation
    from app.services.campaign_service import CampaignService

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Stream"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Стучу в дверь."),
    )
    await db_session.commit()
    seen: list = []

    async def validate(_self, _selection, _authority, candidate_text, **kwargs):
        seen.append(("validate", candidate_text))
        return _pass()

    class _Router:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="control"), source="test")

    monkeypatch.setattr(TurnAuthorityValidator, "validate", validate)
    monkeypatch.setattr(streaming_validation, "BATCH_CHARS", 80)
    pipeline = AuthorityNarrationPipeline(db_session, _Router(), provider=_Provider(
        [FIRST, SECOND, "Дежурный молчит."], seen))
    result = await pipeline.generate(
        campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
        narrator_messages=[ChatMessage(role="system", content="Narrate.")],
        narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="narrator"), api_key=None,
                                           source="test"),
        authority=_authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id),
    )
    assert result.validation_status == "passed"
    assert result.text.startswith(FIRST.strip())
    assert seen.index(("validate", FIRST.strip())) < seen.index(("stream_end", None))
    assert [entry for entry in seen if entry[0] == "validate"] == [
        ("validate", FIRST.strip()), ("validate", SECOND.strip()), ("validate", "Дежурный молчит."),
    ]


@pytest.mark.asyncio
async def test_validator_routing_failure_before_the_stream_is_an_honest_refusal(db_session):
    """The validator is routed before the narrator streams; an auth failure there refuses honestly."""
    from app.providers.llm_provider import LLMProviderAuthenticationError
    from app.services.authority_narration_pipeline import NarrationRefused

    class _Router:
        async def resolve(self, *args, **kwargs):
            raise LLMProviderAuthenticationError("token expired")

    authority = _authority()
    with pytest.raises(NarrationRefused):
        await AuthorityNarrationPipeline(db_session, _Router(), provider=_Provider([FIRST], [])).generate(
            campaign_id=authority.campaign_id, trigger_turn_id=authority.trigger_turn_id, scene_id=None,
            narrator_messages=[ChatMessage(role="system", content="Narrate.")],
            narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="narrator"), api_key=None),
            authority=authority,
        )


@pytest.mark.asyncio
async def test_only_the_leading_run_of_passed_batches_is_published():
    """A later batch passing first publishes nothing; a failed batch stops the prefix there."""
    published: list[str] = []
    gate = asyncio.Event()

    async def validate(batch: str, prefix: str) -> NarrationValidationResult:
        if batch == FIRST.strip():
            await gate.wait()
        return _fail(batch) if batch == THIRD else _pass()

    stream = StreamingValidation(validate, batch_chars=80, on_verified=published.append)
    checked = FIRST + SECOND + SECOND
    for token in (FIRST, SECOND, SECOND):
        stream.feed(token)
    await asyncio.sleep(0.01)
    assert published == []  # the following prose has passed, but the first batch has not
    gate.set()
    stream.feed(THIRD)
    await stream.finish(checked + THIRD)
    assert published == [checked.strip()]


@pytest.mark.asyncio
async def test_pipeline_exposes_the_verified_prefix_of_its_turn(db_session, monkeypatch):
    from app.db.repositories.turn_repo import TurnRepository
    from app.models.campaign import CampaignCreate
    from app.models.turn import TurnCreate
    from app.services import provisional_narration, streaming_validation
    from app.services.campaign_service import CampaignService

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Prefix"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Стучу в дверь."),
    )
    await db_session.commit()
    shown: list = []

    async def validate(_self, _selection, _authority, candidate_text, **kwargs):
        shown.append(provisional_narration.read(user_turn.id))
        return _pass()

    class _Router:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="control"), source="test")

    monkeypatch.setattr(TurnAuthorityValidator, "validate", validate)
    monkeypatch.setattr(streaming_validation, "BATCH_CHARS", 80)
    pipeline = AuthorityNarrationPipeline(db_session, _Router(), provider=_Provider(
        [FIRST, SECOND, "Дежурный молчит."], []))
    await pipeline.generate(
        campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
        narrator_messages=[ChatMessage(role="system", content="Narrate.")],
        narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="narrator"), api_key=None,
                                           source="test"),
        authority=_authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id),
    )
    assert shown[0] is None
    assert shown[-1] == (FIRST + SECOND).strip()
    assert provisional_narration.read(user_turn.id) == (FIRST + SECOND + "Дежурный молчит.").strip()
    provisional_narration.clear(user_turn.id)
    assert provisional_narration.read(user_turn.id) is None

@pytest.mark.asyncio
async def test_busy_validators_coalesce_the_tail_without_losing_a_late_violation():
    release = asyncio.Event()
    opening_seen = asyncio.Event()
    calls, shown = [], []
    active = peak = 0
    sentences = [
        "A quiet alley.", "A shutter.", "Another window.",
        "A lantern.", "A closed door.", "The hero leaves.",
    ]

    async def validate(batch, prefix):
        nonlocal active, peak
        calls.append((batch, prefix))
        active += 1
        peak = max(active, peak)
        try:
            if not prefix:
                opening_seen.set()
            await release.wait()
            return _fail(sentences[-1]) if sentences[-1] in batch else _pass()
        finally:
            active -= 1

    stream = StreamingValidation(validate, batch_chars=1, on_verified=shown.append)
    stream.feed(sentences[0] + " ")
    await opening_seen.wait()
    for sentence in sentences[1:]:
        stream.feed(sentence + " ")
    await asyncio.sleep(0)
    release.set()
    result = await stream.finish(" ".join(sentences))
    assert result.verdict == "repair_required"
    assert [v.evidence for v in result.violations] == [sentences[-1]]
    assert len(calls) == 4  # six bursts, same complete coverage, fewer provider requests
    assert peak < len(sentences)
    covered = ""
    for batch, prefix in calls:
        assert prefix == covered
        covered = (covered + " " + batch).strip()
    assert covered == " ".join(sentences)
    assert shown and all(sentences[-1] not in prefix for prefix in shown)


@pytest.mark.asyncio
async def test_divergent_final_drops_the_deferred_tail_and_does_not_expose_the_opening():
    calls, shown = [], []
    cancelled = asyncio.Event()

    async def validate(batch, prefix):
        calls.append(batch)
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    stream = StreamingValidation(validate, batch_chars=1, on_verified=shown.append)
    stream.feed(FIRST)
    await asyncio.sleep(0)
    stream.feed(SECOND)
    assert await stream.finish("Different final draft.") is None
    await asyncio.wait_for(cancelled.wait(), 1)
    await asyncio.sleep(0)
    assert calls == [FIRST.strip()]
    assert shown == []


@pytest.mark.asyncio
async def test_pending_tail_is_checked_during_a_pause_in_streaming():
    gate, tail_started = asyncio.Event(), asyncio.Event()
    calls = []

    async def validate(batch, prefix):
        calls.append((batch, prefix))
        if not prefix:
            await gate.wait()
        else:
            tail_started.set()
        return _pass()

    stream = StreamingValidation(validate, batch_chars=1)
    stream.feed(FIRST)
    stream.feed(SECOND)
    await asyncio.sleep(0)
    assert calls == [(FIRST.strip(), "")]
    gate.set()
    await asyncio.wait_for(tail_started.wait(), 1)
    assert calls[1] == (SECOND.strip(), FIRST.strip())
    assert (await stream.finish(FIRST + SECOND)).verdict == "pass"
