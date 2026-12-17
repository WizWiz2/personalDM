"""A repaired sentence is validated alone against the text around it, not the whole draft again."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.models.turn import ChatMessage
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline
from app.services.turn_authority_validator import TurnAuthorityValidator
from tests.test_four_bans import _authority
from tests.test_streaming_validation import FIRST, SECOND, THIRD, _fail, _pass, _Provider

pytestmark = pytest.mark.interagent_contract_enforced

REPLACEMENT = "Рэт стоит у двери и ждёт ответа."


@pytest.mark.asyncio
async def test_only_the_replacement_sentence_is_revalidated(db_session, monkeypatch):
    from app.db.repositories.turn_repo import TurnRepository
    from app.models.campaign import CampaignCreate
    from app.models.turn import TurnCreate
    from app.services.campaign_service import CampaignService

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Repair"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Стучу в дверь."),
    )
    await db_session.commit()
    checks: list[tuple[str, str]] = []
    draft = (FIRST + THIRD + " " + SECOND).strip()

    async def validate(_self, _selection, _authority, candidate_text, context_prefix=""):
        checks.append((candidate_text, context_prefix))
        return _fail(THIRD) if THIRD in candidate_text else _pass()

    class _Router:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="control"), source="test")

        async def generate_json(self, *_args, **_kwargs):
            return {"replacement": REPLACEMENT}

    monkeypatch.setattr(TurnAuthorityValidator, "validate", validate)
    result = await AuthorityNarrationPipeline(db_session, _Router(), provider=_Provider(
        [FIRST, THIRD + " ", SECOND], [])).generate(
        campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
        narrator_messages=[ChatMessage(role="system", content="Narrate.")],
        narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="narrator"), api_key=None,
                                           source="test"),
        authority=_authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id),
    )
    assert result.validation_status == "repaired"
    assert result.text.startswith((FIRST + REPLACEMENT).strip())
    # The first sentence is checked alone (QA-412 R1), the rest of the draft as one batch.
    assert checks[0] == (FIRST.strip(), "")
    assert checks[1] == (draft[len(FIRST.strip()):].strip(), FIRST.strip())
    assert checks[2:] == [(REPLACEMENT, FIRST.strip())]  # the rest already passed
