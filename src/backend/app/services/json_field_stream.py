"""Incremental decoder of one top-level string field of a streaming JSON object.

Transport plumbing, not game logic: lets the prose of a structured narrator answer be validated
sentence by sentence while the rest of the object (the typed beat) is still being written.
"""

from __future__ import annotations

import json
from collections.abc import Callable

_REPLACEMENT = "\ufffd"


class JsonStringFieldStream:
    """Feeds raw JSON text; emits the decoded value of ``key`` at depth 1 as it arrives."""

    def __init__(self, key: str, on_text: Callable[[str], None]):
        self._key, self._on_text = key, on_text
        self._depth = 0
        self._in_string = False
        self._after_colon = False  # at depth 1: the next string is a value, not a key
        self._last_key: str | None = None
        self._capturing = False
        self._done = False
        self._chars: list[str] = []  # the current depth-1 key
        self._escape = ""  # an incomplete escape: ``\``, ``\u04``, or a high surrogate awaiting its pair

    def feed(self, chunk: str) -> None:
        out: list[str] = []
        for char in chunk:
            if self._done:
                break
            if self._in_string:
                self._string_char(char, out)
            elif char == '"':
                self._in_string = True
                self._capturing = self._depth == 1 and self._after_colon and self._last_key == self._key
                self._chars = []
            elif char in "{[":
                self._depth += 1
                self._after_colon = False
            elif char in "}]":
                self._depth -= 1
            elif char == ":" and self._depth == 1:
                self._after_colon = True
            elif char == "," and self._depth == 1:
                self._after_colon = False
        if out:
            self._on_text("".join(out))

    def _string_char(self, char: str, out: list[str]) -> None:
        if self._escape:
            pending = self._escape + char
            if len(self._escape) >= 6 and not "\\u".startswith(pending[6:8]):
                # A high surrogate with no low half: replace it and read what followed afresh.
                self._escape = ""
                self._emit(_REPLACEMENT, out)
                for rest in pending[6:]:
                    self._string_char(rest, out)
                return
            self._escape = pending
            decoded = self._complete_escape()
            if decoded is not None:
                self._escape = ""
                self._emit(decoded, out)
            return
        if char == "\\":
            self._escape = char
        elif char == '"':
            self._in_string = False
            if self._capturing:
                self._done = True
            elif self._depth == 1 and not self._after_colon:
                self._last_key = "".join(self._chars)
        else:
            self._emit(char, out)

    def _complete_escape(self) -> str | None:
        """The decoded text of a complete escape, or None while more characters are needed."""
        raw = self._escape
        if raw[1] != "u":
            try:
                return json.loads(f'"{raw}"')
            except ValueError:
                return raw[1]
        if len(raw) < 6 or 6 < len(raw) < 12:
            return None
        try:
            code = int(raw[2:6], 16)
            if len(raw) == 6:
                return None if 0xD800 <= code <= 0xDBFF else chr(code)
            text = json.loads(f'"{raw}"')
        except ValueError:
            return _REPLACEMENT
        return text if len(text) == 1 else _REPLACEMENT + text[-1]

    def _emit(self, text: str, out: list[str]) -> None:
        if self._capturing:
            out.append(text)
        elif self._depth == 1 and not self._after_colon:
            self._chars.append(text)
