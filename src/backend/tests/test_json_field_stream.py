"""The prose field of a streaming JSON answer is decoded as it arrives (roadmap P1.4)."""

from __future__ import annotations

import json

import pytest

from app.services.json_field_stream import JsonStringFieldStream

PROSE = 'Дверь скрипит: «Ступай».\n— \"Тише\", \\ шепчет он 😀 /конец/.'
RAW = json.dumps(
    {"beat": {"prose": "не это", "evidence": '"prose":"и не это"'}, "prose": PROSE, "tail": {"prose": "x"}},
    ensure_ascii=True,
)


def _decode(chunks: list[str]) -> tuple[str, list[str]]:
    pieces: list[str] = []
    stream = JsonStringFieldStream("prose", pieces.append)
    for chunk in chunks:
        stream.feed(chunk)
    return "".join(pieces), pieces


@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 64, len(RAW)])
def test_the_top_level_field_is_decoded_across_any_chunking(size):
    text, pieces = _decode([RAW[index:index + size] for index in range(0, len(RAW), size)])
    assert text == PROSE  # nested keys and look-alike strings are not the field
    assert all(pieces)  # no empty emissions; split escapes and surrogate pairs are held back
    assert all(not ("\ud800" <= piece[-1] <= "\udbff") for piece in pieces)


def test_text_is_emitted_before_the_string_closes():
    pieces: list[str] = []
    stream = JsonStringFieldStream("prose", pieces.append)
    stream.feed('{"prose": "Первое предложение. Вто')
    assert "".join(pieces) == "Первое предложение. Вто"
    stream.feed('рое."}')
    assert "".join(pieces) == "Первое предложение. Второе."


def test_a_lone_high_surrogate_is_replaced_not_held_forever():
    raw = '{"prose": "a\\ud83dX\\ud83d\\n."}'
    assert _decode([raw[index:index + 2] for index in range(0, len(raw), 2)])[0] == "a\ufffdX\ufffd\n."
