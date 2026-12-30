from __future__ import annotations

from app.models.narration_validation import NarrationValidationResult
from app.models.turn_authority import TurnAuthority


class NarrationPublicationError(RuntimeError):
    """Raised only when typed authority has no step outcome to publish."""


class NarrationPublicationGuard:
    """Publish validated prose verbatim, or the typed step outcomes as plain text.

    Validated frames pass verbatim; anything else publishes the typed outcome.
    """

    @classmethod
    def publish(
        cls,
        authority: TurnAuthority,
        candidate: str,
        validation: NarrationValidationResult | None,
    ) -> tuple[str, dict]:
        text = (candidate or "").strip()
        # Prose cannot change the world: the executor owns item state, so passing prose is published.
        if text and validation is not None and validation.verdict == "pass":
            return text, {
                "mode": "validated_candidate", "validated_surface": True,
                "candidate_characters": len(text), "published_characters": len(text),
            }
        fallback = (cls.render_item_states(authority) if authority.item_states and validation is None
                    else cls.render_authority(authority))
        return fallback, {
            "mode": "authority_projection",
            "candidate_characters": len(candidate or ""),
            "published_characters": len(fallback),
            "error_count": len(
                [item for item in (validation.violations if validation else []) if item.severity == "error"]
            ),
            "candidate_discarded": bool(text),
            "validated_surface": False,
        }

    @staticmethod
    def include_critical_world_outcome(authority: TurnAuthority, text: str) -> str:
        """A committed deadline must not disappear behind a scene-transition line.

        The narrative can paraphrase a deadline, but the approved typed outcome
        must remain visibly present. This is deterministic publication, not an
        extra opportunity for the model to change the outcome.
        """
        for move in authority.deadline_moves():
            outcome = move.outcome.strip()
            if outcome and outcome.casefold() not in text.casefold():
                text = f"{text.rstrip()}\n\n{outcome}"
        return text

    @classmethod
    def confirmed_outcomes(cls, authority: TurnAuthority) -> list[str]:
        """Engine-approved results, independent of item snapshots or the renderer's wording."""
        parts = []
        for step in authority.executed_steps():
            cls._append_unique(parts, step["outcome"])
        for consequence in authority.observable_consequences:
            cls._append_unique(parts, consequence)
        if authority.world_move:
            cls._append_unique(parts, authority.world_move.outcome)
        return parts

    @staticmethod
    def _has_additional_effects(authority: TurnAuthority) -> bool:
        return bool(
            authority.pending_player_choice or authority.allowed_new_npcs
            or authority.allowed_existing_npc_arrivals or authority.allowed_new_items
            or authority.allowed_new_places or authority.world_move or authority.world_thread_closures
            or authority.opened_threads or authority.established_facts or authority.relationship_changes or authority.inventory_receipts()
        )

    @classmethod
    def request_receipt(cls, authority: TurnAuthority) -> str | None:
        """Render a verified response when the decision alone completes the exchange."""
        response = authority.addressed_response
        if (
            authority.scene_disposition != "stay" or authority.executed_steps()
            or cls._has_additional_effects(authority) or authority.identity_reveal_requested
            or not response or response.revealed_name or not response.speaker_name
            or not response.speaker_id or response.speaker_id != authority.beat_owner_id
        ):
            return None
        outcome = response.request_outcome
        if not outcome or not outcome.standalone or len(authority.observable_consequences) != 1:
            return None
        if outcome.decision == "accepted":
            return (f"«{response.speaker_name}» подтверждает согласие."
                    if outcome.unchanged else f"«{response.speaker_name}» соглашается на просьбу.")
        if outcome.decision == "refused":
            return (f"«{response.speaker_name}» по-прежнему отказывает."
                    if outcome.unchanged else f"«{response.speaker_name}» отказывает в просьбе.")
        return None

    @classmethod
    def unavailable_information_receipt(cls, authority: TurnAuthority) -> str | None:
        """A failed pure inquiry can remain an explicit refusal, never an invented answer.

        Do not use the general consequence projection here: it may contain the
        planner's proposed testimony rather than the bound information result.
        Mixed outcomes still need their normal narration/compensation path.
        """
        if (not authority.information_results
                or any(result.status != "unavailable" for result in authority.information_results)
                or authority.scene_disposition != "stay" or authority.executed_steps()
                or cls._has_additional_effects(authority) or authority.identity_reveal_requested
                or (authority.addressed_response and authority.addressed_response.request_outcome)):
            return None
        return "\n".join(f"«{result.question}» — ответа не получено."
                         for result in authority.information_results)

    @classmethod
    def document_receipt(cls, authority: TurnAuthority) -> str | None:
        """A complete, narrow receipt for one executed reading and its optional approach/pickup.

        Do not recite Planner prose or all documents in a snapshot. The answered inquiry,
        active disclosure provenance and completed source step must identify the exact same
        text. Any other outcome still needs ordinary validated narration.
        """
        if (
            not authority.item_states_loaded or len(authority.information_results) != 1
            or authority.addressed_response or authority.beat_owner_id or authority.identity_reveal_requested
            or authority.acting_character_id or authority.character_beats or authority.allow_new_complication
            or authority.pending_player_choice or authority.allowed_new_npcs
            or authority.allowed_existing_npc_arrivals or authority.allowed_new_items
            or authority.allowed_new_places or authority.deadline_moves() or authority.world_thread_closures
            or authority.opened_threads or authority.established_facts or authority.relationship_changes
            or authority.relationship_claims or authority.newcomer_item_handoffs
            or authority.scene_disposition not in {"stay", "sequence", "location_transition"}
        ):
            return None
        result = authority.information_results[0]
        if result.source != "document" or result.status != "answered" or result.action_index is None:
            return None
        states = [state for state in authority.item_states if state.item_id == result.item_id]
        if len(states) != 1:
            return None
        state = states[0]
        content = state.revealed_content
        if not content or not state.content_source_step_id or result.detail not in content:
            return None
        sequence = authority.action_sequence or {}
        steps = sequence.get("steps") or []
        if sequence.get("status") not in {"prepared", "applied"} or not steps:
            return None
        if any(step.get("status") != "completed" or step.get("item_property_changes")
               or step.get("created_items") for step in steps):
            return None
        if set(authority.observable_consequences) - {
            step["outcome"] for step in authority.executed_steps() if step["outcome"]
        }:
            return None

        hero = str(authority.player_character_id or "")
        cursor = str(authority.source_location_id or "")
        final_location = str(authority.place_frame.get("location_id") or "")
        name = state.name
        picked_up = moved = read = False
        parts = []
        if not cursor or not final_location:
            return None
        for step in steps:
            source = str(step.get("source_location_id") or "")
            target = str(step.get("target_location_id") or "")
            action_type = step.get("action_type")
            if source != cursor or not target:
                return None
            if action_type == "movement":
                # Only a single explicit arrival has a complete label in this frame.
                if (moved or picked_up or read or source == target or target != final_location
                        or not authority.target_location_path or not step.get("transition_id")):
                    return None
                moved = True
                parts.append(f"Текущее место — «{authority.target_location_path[-1]}».")
            elif action_type == "inventory":
                if (picked_up or read or source != target or not hero
                        or step.get("item_operation") != "take" or step.get("item_id") != str(state.item_id)
                        or step.get("item_previous_owner_id") or step.get("item_previous_location_id") != cursor
                        or step.get("item_result_location_id") or step.get("item_result_owner_id") != hero
                        or str(state.owner_id) != hero):
                    return None
                picked_up = True
                parts.append(f"Предмет «{name}» теперь у героя.")
            elif action_type in {"observation", "interaction"}:
                if (read or source != target or step.get("source_action_index") != result.action_index
                        or step.get("observable_outcome") != f"{name}: {content}"
                        or (str(state.owner_id) != hero and str(state.location_id) != cursor)):
                    return None
                read = True
                # Explicit document attribution, not character dialogue or inferred cast identities.
                parts.append(f"В документе «{name}» записано:\n\n{content}")
            else:
                return None
            cursor = target
        if not read or cursor != final_location:
            return None
        return "\n\n".join(parts)

    @classmethod
    def movement_receipt(cls, authority: TurnAuthority) -> str | None:
        """Use only executor status and the actual location for a standalone travel result."""
        if (
            not authority.target_scene_id or not authority.target_location_path
            or authority.addressed_response or authority.beat_owner_id or cls._has_additional_effects(authority)
        ):
            return None
        steps = authority.executed_steps()
        if not steps or any(
            step["action_type"] != "movement" or step["item_property_changes"]
            or (step["status"] == "completed" and not step["target_location_id"])
            for step in steps
        ):
            return None
        prefix = "Переход не завершён. " if steps[-1]["status"] == "blocked" else ""
        return f"{prefix}Текущее место — «{authority.target_location_path[-1]}»."

    @staticmethod
    def stationary_retry(
        authority: TurnAuthority, rejected: NarrationValidationResult | None,
    ) -> dict | None:
        """After a rejected trip, rebuild the rendering input from actual positions.

        A completed interaction can contain a planner description of travel which
        was never executed. Preserve the original authority for audit and validation.
        """
        if not rejected or not any(
            v.violation_type == "invalid_movement" and v.severity == "error" for v in rejected.violations
        ):
            return None
        if (authority.has_location_change_authority() or not authority.target_location_path
                or not authority.executed_steps()):
            return None
        frame = authority.repair_payload()
        for step in frame["executed_steps"]:
            if step["status"] == "completed" and not step.get("within_location_id"):
                step.pop("outcome", None)
        if "request_outcome" in frame:
            frame["request_outcome"].pop("consequences", None)
        frame["place_frame"] = authority.place_frame
        frame["pending_player_choice"] = authority.pending_player_choice
        if authority.beat_owner_id:
            frame["beat_owner"] = {"id": str(authority.beat_owner_id), "name": authority.beat_owner_name}
        return frame

    @classmethod
    def render_contract(cls, authority: TurnAuthority) -> str:
        """Typed outcome lines for a narrowed narrator contract (never published as-is)."""
        parts = cls.confirmed_outcomes(authority)
        if authority.item_states:
            cls._append_unique(parts, cls.render_item_states(authority))
        return "\n".join(parts) if parts else cls.render_authority(authority)

    @classmethod
    def render_item_states(cls, authority: TurnAuthority) -> str:
        """Safe in-world projection without repeating an unexecuted service handoff."""
        parts = []
        # Even degradation should retain the player's earned results. These are
        # executed structured results, never salvaged fragments of rejected prose.
        for step in authority.executed_steps():
            if step["status"] == "completed":
                cls._append_unique(parts, step["outcome"])
        if authority.target_location_path:
            parts.append(f"Текущее место — «{authority.target_location_path[-1]}».")
        for state in authority.item_states:
            if state.owner_id:
                parts.append(f"{state.name}. Владелец: {state.owner_name or 'не уточнён'}.")
            elif state.location_id:
                place = state.location_name or "в прежнем месте"
                detail = f", {state.placement_detail}" if state.placement_detail else ""
                parts.append(cls._as_sentence(f"{state.name}: {place}{detail}"))
            else:
                parts.append(f"Местонахождение предмета «{state.name}» пока не установлено.")
        for step in authority.executed_steps():
            if step["status"] == "blocked":
                cls._append_unique(parts, step["outcome"])
                break
        return " ".join(parts) or cls.render_authority(authority)

    @classmethod
    def render_authority(cls, authority: TurnAuthority) -> str:
        """Plain text of the typed outcome: executed steps, else the resolved consequences."""
        parts: list[str] = []
        for step in authority.executed_steps():
            if step["action_type"] == "observation" and authority.canon:
                # Ban 2: a look at something already established shows the canon, not a re-roll.
                for line in list(authority.canon_lines().values())[:12]:
                    cls._append_unique(parts, line)
            else:
                cls._append_unique(parts, step["outcome"])
            if step["status"] == "blocked":
                break
        if not parts:
            for consequence in authority.observable_consequences:
                cls._append_unique(parts, consequence)
        if (
            not parts
            and authority.target_location_path
            and authority.source_location_path != authority.target_location_path
        ):
            cls._append_unique(
                parts,
                f"Вы приходите туда, куда направлялись: {authority.target_location_path[-1]}",
            )
        if not parts:
            raise NarrationPublicationError(
                "TurnAuthority has no typed step outcome to publish"
            )
        return " ".join(cls._as_sentence(value) for value in parts)

    @classmethod
    def has_typed_outcome(cls, authority: TurnAuthority) -> bool:
        if authority.item_states:
            return True
        try:
            cls.render_authority(authority)
        except NarrationPublicationError:
            return False
        return True

    @staticmethod
    def _append_unique(target: list[str], value: object) -> None:
        clean = " ".join(str(value or "").split())
        if clean and clean.casefold() not in {item.casefold() for item in target}:
            target.append(clean)

    @staticmethod
    def _as_sentence(value: str) -> str:
        return value if value.endswith((".", "!", "?", "…", "»", '"')) else value + "."


__all__ = ["NarrationPublicationError", "NarrationPublicationGuard"]
