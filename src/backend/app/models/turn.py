from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AliasPath, BaseModel, ConfigDict, Field, computed_field, model_validator

from app.models.addressed_response import AddressedResponse, request_lines
from app.models.turn_information import InformationResult, skipped_action_lines


TurnRole = Literal[
    "user",
    "assistant",
    "system",
    "meta_user",
    "meta_assistant",
]


class ChatMessage(BaseModel):
    role: str
    content: str


class TurnCreate(BaseModel):
    role: TurnRole
    content: str
    scene_id: UUID | None = None
    acting_character_id: UUID | None = None
    parent_turn_id: UUID | None = None
    model_name: str | None = None
    context_snapshot: dict | None = None
    token_count: int | None = None

    @model_validator(mode="after")
    def reject_obvious_encoding_corruption(self):
        """Fail rather than silently reinterpret the player's actions (QA-209 F-18).

        Some Windows PowerShell 5.1 clients send UTF-8 decoded as a Western
        code page: 'Спрашиваю' becomes 'Ð¡Ð¿Ñ€Ð°...'. The provider may
        reconstruct the intent, but the audit/DB then cannot prove what the
        user actually requested. Reject only high-density telltale corruption.
        """
        if self.role not in {"user", "meta_user"}:
            return self
        value = self.content or ""
        for start in range(0, len(value), 40):
            chunk = value[start:start + 100]
            hits = chunk.count("Ð") + chunk.count("Ñ")
            if hits >= 6 and hits * 5 >= len(chunk):
                raise ValueError(
                    "Input encoding looks corrupted (UTF-8 decoded as Windows codepage). "
                    "Resend the original text as UTF-8."
                )
        return self


class _PublicSnapshot(BaseModel):
    response: AddressedResponse | None = Field(
        default=None, validation_alias=AliasPath("turn_authority", "addressed_response"),
    )
    steps: list[dict] | None = Field(
        default=None, validation_alias=AliasPath("turn_authority", "action_sequence", "steps"),
    )
    findings: list[InformationResult] = Field(
        default_factory=list, validation_alias=AliasPath("turn_authority", "information_results"),
    )


class TurnRead(BaseModel):
    id: UUID
    campaign_id: UUID
    scene_id: UUID | None
    acting_character_id: UUID | None
    role: str
    content: str
    parent_turn_id: UUID | None
    status: str
    model_name: str | None
    token_count: int | None
    created_at: datetime

    # Internal services (notably PostTurnProcessor) need the persisted authority snapshot to
    # distinguish TurnAuthority-managed turns from legacy prose-only turns. Keep it off public
    # serialization while still preserving it when TurnRepository materializes a DB row.
    context_snapshot: str | dict | None = Field(default=None, exclude=True)

    @computed_field
    @property
    def information(self) -> list[str]:
        """Project only the same findings shown at preparation, never the internal trace."""
        data = self.context_snapshot
        if self.role != "assistant" or self.status != "active" or not data:
            return []
        try:
            snapshot = (_PublicSnapshot.model_validate_json(data) if isinstance(data, str)
                        else _PublicSnapshot.model_validate(data))
        except ValueError:
            return []  # Legacy snapshots can predate structured authority.
        return ([r.line() for r in snapshot.findings] + request_lines(snapshot.response)
                + skipped_action_lines(snapshot.steps))

    @computed_field
    @property
    def channel(self) -> Literal["narrative", "meta"]:
        return "meta" if self.role.startswith("meta_") else "narrative"

    model_config = ConfigDict(from_attributes=True)
