"""Under a beat grant the narrator's structured answer streams too (roadmap P1.4)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.models.turn import ChatMessage
from app.providers.llm_provider import LLMProvider
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline
from app.services.turn_authority_validator import TurnAuthorityValidator
from tests.test_four_bans import _authority
from tests.test_streaming_validation import FIRST, SECOND, _pass

pytestmark = pytest.mark.interagent_contract_enforced


@pytest.mark.asyncio
async def test_chatgpt_json_deltas_reach_the_sink_tagged_by_stream(monkeypatch):
    provider = LLMProvider()
    seen: list = []
    provider.json_delta_sink = lambda delta, stream: seen.append((delta, stream))

    async def stream_once(*_args):
        for delta in ('{"a":', '"b"}'):
            yield {"type": "response.output_text.delta", "delta": delta}
        yield {"type": "response.completed", "response": {}}

    monkeypatch.setattr(provider, "_stream_once", stream_once)
    assert (await provider._collect_chatgpt_response(None, "u", {}, {}))[0] == '{"a":"b"}'
    await provider._collect_chatgpt_response(None, "u", {}, {})
    first = seen[0][1]
    assert seen == [('{"a":', first), ('"b"}', first), ('{"a":', first + 1), ('"b"}', first + 1)]


@pytest.mark.asyncio
async def test_beat_owner_prose_is_validated_while_the_json_still_streams(db_session, monkeypatch):
    from app.db.repositories.turn_repo import TurnRepository
    from app.models.campaign import CampaignCreate
    from app.models.turn import TurnCreate
    from app.services import streaming_validation
    from app.services.campaign_service import CampaignService

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Beat stream"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Спрашиваю дежурного."),
    )
    await db_session.commit()
    owner = uuid4()
    prose = FIRST + SECOND + "\n— Ступай."
    answer = json.dumps({"prose": prose, "beat": {
        "cast_id": str(owner), "kind": "speech", "evidence": "Ступай", "revealed_name": None,
        "newcomer": None, "route_disclosures": []}}, ensure_ascii=False)
    seen: list = []

    async def validate(_self, _selection, _authority, candidate_text, **kwargs):
        seen.append(("validate", candidate_text))
        return _pass()

    class _Router:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="control"), source="test")

        async def generate_json(self, provider, *_args, **_kwargs):
            for index in range(0, len(answer), 9):
                provider.json_delta_sink(answer[index:index + 9], 7)
                await asyncio.sleep(0)
            seen.append(("stream_end", None))
            return json.loads(answer)

    monkeypatch.setattr(TurnAuthorityValidator, "validate", validate)
    monkeypatch.setattr(streaming_validation, "BATCH_CHARS", 80)
    provider = LLMProvider()
    pipeline = AuthorityNarrationPipeline(db_session, _Router(), provider=provider)
    result = await pipeline.generate(
        campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
        narrator_messages=[ChatMessage(role="system", content="Narrate.")],
        narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="narrator"), api_key=None,
                                           source="test"),
        authority=_authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id,
                             beat_owner_id=owner, beat_owner_name="Дежурный"),
    )
    assert result.validation_status == "passed"
    assert seen.index(("validate", FIRST.strip())) < seen.index(("stream_end", None))
    assert [entry for entry in seen if entry[0] == "validate"] == [
        ("validate", FIRST.strip()), ("validate", SECOND.strip()), ("validate", "— Ступай."),
    ]
    assert provider.json_delta_sink is None  # never left on the provider for repairs or later calls


@pytest.mark.asyncio
async def test_a_retried_json_stream_is_not_glued_onto_the_first(db_session, monkeypatch):
    """A broken first attempt and its retry stream separately; only the final draft is vouched for."""
    from app.db.repositories.turn_repo import TurnRepository
    from app.models.campaign import CampaignCreate
    from app.models.turn import TurnCreate
    from app.services import streaming_validation
    from app.services.campaign_service import CampaignService

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Beat retry"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Спрашиваю дежурного."),
    )
    await db_session.commit()
    owner = uuid4()
    prose = FIRST + SECOND + "\n— Ступай."
    answer = json.dumps({"prose": prose, "beat": {
        "cast_id": str(owner), "kind": "speech", "evidence": "Ступай", "revealed_name": None,
        "newcomer": None, "route_disclosures": []}}, ensure_ascii=False)
    checked: list[str] = []

    async def validate(_self, _selection, _authority, candidate_text, **kwargs):
        checked.append(candidate_text)
        return _pass()

    class _Router:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="control"), source="test")

        async def generate_json(self, provider, *_args, **_kwargs):
            provider.json_delta_sink('{"prose": "' + FIRST[:50], 1)  # the first attempt breaks off
            for index in range(0, len(answer), 9):
                provider.json_delta_sink(answer[index:index + 9], 2)
                await asyncio.sleep(0)
            return json.loads(answer)

    monkeypatch.setattr(TurnAuthorityValidator, "validate", validate)
    monkeypatch.setattr(streaming_validation, "BATCH_CHARS", 40)
    result = await AuthorityNarrationPipeline(db_session, _Router(), provider=LLMProvider()).generate(
        campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
        narrator_messages=[ChatMessage(role="system", content="Narrate.")],
        narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="narrator"), api_key=None,
                                           source="test"),
        authority=_authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id,
                             beat_owner_id=owner, beat_owner_name="Дежурный"),
    )
    assert result.validation_status == "passed"
    assert not any('"prose"' in text for text in checked)
    assert checked[-1] == prose.strip()  # the retried draft is validated whole
