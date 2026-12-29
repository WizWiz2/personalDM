"""QA-413 D-2: the player read a verified opening, then a repair rewrote the whole narration."""
from __future__ import annotations

import json
from uuid import uuid4

import pytest

from app.db.repositories.campaign_repo import CampaignRepository
from app.db.repositories.turn_repo import TurnRepository
from app.models.campaign import CampaignCreate
from app.models.turn import ChatMessage, TurnCreate
from app.models.turn_authority import TurnAuthority
from app.services import provisional_narration
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline
from app.services.role_model_router import ModelRole, RoleModelSelection
from tests.test_round3_playability_recovery import _selection

pytestmark = pytest.mark.interagent_contract_enforced

OPENING = "Дежурный приоткрывает дверь и смотрит на гостя."
DRAFT = OPENING + " Рэт говорит: «Я вхожу». Рэт кивает дежурному."


class _HeroRejectingRouter:
    """Rejects every sentence that acts for the hero, by its anchor in the judged batch."""

    def __init__(self, selection):
        self.selection = selection

    async def resolve(self, *args, **kwargs):
        return self.selection

    async def generate_json(self, provider, selection, messages, **kwargs):
        anchors = json.loads(messages[-1].content.rsplit("[SENTENCE ANCHORS]\n", 1)[1])
        return {"violations": [{"violation_type": "player_agency", "sentence": anchor}
                               for anchor, sentence in anchors.items() if "Рэт" in sentence]}


class _Narrator:
    def __init__(self, answers):
        self.answers, self.calls, self.last_telemetry = list(answers), [], {}

    async def generate_stream(self, messages, *args, **kwargs):
        self.calls.append(messages)
        self.last_telemetry = {"status": "completed", "finish_reason": "stop", "usage": {"completion_tokens": 20}}
        for word in self.answers.pop(0).split(" "):  # a real stream arrives token by token
            yield word + " "


async def _run(db_session, answers, *, cid=None, hero=None):
    if cid is None:
        cid = uuid4()
        await CampaignRepository(db_session).create(cid, CampaignCreate(name="Shown prefix"))
    user = await TurnRepository(db_session).create(cid, TurnCreate(role="user", content="Стучу в дверь."))
    await db_session.commit()
    narrator_selection = _selection(cid)
    validator = RoleModelSelection(role=ModelRole.NARRATION_VALIDATOR, config=narrator_selection.config,
                                   api_key=None, fallback_config=narrator_selection.config,
                                   fallback_api_key=None, source="test")
    shown: list[str] = []
    real_publish = provisional_narration.publish
    provisional_narration.publish = lambda turn_id, text: (shown.append(text), real_publish(turn_id, text))
    narrator = _Narrator(answers)
    try:
        result = await AuthorityNarrationPipeline(db_session, router=_HeroRejectingRouter(validator),
                                                  provider=narrator).generate(
            campaign_id=cid, trigger_turn_id=user.id, scene_id=None,
            narrator_messages=[ChatMessage(role="system", content="Narrate")],
            narrator_selection=narrator_selection,
            authority=TurnAuthority(campaign_id=cid, trigger_turn_id=user.id, player_character_name="Рэт", player_character_id=hero,
                                    player_input="Стучу в дверь.", scene_disposition="stay",
                                    observable_consequences=["На стук дверь открывает дежурный."]),
        )
    finally:
        provisional_narration.publish = real_publish
        provisional_narration.clear(user.id)
    return result, shown, narrator


@pytest.mark.asyncio
async def test_a_full_repair_continues_after_the_opening_the_player_already_read(db_session):
    result, shown, narrator = await _run(db_session, [DRAFT, "Дежурный молча ждёт, что скажет гость."])
    assert shown == [OPENING]
    assert result.text.startswith(OPENING)
    assert result.text == OPENING + " Дежурный молча ждёт, что скажет гость."
    assert len(narrator.calls) == 2


@pytest.mark.asyncio
async def test_the_narrowed_retry_also_keeps_the_opening(db_session):
    # Full repair still acts for the hero; the narrowed contract then writes a clean ending.
    result, shown, _ = await _run(db_session, [DRAFT, "Рэт решает войти.", "Дежурный ждёт ответа у порога."])
    assert shown == [OPENING]
    assert result.text == OPENING + " Дежурный ждёт ответа у порога."


@pytest.mark.asyncio
async def test_verified_repair_opening_survives_failed_tail_and_narrowing(db_session):
    result, shown, _ = await _run(db_session, [
        "Рэт говорит: «Я вхожу». Рэт выбирает стул.", DRAFT, "Дежурный ждёт ответа у порога.",
    ])
    assert shown == [OPENING]
    assert result.text == OPENING + " Дежурный ждёт ответа у порога."


@pytest.mark.asyncio
async def test_cleanup_cannot_rewrite_visible_opening(db_session):
    result, shown, _ = await _run(db_session, ["Eгор открывает дверь. Егор кивает."])
    assert shown and all(result.text.startswith(prefix) for prefix in shown)
    assert "Eгор" not in result.text


@pytest.mark.asyncio
async def test_repair_opening_is_visible_while_the_last_sentence_is_still_pending(db_session, monkeypatch):
    import asyncio

    ready = asyncio.Event()
    publish = provisional_narration.publish

    def observe(turn_id, prefix):
        publish(turn_id, prefix)
        if provisional_narration.read(turn_id) == OPENING:
            ready.set()

    original = _Narrator.generate_stream

    async def delayed_tail(self, messages, *args, **kwargs):
        if not self.calls:
            async for token in original(self, messages, *args, **kwargs):
                yield token
            return
        self.calls.append(messages)
        yield OPENING + " "
        # Release the tail only after validated text has reached the real preview store.
        await asyncio.wait_for(ready.wait(), timeout=2)
        yield "Дежурный ждёт ответа."

    monkeypatch.setattr(provisional_narration, "publish", observe)
    monkeypatch.setattr(_Narrator, "generate_stream", delayed_tail)
    result, shown, _ = await _run(db_session, ["Рэт говорит: «Я вхожу». Рэт выбирает стул."])
    assert shown[0] == OPENING
    assert result.text == OPENING + " Дежурный ждёт ответа."


@pytest.mark.asyncio
async def test_retry_returning_the_visible_opening_publishes_it_once(db_session):
    answer = OPENING + " У двери скрипит ступенька."
    result, shown, _ = await _run(db_session, [DRAFT, answer])
    assert shown and all(result.text.startswith(part) for part in shown)
    assert result.text == answer


@pytest.mark.asyncio
async def test_sentence_patch_does_not_reinsert_adjacent_verified_context(db_session, monkeypatch):
    before = OPENING + " В комнате холодно."
    after = " На столе лежит письмо."
    replacement = "За дверью слышен шум."
    original = _HeroRejectingRouter.generate_json

    async def patch_with_context(self, provider, selection, messages, **kwargs):
        if kwargs["response_model"].__name__ == "NarrationSentenceRepair":
            return {"replacement": before + " " + replacement + after}
        return await original(self, provider, selection, messages, **kwargs)

    monkeypatch.setattr(_HeroRejectingRouter, "generate_json", patch_with_context)
    draft = before + " Рэт входит в комнату." + after
    result, shown, _ = await _run(db_session, [draft])
    assert shown and all(result.text.startswith(part) for part in shown)
    assert result.text == before + " " + replacement + after


def test_repeat_inside_the_body_and_fragments_of_other_sentences_are_not_edits():
    text = "Шаг. Шаг. Он ищет ключ."
    assert AuthorityNarrationPipeline._repair_body(text, "Ещё шаг. ", " ключ.") == text


@pytest.mark.asyncio
async def test_a_stored_player_quote_cannot_return_as_a_new_npc_monologue(db_session):
    from app.db.repositories.belief_repo import BeliefRepository
    from app.models.belief import BeliefCreate
    from tests.test_qa219_regressions import _world

    cid, _, _, hero, npc, _, _ = await _world(db_session)
    quote = "У вас в руках мой конверт. Я оставил его ночью в каюте."
    await BeliefRepository(db_session).create(BeliefCreate(
        character_id=npc, source_character_id=hero, proposition=f"Спрашиваю: «{quote}»", status="known",
    ))
    draft = f"Дежурный отвечает: «{quote}» Он вздыхает."
    reply = "Дежурный отвечает: «Я нашёл его на палубе»."
    result, shown, narrator = await _run(db_session, [draft, reply], cid=cid, hero=hero)
    assert result.text == reply and result.beat is None
    assert len(narrator.calls) == 2
    assert shown and all(reply.startswith(prefix) for prefix in shown)


@pytest.mark.asyncio
@pytest.mark.parametrize("edge", ["opening", "tail"])
async def test_sentence_repair_that_only_echoes_a_neighbor_revalidates_the_join(db_session, monkeypatch, edge):
    before = OPENING + " В комнате холодно."
    after = "На столе лежит письмо."
    original = _HeroRejectingRouter.generate_json

    async def patch(self, provider, selection, messages, **kwargs):
        if kwargs["response_model"].__name__ == "NarrationSentenceRepair":
            return {"replacement": before if edge == "opening" else after}
        return await original(self, provider, selection, messages, **kwargs)

    monkeypatch.setattr(_HeroRejectingRouter, "generate_json", patch)
    result, shown, _ = await _run(db_session, [before + " Рэт входит в комнату. " + after])
    assert shown and all(result.text.startswith(part) for part in shown)
    assert result.text == before + " " + after
