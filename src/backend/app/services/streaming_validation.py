"""Validate a streaming narration sentence batch by sentence batch while the narrator writes.

Cutting at sentence ends is text segmentation, not game logic: the cut points are the same
boundaries the validator anchors (``candidate_sentences``), so evidence cited for a batch is
a sentence of the whole draft.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from app.models.narration_validation import NarrationValidationResult

# A validator call carries the full turn facts; batching keeps the call count low while the
# last batch, the only one left after the stream ends, stays short.
BATCH_CHARS = 240
# The first finished sentence goes alone: it is what the player sees first, and a batch of half
# the draft verified only ~0.5 s before publication (QA-412 R1).
FIRST_BATCH_CHARS = 1

ValidateBatch = Callable[[str, str], Awaitable[NarrationValidationResult]]


def _last_sentence_end(text: str, start: int) -> int:
    """Index just past the last sentence the text has certainly finished after ``start``."""
    for index in range(len(text) - 1, start - 1, -1):
        char = text[index]
        if char == "\n" or char in ".!?" and index + 1 < len(text) and text[index + 1].isspace():
            return index + 1
    return start


class StreamingValidation:
    """Feed narrator tokens; completed batches are judged concurrently against the prose before them."""

    def __init__(
        self,
        validate: ValidateBatch,
        batch_chars: int | None = None,
        on_verified: Callable[[str], None] | None = None,
        first_batch_chars: int | None = None,
    ):
        """``on_verified`` receives the prose up to the end of the leading run of passed batches."""
        self._validate = validate
        self._batch_chars = BATCH_CHARS if batch_chars is None else batch_chars
        self._first_batch_chars = FIRST_BATCH_CHARS if first_batch_chars is None else first_batch_chars
        self._on_verified = on_verified
        self._text = ""
        self._segmented = self._dispatched = 0
        self._pending: int | None = None
        self._tasks: list[asyncio.Task] = []
        self._ends: list[int] = []
        self._verified = 0

    @property
    def text(self) -> str:
        """The prose streamed so far."""
        return self._text

    def feed(self, token: str) -> None:
        self._text += token
        cut = _last_sentence_end(self._text, self._segmented)
        threshold = self._batch_chars if self._tasks else self._first_batch_chars
        if len(self._text[self._segmented:cut].strip()) < threshold:
            return
        self._segmented = cut
        # Keep writing while the last check is in flight. A second ready group completes
        # the pair immediately; never buffer an unbounded tail or delay the first sentence.
        if self._pending is None and self._tasks and not self._tasks[-1].done():
            self._pending = cut
        else:
            self._dispatch(cut)

    def _dispatch(self, cut: int) -> None:
        self._pending = None
        batch, prefix = self._text[self._dispatched:cut].strip(), self._text[:self._dispatched].strip()
        self._dispatched = cut
        if batch:
            task = asyncio.ensure_future(self._validate(batch, prefix))
            self._tasks.append(task)
            self._ends.append(cut)
            task.add_done_callback(self._advance)

    def _advance(self, _done: asyncio.Task) -> None:
        # If the narrator pauses, keep checking as soon as the most recent request finishes.
        if self._pending is not None and self._tasks[-1].done():
            self._dispatch(self._pending)
        verified = self._verified
        while verified < len(self._tasks):
            task = self._tasks[verified]
            if not task.done() or task.cancelled() or task.exception() or task.result().verdict != "pass":
                break
            verified += 1
        if verified > self._verified:
            self._verified = verified
            if self._on_verified is not None:
                self._on_verified(self._text[:self._ends[verified - 1]].strip())

    async def finish(self, final_text: str) -> NarrationValidationResult | None:
        """The merged verdict of ``final_text``, or None when it is not the prose that was streamed."""
        if not self._text.strip() or final_text.strip() != self._text.strip():
            self.cancel()
            return None
        self._dispatch(len(self._text))
        try:
            results = await asyncio.gather(*self._tasks)
        except BaseException:
            self.cancel()
            raise
        if len(results) == 1:
            return results[0]
        failed = [result for result in results if result.verdict != "pass"]
        return NarrationValidationResult(
            verdict="repair_required" if failed else "pass",
            summary="; ".join(result.summary for result in failed if result.summary)[:1500],
            violations=[item for result in results for item in result.violations][:12],
        )

    def cancel(self) -> None:
        self._pending = None
        self._on_verified = None  # Completed tasks can still have queued callbacks.
        for task in self._tasks:
            task.cancel()


__all__ = ["BATCH_CHARS", "FIRST_BATCH_CHARS", "StreamingValidation"]
