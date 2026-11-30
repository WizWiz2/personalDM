from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.db.repositories.provider_config_repo import ProviderConfigRepository
from app.db.repositories.turn_repo import TurnRepository
from app.models.campaign import CampaignCreate
from app.models.narration_validation import NarrationValidationResult
from app.models.turn import ChatMessage, TurnCreate
from app.models.turn_authority import TurnAuthority
from app.providers.llm_provider import LLMProviderError, LLMProviderTruncatedError
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline, NarrationRefused
from app.services.campaign_service import CampaignService
from app.services.role_model_router import RoleModelRouter
from app.services.turn_authority_validator import TurnAuthorityValidator


def _authority(*, campaign_id=None, trigger_turn_id=None) -> TurnAuthority:
    return TurnAuthority(
        campaign_id=campaign_id or uuid4(),
        trigger_turn_id=trigger_turn_id or uuid4(),
        player_character_name="Мария",
        player_input="Осматриваю дверь.",
        observable_consequences=["Дверь оказывается открыта."],
        scene_disposition="stay",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        LLMProviderTruncatedError(
            "LLM produced completion budget exhausted (finish_reason='length')",
            partial_text="Оборванный технически непригодный текст",
        ),
        LLMProviderError("LLM returned HTTP 500: internal provider failure"),
    ],
)
async def test_provider_failure_is_an_honest_refusal(
    db_session,
    monkeypatch,
    error,
):
    pipeline = AuthorityNarrationPipeline(
        db_session,
        RoleModelRouter(ProviderConfigRepository(db_session)),
    )

    async def fail_generation(messages, selection, *, temperature):
        raise error

    async def resolve(*_args, **_kwargs):
        return SimpleNamespace(config=SimpleNamespace(model_name="control"), source="test")

    monkeypatch.setattr(pipeline, "_generate_text", fail_generation)
    monkeypatch.setattr(pipeline._router, "resolve", resolve)
    authority = _authority()

    with pytest.raises(NarrationRefused):
        await pipeline.generate(
            campaign_id=authority.campaign_id,
            trigger_turn_id=authority.trigger_turn_id,
            scene_id=None,
            narrator_messages=[ChatMessage(role="system", content="Narrate.")],
            narrator_selection=SimpleNamespace(
                config=SimpleNamespace(model_name="gemma4:e4b")
            ),
            authority=authority,
        )
    # Provider failure is an honest refusal; the typed outcome is never dumped as prose.



@pytest.mark.asyncio
async def test_repair_generation_failure_refuses_after_narrowed_contract(
    db_session,
    monkeypatch,
):
    campaign = await CampaignService(db_session).create_campaign(
        CampaignCreate(name="Presentation containment")
    )
    user_turn = await TurnRepository(db_session).create(
        campaign.id,
        TurnCreate(role="user", content="Осматриваю дверь."),
    )
    await db_session.commit()

    class FakeRouter:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(
                config=SimpleNamespace(model_name="qwen2.5:7b"),
                source="control_default",
            )

    pipeline = AuthorityNarrationPipeline(db_session, FakeRouter())
    calls = 0

    async def generate_then_truncate(messages, selection, *, temperature):
        nonlocal calls
        calls += 1
        if calls == 1:
            return "Мария решает войти внутрь.", {"model": "gemma4:e4b"}
        raise LLMProviderTruncatedError(
            "LLM produced completion budget exhausted (finish_reason='length')",
            partial_text="Мария",
        )

    async def reject_player_agency(self, selection, authority, candidate_text):
        return NarrationValidationResult.model_validate(
            {
                "verdict": "repair_required",
                "summary": "Нельзя принимать решение за игрока.",
                "violations": [
                    {
                        "violation_type": "player_agency",
                        "severity": "error",
                        "evidence": "Мария решает войти внутрь.",
                        "correction": "Оставить решение игроку.",
                    }
                ],
            }
        )

    monkeypatch.setattr(pipeline, "_generate_text", generate_then_truncate)
    monkeypatch.setattr(TurnAuthorityValidator, "validate", reject_player_agency)

    authority = _authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id)
    with pytest.raises(NarrationRefused):
        await pipeline.generate(
            campaign_id=campaign.id,
            trigger_turn_id=user_turn.id,
            scene_id=None,
            narrator_messages=[ChatMessage(role="system", content="Narrate.")],
            narrator_selection=SimpleNamespace(
                config=SimpleNamespace(model_name="gemma4:e4b")
            ),
            authority=authority,
        )



@pytest.mark.asyncio
async def test_unhonored_beat_gets_one_repair_then_a_narrowed_contract(db_session, monkeypatch):
    """Grant → beat check fails → one repair still failing → projection.

    Beat tolerance keeps the validator in the loop: the fallback now requires the
    validator to reject the draft, not just the beat miss (playtest 2026-10-12)."""
    import app.services.authority_narration_pipeline as module

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Beat grant"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Кладу полтинник на стойку.")
    )
    await db_session.commit()
    host = uuid4()
    coin = "Серебряный полтинник ложится на стойку перед Фёдором Андреевичем."
    sent: list[list[ChatMessage]] = []

    class FakeRouter:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="m"), source="control_default")

        async def generate_json(self, provider, selection, messages, **kwargs):
            sent.append(messages)
            return {"prose": coin, "beat": {"cast_id": str(host), "kind": "act", "evidence": coin}}

    from app.models.narration_validation import NarrationValidationResult, NarrationViolation

    def _verdict(value: str) -> NarrationValidationResult:
        if value == "pass":
            return NarrationValidationResult(verdict="pass")
        return NarrationValidationResult(
            verdict="repair_required",
            summary="Нарушен запрет: приписанный герою поступок.",
            violations=[NarrationViolation(
                violation_type="player_agency",
                evidence="полтинник",
                correction="убрать действие, принадлежащее герою игрока",
            )],
        )

    async def reject(*args, **kwargs):
        return _verdict("repair_required")

    decisions: list[tuple[str, str]] = []
    monkeypatch.setattr(module, "record_decision", lambda step, outcome, *a, **k: decisions.append((step, outcome)))
    monkeypatch.setattr(TurnAuthorityValidator, "validate", reject)
    authority = _authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id).model_copy(
        update={"beat_owner_id": host, "beat_owner_name": "Фёдор Андреевич Климов"}
    )
    with pytest.raises(NarrationRefused):
        await AuthorityNarrationPipeline(db_session, FakeRouter()).generate(
            campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
            narrator_messages=[ChatMessage(role="system", content="Narrate.")],
            narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="m"), source="x"),
            authority=authority,
        )
    assert "grammatical subject" in sent[1][-1].content
    assert decisions[:3] == [("beat", "unhonored"), ("repair", "requested"), ("beat", "unhonored")]
    assert ("repair", "narrowed_contract") in decisions
    assert ("publish", "authority_projection") not in decisions



@pytest.mark.asyncio
async def test_beat_miss_with_clean_bans_publishes_the_candidate(db_session, monkeypatch):
    """Playtest 2026-10-12: an otherwise-clean draft must not be discarded because the
    initiative beat was not honored — the four-ban verdict decides publication."""
    import app.services.authority_narration_pipeline as module

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Beat tolerant"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Кладу полтинник на стойку.")
    )
    await db_session.commit()
    host = uuid4()
    coin = "Серебряный полтинник ложится на стойку перед Фёдором Андреевичем."

    class FakeRouter:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="m"), source="control_default")

        async def generate_json(self, provider, selection, messages, **kwargs):
            return {"prose": coin, "beat": {"cast_id": str(host), "kind": "act", "evidence": coin}}

    from app.models.narration_validation import NarrationValidationResult

    async def accept(*args, **kwargs):
        return NarrationValidationResult(verdict="pass")

    decisions: list[tuple[str, str]] = []
    monkeypatch.setattr(module, "record_decision", lambda step, outcome, *a, **k: decisions.append((step, outcome)))
    monkeypatch.setattr(TurnAuthorityValidator, "validate", accept)
    authority = _authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id).model_copy(
        update={"beat_owner_id": host, "beat_owner_name": "Фёдор Андреевич Климов"}
    )
    result = await AuthorityNarrationPipeline(db_session, FakeRouter()).generate(
        campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
        narrator_messages=[ChatMessage(role="system", content="Narrate.")],
        narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="m"), source="x"),
        authority=authority,
    )

    assert result.text == coin
    assert result.validation_status == "passed"
    assert result.beat is None
    assert decisions == [("beat", "unhonored"), ("publish", "validated_candidate")]
    reason = result.telemetry["narration_validation"].get("reason")
    assert reason is not None and reason.startswith("beat_unhonored:")


@pytest.mark.asyncio
async def test_foreign_script_garbage_goes_to_repair_not_the_surface(db_session, monkeypatch):
    """Playtest 2026-10-12: CJK noise must never be published even when the validator
    would pass it; the repair call names the offending words."""
    import app.services.authority_narration_pipeline as module

    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Script gate"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Оглядываюсь вокруг.")
    )
    await db_session.commit()
    host = uuid4()
    noisy = "Причал тонет в тумане. 码头 пахнет смолой."
    clean = "Причал тонет в тумане. Пристань пахнет смолой."
    sent: list[list[ChatMessage]] = []

    class FakeRouter:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="m"), source="control_default")

        async def generate_json(self, provider, selection, messages, **kwargs):
            sent.append(messages)
            prose = noisy if len(sent) == 1 else clean
            return {"prose": prose, "beat": {
                "cast_id": str(host), "kind": "act", "evidence": prose,
            }}

    from app.models.narration_validation import NarrationValidationResult

    async def accept(*args, **kwargs):
        return NarrationValidationResult(verdict="pass")

    decisions: list[tuple[str, str]] = []
    monkeypatch.setattr(module, "record_decision", lambda step, outcome, *a, **k: decisions.append((step, outcome)))
    monkeypatch.setattr(TurnAuthorityValidator, "validate", accept)
    authority = _authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id).model_copy(
        update={"beat_owner_id": host, "beat_owner_name": "Фёдор Андреевич Климов"}
    )
    result = await AuthorityNarrationPipeline(db_session, FakeRouter()).generate(
        campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
        narrator_messages=[ChatMessage(role="system", content="Narrate.")],
        narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="m"), source="x"),
        authority=authority,
    )

    assert len(sent) == 2
    assert "码头" in sent[1][-1].content
    assert result.text == clean
    assert result.validation_status == "repaired"
    assert "码头" not in result.text



@pytest.mark.asyncio
async def test_foreign_script_still_present_after_narrowed_retry_refuses(db_session, monkeypatch):
    """A repeated CJK intrusion is rejected without dereferencing a missing validator result."""
    import app.services.authority_narration_pipeline as module
    from app.models.narration_validation import NarrationValidationResult

    campaign = await CampaignService(db_session).create_campaign(
        CampaignCreate(name="Persistent script noise")
    )
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Смотрю на причал.")
    )
    await db_session.commit()
    host = uuid4()
    noisy = "Причал тонет в тумане. 码头 пахнет смолой."
    calls = []

    class FakeRouter:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="m"), source="test")

        async def generate_json(self, provider, selection, messages, **kwargs):
            calls.append(messages)
            return {"prose": noisy, "beat": {
                "cast_id": str(host), "kind": "act", "evidence": noisy,
            }}

    async def accept(*args, **kwargs):
        return NarrationValidationResult(verdict="pass")

    monkeypatch.setattr(TurnAuthorityValidator, "validate", accept)
    monkeypatch.setattr(module, "record_decision", lambda *a, **k: None)
    authority = _authority(
        campaign_id=campaign.id, trigger_turn_id=user_turn.id
    ).model_copy(update={
        "beat_owner_id": host, "beat_owner_name": "Смотритель",
    })
    with pytest.raises(NarrationRefused):
        await AuthorityNarrationPipeline(db_session, FakeRouter()).generate(
            campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
            narrator_messages=[ChatMessage(role="system", content="Narrate.")],
            narrator_selection=SimpleNamespace(
                config=SimpleNamespace(model_name="m"), source="test"
            ),
            authority=authority,
        )
    assert len(calls) == 3  # draft, repair, narrowed contract



@pytest.mark.asyncio
async def test_granted_narration_schema_admits_only_the_owner_id(db_session):
    """Live B5 T4: the repair returned the owner's UUID with a typo and the turn fell back."""
    host, schemas = uuid4(), []

    class FakeRouter:
        async def generate_json(self, provider, selection, messages, **kwargs):
            schemas.append(kwargs["response_model"].model_json_schema())
            return {"prose": "— Да.", "beat": {"cast_id": str(host), "kind": "speech", "evidence": "— Да."}}

    authority = _authority().model_copy(update={"beat_owner_id": host, "beat_owner_name": "Хозяин"})
    prose, beat, _ = await AuthorityNarrationPipeline(db_session, FakeRouter())._narrate(
        [], SimpleNamespace(), authority, temperature=0.5)

    cast = next(iter(schemas[0]["$defs"].values()))["properties"]["cast_id"]
    assert cast.get("const", (cast.get("enum") or [None])[0]) == str(host)
    assert beat.cast_id == str(host) and prose == "— Да."


@pytest.mark.asyncio
async def test_single_anchored_repair_preserves_other_sentences_and_revalidates(db_session, monkeypatch):
    campaign = await CampaignService(db_session).create_campaign(CampaignCreate(name="Fragment repair"))
    user_turn = await TurnRepository(db_session).create(
        campaign.id, TurnCreate(role="user", content="Оглядываюсь."),
    )
    await db_session.commit()

    head, rejected, tail = "Дождь барабанит по крыше.", "Ты решаешь уйти.", "На пороге лежит ключ."
    replacement = "Дверь остаётся открытой."
    draft = f"{head} {rejected} {tail}"
    expected = f"{head} {replacement} {tail}"

    class FakeRouter:
        async def resolve(self, *args, **kwargs):
            return SimpleNamespace(config=SimpleNamespace(model_name="m"), source="control_default")

        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate({"replacement": replacement}).model_dump()

    pipeline = AuthorityNarrationPipeline(db_session, FakeRouter())

    async def generate_text(messages, selection, *, temperature):
        return draft, {}

    async def validate(self, selection, authority, candidate_text, context_prefix=""):
        if (candidate_text, context_prefix) == (replacement, head):  # the rest already passed
            return NarrationValidationResult(verdict="pass")
        assert (candidate_text, context_prefix) == (draft, "")
        return NarrationValidationResult(verdict="repair_required", violations=[{
            "violation_type": "player_agency", "evidence": rejected, "correction": "Оставить выбор игроку.",
        }])

    monkeypatch.setattr(pipeline, "_generate_text", generate_text)
    monkeypatch.setattr(TurnAuthorityValidator, "validate", validate)
    result = await pipeline.generate(
        campaign_id=campaign.id, trigger_turn_id=user_turn.id, scene_id=None,
        narrator_messages=[ChatMessage(role="system", content="Narrate.")],
        narrator_selection=SimpleNamespace(config=SimpleNamespace(model_name="m"), source="x"),
        authority=_authority(campaign_id=campaign.id, trigger_turn_id=user_turn.id),
    )
    assert result.text == expected
    assert result.validation_status == "repaired"
