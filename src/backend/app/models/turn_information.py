"""Player-facing findings. Neither testimony nor a document is a world fact."""
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Inquiry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: Literal["witness", "inspection", "document", "state"]
    question: str = Field(min_length=1, max_length=200)
    action_index: int | None = Field(default=None, ge=0, le=7)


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
    item_id: UUID | None = None

    def unavailable(self, reason: str):
        return self.model_copy(update={"status": "unavailable", "detail": reason,
                                      "speaker_id": None, "speaker_name": None, "before_departure": False})

    def line(self) -> str:
        source = {"witness": self.speaker_name or "Собеседник", "inspection": "Осмотр",
                  "document": "Документ", "state": "Обстановка"}[self.source]
        if self.before_departure:
            source = f"{source} (до ухода)"
        result = "Нет ответа. " if self.status == "unavailable" else ""
        return f"{source} · {self.question} — {result}{self.detail}"
