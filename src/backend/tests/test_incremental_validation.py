"""Streaming validation judges only new sentences; the verified prefix is read-only context."""

from __future__ import annotations

import typing
from types import SimpleNamespace

import pytest

from app.services.turn_authority_validator import TurnAuthorityValidator
from tests.test_four_bans import _authority

pytestmark = pytest.mark.interagent_contract_enforced

SELECTION = SimpleNamespace(config=SimpleNamespace(model_name="control"))
PREFIX = "Дежурный приоткрывает дверь. Из щели тянет холодом."
BATCH = "— Шептуна тут нет, — бурчит он. Рэт решает уйти."


class _Router:
    def __init__(self, reply: dict):
        self.reply = reply
        self.calls: list[tuple[list, type]] = []

    async def generate_json(self, _provider, _selection, messages, **kwargs):
        self.calls.append((messages, kwargs["response_model"]))
        return self.reply


def _anchors(wire) -> set[str]:
    found = typing.get_args(wire.model_fields["violations"].annotation)[0]
    return set(typing.get_args(found.model_fields["sentence"].annotation))


@pytest.mark.asyncio
async def test_only_new_sentences_are_anchored_and_the_prefix_is_context():
    router = _Router({"violations": [{"violation_type": "player_agency", "sentence": "S1"}]})
    result = await TurnAuthorityValidator(router).validate(
        SELECTION, _authority(), BATCH, context_prefix=PREFIX,
    )
    (messages, wire), = router.calls
    assert _anchors(wire) == {"S0", "S1"}
    prompt = messages[-1].content
    assert "[VERIFIED PREFIX]\n" + PREFIX in prompt
    assert prompt.index(PREFIX) < prompt.index("[CANDIDATE NARRATION]")
    assert result.verdict == "repair_required"
    assert [item.evidence for item in result.violations] == ["Рэт решает уйти."]


@pytest.mark.asyncio
async def test_without_a_prefix_the_prompt_is_unchanged():
    router = _Router({"violations": []})
    await TurnAuthorityValidator(router).validate(SELECTION, _authority(), BATCH)
    (messages, _wire), = router.calls
    assert "[VERIFIED PREFIX]" not in messages[-1].content


@pytest.mark.asyncio
async def test_a_quote_opened_in_the_prefix_still_individuates_the_speaker():
    """Speech spans are read over the whole text, so a stranger quoted across a batch boundary
    is still an absent_character error rather than background."""
    prefix = "Из темноты доносится: «Стой."
    batch = "Дальше нельзя», — говорит незнакомец."
    router = _Router({"violations": [{"violation_type": "absent_character", "sentence": "S0"}]})
    result = await TurnAuthorityValidator(router).validate(
        SELECTION, _authority(), batch, context_prefix=prefix,
    )
    assert result.verdict == "repair_required"
