"""Player-facing findings. Neither testimony nor a document is a world fact."""
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Inquiry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: Literal["witness", "inspection", "document", "state"]
    question: str = Field(min_length=1, max_length=200)
    action_index: int | None = Field(default=None, ge=0, le=7)
    witness_actor: UUID | Literal["unresolved"] | None = Field(default=None, description=(
        "Exact present character ID this question addresses; unresolved if ambiguous or absent. "
        "Null for other sources or a new contact not yet materialized."))

    @model_validator(mode="after")
    def witness_only(self):
        if self.source != "witness":
            self.witness_actor = None
        return self


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    status: Literal["answered", "unavailable"]
    detail: str = Field(min_length=1, max_length=500, description=(
        "The specific value learned in Russian, or the concrete reason it is unavailable. "
        "Never a report that someone answered or checked. No dialogue or player actions."
    ))


class InformationResult(Inquiry):
    status: Literal["answered", "unavailable"]
    detail: str = Field(min_length=1)
    before_departure: bool = False
    speaker_id: UUID | None = None
    speaker_name: str | None = None
    speaker_role: str | None = None
    item_id: UUID | None = None

    def unavailable(self, reason: str):
        return self.model_copy(update={"status": "unavailable", "detail": reason,
                                      "speaker_id": None, "speaker_name": None, "speaker_role": None, "before_departure": False})

    def line(self) -> str:
        source = {"witness": self.speaker_name or "Собеседник", "inspection": "Осмотр",
                  "document": "Документ", "state": "Обстановка"}[self.source]
        if self.speaker_role and self.source == "witness":
            source += f" ({self.speaker_role})"
        if self.before_departure:
            source = f"{source} (до ухода)"
        result = "Нет ответа. " if self.status == "unavailable" else ""
        return f"{source} · {self.question} — {result}{self.detail}"


def skipped_action_lines(steps: list[dict] | None) -> list[str]:
    """Show unexecuted intentions without treating their proposed outcomes as evidence."""
    return [
        f"Не выполнено — {step['intent'].strip()}"
        for step in steps or []
        if step.get("status") == "skipped" and isinstance(step.get("intent"), str) and step["intent"].strip()
    ]
