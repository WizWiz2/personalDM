"""Run the campaign pipeline with a deterministic in-process provider."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import get_args

from app.providers.llm_provider import LLMProvider, LLMProviderError
from app.services.turn_authority_validator import NarrationFindings

CALLS: Counter[str] = Counter()


def _all_text(messages) -> str:
    return "\n\n".join(str(message.content) for message in messages)


def _json_character(prompt: str) -> str:
    name_match = re.search(r"Имя:\s*([^\n]+)", prompt)
    role_match = re.search(r"Роль:\s*([^\n]+)", prompt)
    tone_match = re.search(r"Тон:\s*([^\n]+)", prompt)
    name = name_match.group(1).strip() if name_match else "Неизвестный"
    role = role_match.group(1).strip() if role_match else "специалист"
    tone = tone_match.group(1).strip() if tone_match else "наблюдательный"
    return json.dumps(
        {
            "canonical_name": name,
            "description": f"{name} выполняет роль: {role}.",
            "appearance": f"У {name} практичная одежда и уникальный знак профессии.",
            "face_description": f"Лицо {name} выражает черту: {tone}.",
            "body_description": "Телосложение соответствует привычной работе.",
            "immutable_features": f"Узнаваемая деталь {name}.",
            "personality": tone,
            "values": ["компетентность", "личная свобода"],
            "fears": ["потерять доверие группы"],
            "desires": ["довести экспедицию до цели"],
            "voice": f"Отличимый голос {name}, связанный с ролью {role}.",
            "speech_patterns": f"{name} использует профессиональную лексику и отвечает конкретно.",
            "biography": f"{name} пришёл в экспедицию как {role}.",
            "backstory_public": f"Группа знает {name} как {role}.",
            "secrets": [f"{name} скрывает личную причину участия."],
            "emotional_state": "собранность",
            "current_intentions": ["проявить компетентность", "не раскрывать секрет без причины"],
            "goals": ["помочь текущей сцене", "разрешить личный конфликт"],
            "capabilities": [f"применять знания по роли {role}"],
            "limitations": ["не использует способности вне своей роли"],
            "equipment": [f"личный набор {name}", f"инструмент профессии {name}"],
            "initial_beliefs": ["Цитадель опаснее публичных описаний."],
            "visual_profile": {"mock": True, "name": name},
        },
        ensure_ascii=False,
    )


def _scenario_arc(prompt: str) -> str:
    CALLS["scenario"] += 1
    match = re.search(r"НОМЕР АКТА:\s*(\d+)", prompt)
    arc_number = int(match.group(1)) if match else CALLS["scenario"]
    npc_names = [f"Проводник {arc_number}-{index}" for index in range(1, 5)]
    phases = []
    for index, npc_name in enumerate(npc_names, start=1):
        slug = f"mock_arc_{arc_number}_phase_{index}"
        phases.append(
            {
                "slug": slug,
                "title": f"Испытание {arc_number}.{index}",
                "location_description": (
                    f"Участок {arc_number}.{index} содержит заметный механизм, "
                    "два доступных пути и следы недавнего события."
                ),
                "mood": "сосредоточенность",
                "tension": "ограниченное время",
                "objective": (
                    f"Проверить свидетельство {arc_number}.{index} и зафиксировать "
                    "наблюдаемый результат перед переходом дальше."
                ),
                "introduced_npcs": [npc_name],
                "active_npcs": [npc_name],
                "opening_theses": [
                    {
                        "thesis_type": "intention",
                        "text": f"Нужно проверить свидетельство {arc_number}.{index}.",
                        "priority": 9,
                        "visibility": "public",
                        "related_names": [npc_name],
                    },
                    {
                        "thesis_type": "tension",
                        "text": "Промедление усложнит доступный путь.",
                        "priority": 7,
                        "visibility": "public",
                        "related_names": [],
                    },
                ],
                "pulses": [
                    {
                        "at_fraction": 0.3,
                        "event": f"Механизм {arc_number}.{index} начинает закрываться.",
                        "thesis": {
                            "thesis_type": "tension",
                            "text": "Безопасное окно быстро сокращается.",
                            "priority": 8,
                            "visibility": "public",
                            "related_names": [],
                        },
                    },
                    {
                        "at_fraction": 0.7,
                        "event": f"Появляется второе свидетельство {arc_number}.{index}.",
                        "thesis": {
                            "thesis_type": "unresolved_beat",
                            "text": "Нужно сопоставить два наблюдаемых свидетельства.",
                            "priority": 8,
                            "visibility": "public",
                            "related_names": [npc_name],
                        },
                    },
                ],
                "director_note": "Закрыть сцену только после двух подтверждённых фактов.",
                "completion_criteria": [
                    {
                        "key": "evidence_recorded",
                        "description": "Первое наблюдаемое свидетельство сохранено в каноне.",
                        "allowed_change_types": ["fact"],
                    },
                    {
                        "key": "result_recorded",
                        "description": "Итог проверки сохранён как устойчивый факт.",
                        "allowed_change_types": ["fact"],
                    },
                ],
                "min_turns": 4,
                "max_turns": 10,
            }
        )
    return json.dumps(
        {
            "arc_title": f"Mock-акт {arc_number}",
            "premise": (
                f"Акт {arc_number} проверяет продолжение кампании через четыре "
                "различимых сцены с новыми персонажами."
            ),
            "terminal": False,
            "npcs": [
                {
                    "name": name,
                    "concept": (
                        f"{name} хранит проверяемое свидетельство и скрывает личную "
                        "причину довести экспедицию до следующего участка."
                    ),
                    "campaign_role": "локальный проводник и источник свидетельства",
                    "tone": "конкретный, осторожный, профессиональный",
                }
                for name in npc_names
            ],
            "phases": phases,
        },
        ensure_ascii=False,
    )


def _player_decision(prompt: str) -> str:
    CALLS["player"] += 1
    active_match = re.search(r"АКТИВНЫЕ NPC:\s*([^\n]+)", prompt)
    active = [
        item.strip()
        for item in (active_match.group(1).split(",") if active_match else [])
        if item.strip()
    ]
    number = CALLS["player"]
    if active and number % 2:
        target = active[(number - 1) % len(active)]
        mode = "question"
        intent = (
            f"Я спрашиваю {target}, какой конкретный признак номер {number} поможет "
            "проверить текущую гипотезу, не объявляя результат заранее."
        )
    else:
        target = "narrator"
        mode = "action"
        intent = (
            f"Я использую фонарь и обычные навыки руиниста, чтобы на ходе {number} "
            "осмотреть конкретные следы и крепления, не касаясь магических элементов."
        )
    return json.dumps({"target": target, "mode": mode, "intent": intent}, ensure_ascii=False)


def _objective(prompt: str) -> str:
    turn_match = re.search(r"ХОДОВ В СЦЕНЕ:\s*(\d+)", prompt)
    phase_turn = int(turn_match.group(1)) if turn_match else 0
    criteria_block = prompt.split("КРИТЕРИИ ЗАВЕРШЕНИЯ:\n", 1)[-1].split(
        "УЖЕ ПОДТВЕРЖДЕНЫ:", 1
    )[0]
    criterion_keys = re.findall(r"^- ([a-z][a-z0-9_]*):", criteria_block, re.MULTILINE)
    durable_block = prompt.split(
        "ПРИНЯТЫЕ DURABLE CHANGES ЭТОЙ СЦЕНЫ:\n", 1
    )[-1].split("АКТИВНЫЕ ТЕЗИСЫ:", 1)[0]
    evidence = next(
        (line.strip() for line in durable_block.splitlines() if line.strip().startswith("fact:")),
        "",
    )
    resolved = phase_turn >= 4 and bool(evidence) and bool(criterion_keys)
    criteria_met = criterion_keys if resolved else []
    return json.dumps(
        {
            "status": "resolved" if resolved else "progressing",
            "evidence": (
                evidence
                if resolved
                else "Цель продвигается, но формальные критерии ещё не подтверждены."
            ),
            "outcome_summary": (
                "Все формальные критерии сцены подтверждены каноном."
                if resolved
                else None
            ),
            "confirmed_pulses": [],
            "criteria_met": criteria_met,
            "criterion_evidence": {key: evidence for key in criteria_met},
        },
        ensure_ascii=False,
    )


def _curator(prompt: str) -> str:
    CALLS["curator"] += 1
    revision = CALLS["curator"]
    return json.dumps(
        {
            "desired_active": [
                {
                    "thesis_type": "tension",
                    "text": f"Текущее осложнение сцены подтверждено на ревизии {revision}.",
                    "priority": 7,
                    "visibility": "dm",
                    "related_entity_ids": [],
                    "existing_thesis_id": None,
                    "semantic_key": "current-complication",
                },
                {
                    "thesis_type": "unresolved_beat",
                    "text": "Группа должна получить конкретный результат текущей цели.",
                    "priority": 8,
                    "visibility": "public",
                    "related_entity_ids": [],
                    "existing_thesis_id": None,
                    "semantic_key": "objective-result",
                },
            ]
        },
        ensure_ascii=False,
    )


def _scribe(prompt: str) -> str:
    CALLS["scribe"] += 1
    number = CALLS["scribe"]
    actor_match = re.search(r"КТО ГОВОРИЛ В ОТВЕТЕ:\s*([^\n]+)", prompt)
    player_match = re.search(r"ПЕРСОНАЖ ИГРОКА:\s*([^\n]+)", prompt)
    actor = actor_match.group(1).strip() if actor_match else "narrator"
    player = player_match.group(1).strip() if player_match else "Eldon"
    authoritative = prompt.split("АВТОРИТЕТНЫЙ РЕЗУЛЬТАТ ДМА:\n")[-1].strip()
    evidence = authoritative[:600]
    if actor.casefold() != "narrator":
        outcome = {
            "id": "o1",
            "kind": "knowledge_transfer",
            "description": f"{player} услышал подтверждённое заявление {actor}.",
            "evidence": evidence,
            "authority": "character_claim",
            "durable": True,
        }
        proposal = {
            "outcome_id": "o1",
            "change_type": "knowledge",
            "operation": "assert",
            "cardinality": "multi",
            "payload": {
                "recipient_id": player,
                "fact_id": None,
                "proposition": f"{actor} сообщил проверяемое наблюдение номер {number}.",
                "source_character_id": actor,
                "confidence": 0.9,
            },
        }
    else:
        outcome = {
            "id": "o1",
            "kind": "world_state",
            "description": "Экспедиция получила новое наблюдаемое свидетельство.",
            "evidence": evidence,
            "authority": "dm_confirmed",
            "durable": True,
        }
        proposal = {
            "outcome_id": "o1",
            "change_type": "fact",
            "fact_type": "condition",
            "operation": "assert",
            "cardinality": "multi",
            "payload": {
                "subject": "экспедиция",
                "predicate": "получила_свидетельство",
                "object_value": f"наблюдение номер {number}",
            },
        }
        subject = re.search(rf"^- {re.escape(player)} \[character id=([^\]]+)\]", prompt, re.MULTILINE)
        if subject is None:
            raise AssertionError("Mock scribe requires the player's registered identity")
        proposal["subject_entity_id"] = subject.group(1)
        proposal["payload"]["subject"] = player
    return json.dumps({"outcomes": [outcome], "proposals": [proposal]}, ensure_ascii=False)


def _actor_segment_selector(prompt: str) -> str:
    """Exercise the same indexed actor-claim schema as production."""
    CALLS["scribe"] += 1
    segment_ids = [
        int(value)
        for value in re.findall(r"^S(\d+):\s+.+$", prompt, flags=re.MULTILINE)
    ]
    speaker = re.search(r"([0-9a-f-]{36}) — ", prompt)
    return json.dumps({"claims": [
        {"segment_id": value, "speaker_id": speaker.group(1)} for value in segment_ids[:1]
    ]}, ensure_ascii=False)


def _turn_authority_plan(prompt: str) -> str:
    """Exercise the real TurnAuthorityPlanner schema instead of silently falling back."""
    CALLS["planner"] += 1
    latest = prompt.rsplit("\n", 1)[-1].strip()
    addressed = (
        "[INPUT ROUTING — authoritative]" in prompt
        and "Addressed character:" in prompt
    )
    return json.dumps(
        {
            "player_intent": (latest or "Проверить текущую сцену")[:500],
            "resolution": "conversation" if addressed else "observation",
            "npc_introductions": [],
            "addressed_response_requested": addressed,
            "response_ownership_reason": (
                "Игрок явно обратился к выбранному присутствующему персонажу."
                if addressed
                else "Текущий ход адресован миру, а не выбранному NPC."
            ),
            "observable_consequences": [
                "Попытка даёт одно конкретное наблюдаемое следствие в текущей сцене."
            ],
            "character_beats": [],
            "new_fact_candidates": [],
            "narration_guidance": ["Кратко показать результат заявленной попытки."],
            "ending_hook": "Игрок видит результат и может выбрать следующий шаг.",
        },
        ensure_ascii=False,
    )


def _semantic_plan_review() -> str:
    CALLS["planner_review"] += 1
    return json.dumps(
        {
            "verdict": "pass",
            "summary": "Typed mock plan matches the current input.",
            "issues": [],
        },
        ensure_ascii=False,
    )


def _authority_verdict(prompt: str) -> str:
    CALLS["authority_validator"] += 1
    fields = {"violations": [], "names_given": []}
    if "[TURN FACTS]\n" in prompt and "[CANDIDATE NARRATION]\n" in prompt:
        encoded, candidate = prompt.split("[TURN FACTS]\n", 1)[1].split("\n\n[CANDIDATE NARRATION]\n", 1)
        facts = json.loads(encoded.split("\n\n[VERIFIED PREFIX]", 1)[0])
        states = facts.get("item_states", [])
        if "physical_cast" in facts:
            # The transport owns these two fixed mock surfaces, not arbitrary external prose.
            surface = candidate.split("\n\n[SENTENCE ANCHORS]", 1)[0].strip()
            if surface.startswith("ДМ подтверждает конкретное последствие хода "):
                fields["physical_people"] = []  # the group, no individuated person
            elif surface.startswith("— Я лично видел след номер "):
                owner = (facts.get("beat_owner") or {}).get("id")
                ref = next((k for k, v in facts["physical_cast"].items() if v["id"] == owner), None)
                fields["physical_people"] = [{"sentence": "S0", "cast_ref": ref}]
            else:
                raise AssertionError("Mock cast auditor does not support uncontrolled prose")
        # Keep the controlled mock's existing refusal to certify positional prose.
        if any(state["name"].casefold() in candidate.casefold() for state in states):
            raise AssertionError("Mock inventory auditor does not support positional prose")
    return json.dumps(fields)


def _dispatch_json(prompt: str, response_model=None) -> str:
    if response_model is not None and issubclass(response_model, NarrationFindings):
        return _authority_verdict(prompt)
    if "[TURN PLAN SEMANTIC REVIEWER]" in prompt:
        return _semantic_plan_review()
    if (
        "[INTER-AGENT SEMANTIC AUTHORITY CONTRACT]" in prompt
        and "[TURN PLANNER]" in prompt
    ):
        return _turn_authority_plan(prompt)
    if "[ACTOR CLAIM SEGMENT SELECTOR]" in prompt:
        return _actor_segment_selector(prompt)
    if "Ты проектируешь новый акт автономной кампании" in prompt:
        return _scenario_arc(prompt)
    if "Создай различимую карточку NPC" in prompt:
        CALLS["builder"] += 1
        return _json_character(prompt)
    if "Ты имитируешь живого игрока" in prompt:
        return _player_decision(prompt)
    if "Ты проверяешь фактическое состояние цели сцены" in prompt:
        CALLS["evaluator"] += 1
        return _objective(prompt)
    if "Ты куратор живых тезисов сцены" in prompt:
        return _curator(prompt)
    if "Ты Memory Scribe" in prompt:
        return _scribe(prompt)
    return "{}"


def _consume_dm_failure_budget() -> bool:
    requested = max(0, int(os.getenv("PDM_MOCK_FAIL_DM_ATTEMPTS", "0")))
    if requested <= 0:
        return False
    data_dir = Path(os.getenv("PDM_SIM_DATA_DIR", "./data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    budget_path = data_dir / "mock_dm_failure_budget.txt"
    if not budget_path.exists():
        budget_path.write_text(str(requested), encoding="utf-8")
    remaining = int(budget_path.read_text(encoding="utf-8").strip() or "0")
    if remaining <= 0:
        return False
    budget_path.write_text(str(remaining - 1), encoding="utf-8")
    return True


async def deterministic_generate_json(self, messages, config, api_key=None, **kwargs):
    response_model = kwargs.get("response_model")
    if getattr(response_model, "__name__", "") == "GrantedNarration":
        # Under an NPC beat, production requests strict JSON rather than a
        # streaming narrator completion. Exercise that same typed transport.
        beat_model = response_model.model_fields["beat"].annotation
        owner_id = get_args(beat_model.model_fields["cast_id"].annotation)[0]
        CALLS["granted_npc_beat"] += 1
        evidence = (
            f"Я лично видел отметку {CALLS['granted_npc_beat']} на стене. "
            f"Никто из караула не объяснил происхождение следа {CALLS['granted_npc_beat']}"
        )
        output = json.dumps({
            "prose": f"— {evidence}, — говорит проводник.",
            "beat": {
                "cast_id": owner_id,
                "kind": "speech",
                "evidence": evidence,
                "route_disclosures": [],
            },
        }, ensure_ascii=False)
    else:
        output = _dispatch_json(_all_text(messages), response_model)
    self.last_telemetry = {
        "status": "completed",
        "finish_reason": "stop",
        "response_characters": len(output),
        "reasoning_characters": 0,
        "usage": {"completion_tokens": max(1, len(output) // 4)},
        "mock": True,
        "control_plane": True,
    }
    return json.loads(output)


async def deterministic_generate_stream(self, messages, config, api_key=None, **kwargs):
    prompt = _all_text(messages)
    if any(
        marker in prompt
        for marker in (
            "Ты проектируешь новый акт автономной кампании",
            "Создай различимую карточку NPC",
            "Ты имитируешь живого игрока",
            "Ты проверяешь фактическое состояние цели сцены",
            "Ты куратор живых тезисов сцены",
            "Ты Memory Scribe",
        )
    ):
        output = _dispatch_json(prompt)
    else:
        CALLS["dm"] += 1
        if _consume_dm_failure_budget():
            self.last_telemetry = {
                "status": "transport_error",
                "error": "planned mock provider failure",
                "mock": True,
            }
            raise LLMProviderError("planned mock provider failure")
        if "You are roleplaying one specific character" in prompt:
            CALLS["actor_prompt"] += 1
            # Actor-mode must contain actual attributed speech so the indexed
            # claim extractor can persist sourced beliefs. Narrator-mode remains
            # a neutral objective scene consequence.
            output = (
                f"— Я лично видел след номер {CALLS['dm']} у входа, "
                "но не могу подтвердить слухи о его происхождении, — говорит собеседник."
            )
        else:
            CALLS["narrator_prompt"] += 1
            if CALLS["narrator_prompt"] == 1:
                print("MOCK_FIRST_NARRATOR_PROMPT", prompt[:900].replace("\\n", " "))
            output = (
                f"ДМ подтверждает конкретное последствие хода {CALLS['dm']}: группа получает "
                "новое наблюдаемое свидетельство, меняет подход и на шаг приближается к цели сцены."
            )
    self.last_telemetry = {
        "status": "completed",
        "finish_reason": "stop",
        "response_characters": len(output),
        "reasoning_characters": 0,
        "usage": {"completion_tokens": max(1, len(output) // 4)},
        "mock": True,
    }
    yield output


async def main() -> None:
    LLMProvider.generate_stream = deterministic_generate_stream
    LLMProvider.generate_json = deterministic_generate_json
    try:
        from .run_realistic_simulation import run_realistic_simulation
    except ImportError:
        from run_realistic_simulation import run_realistic_simulation
    await run_realistic_simulation()
    print("MOCK_CALLS", json.dumps(CALLS, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main())
