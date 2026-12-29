from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from app.models.player_intent import PlayerIntentContract
from app.providers.llm_provider import LLMProvider
from app.services.turn_outcome_resolver import (
    TurnOutcomeDecisionDraft,
    _outcome_wire_model,
    normalize_outcome_draft,
)
from app.services.turn_planner import TurnPlanningError


def _movement_contract() -> PlayerIntentContract:
    return PlayerIntentContract.model_validate(
        {
            "summary": "Кай идёт в коридор.",
            "actions": [
                {
                    "action_type": "movement",
                    "intent": "Выйти в коридор.",
                    "destination_location": "Коридор",
                }
            ],
        }
    )


def test_nonblocked_outcome_discards_stray_blocking_reason() -> None:
    draft = TurnOutcomeDecisionDraft.model_validate(
        {
            "action_outcomes": [
                {
                    "action_index": 0,
                    "resolution": "auto_success",
                    "safe_mundane": True,
                    "observable_outcome": "Кай выходит в коридор.",
                    "blocking_reason": "none",
                }
            ]
        }
    )

    decision = normalize_outcome_draft(draft, _movement_contract())

    assert decision.action_outcomes[0].blocking_reason is None
    assert decision.action_outcomes[0].safe_mundane is True


def test_stable_npc_without_identity_evidence_is_downgraded_to_temporary_role() -> None:
    draft = TurnOutcomeDecisionDraft.model_validate(
        {
            "action_outcomes": [
                {
                    "action_index": 0,
                    "resolution": "auto_success",
                    "observable_outcome": "Кай встречает дежурного.",
                }
            ],
            "npc_introductions": [
                {
                    "canonical_name": "Роэн",
                    "role": "дежурный",
                    "description": "Дежурный в тёмной рабочей куртке спокойно стоит у входа в помещение.",
                    "appearance": "Короткие волосы, простая одежда и связка служебных ключей на поясе.",
                    "temporary_name": False,
                    "personal_name_evidence": None,
                    "reason": "Игрок непосредственно встречает дежурного у входа.",
                }
            ],
        }
    )

    decision = normalize_outcome_draft(draft, _movement_contract())

    npc = decision.npc_introductions[0]
    assert npc.temporary_name is True
    assert npc.personal_name_evidence is None


def test_unbacked_complication_is_disabled_instead_of_failing_schema() -> None:
    draft = TurnOutcomeDecisionDraft.model_validate(
        {
            "action_outcomes": [
                {"action_index": 0, "resolution": "auto_success"}
            ],
            "allow_new_complication": True,
            "complication_source": None,
        }
    )

    decision = normalize_outcome_draft(draft, _movement_contract())

    assert decision.allow_new_complication is False
    assert decision.complication_source is None


def test_missing_frozen_action_outcome_still_fails_closed() -> None:
    draft = TurnOutcomeDecisionDraft.model_validate({"action_outcomes": []})

    with pytest.raises(TurnPlanningError, match="did not preserve frozen action coverage"):
        normalize_outcome_draft(draft, _movement_contract())


@pytest.mark.parametrize("resolution", ["success", "успех", "pending_player_choice"])
def test_resolution_is_a_typed_enum_at_the_wire_boundary(resolution: str) -> None:
    with pytest.raises(ValidationError):
        TurnOutcomeDecisionDraft.model_validate(
            {"action_outcomes": [{"action_index": 0, "resolution": resolution}]}
        )
    schema = LLMProvider._strict_schema(
        LLMProvider._compact_schema(_outcome_wire_model(2).model_json_schema())
    )
    assert '"enum":["auto_success","requires_choice","blocked"]' in json.dumps(
        schema, separators=(",", ":")
    )

def test_typed_outcome_keeps_its_reaction_and_drops_an_unbound_beat() -> None:
    draft = TurnOutcomeDecisionDraft.model_validate(
        {
            "action_outcomes": [
                {
                    "action_index": 0,
                    "resolution": "auto_success",
                    "safe_mundane": True,
                    "observable_outcome": "Мария и Анна открыли ставни.",
                    "reaction": "Мария на миг поднимает взгляд.",
                }
            ],
            "character_beats": ["Мария и Анна продолжают свои обычные дела."],
        }
    )

    decision = normalize_outcome_draft(draft, _movement_contract())

    assert decision.character_beats == ["Мария на миг поднимает взгляд."]
    assert "Мария и Анна открыли ставни." in decision.observable_consequences


def test_invalid_npc_introductions_are_dropped_without_failing_outcome_draft() -> None:
    """CJK/garbage grounded roles must not kill ExactTurnOutcomeDecisionDraft."""
    from app.services.turn_outcome_resolver import _outcome_wire_model

    wire = _outcome_wire_model(1, allow_choice=True)
    draft = wire.model_validate(
        {
            "action_outcomes": [
                {
                    "action_index": 0,
                    "resolution": "auto_success",
                    "safe_mundane": True,
                    "observable_outcome": "Кай спокойно выходит в коридор.",
                }
            ],
            "npc_introductions": [
                {
                    "canonical_name": "未知的人",
                    "role": "未知角色",
                    "description": "A completely fabricated person description that is long enough.",
                    "appearance": "A completely fabricated appearance string that is long enough.",
                    "temporary_name": True,
                    "reason": "Model invented a person without grounded role evidence.",
                },
                {
                    "canonical_name": "Дежурный",
                    "role": "дежурный",
                    "description": "Дежурный в тёмной рабочей куртке спокойно стоит у входа в помещение.",
                    "appearance": "Короткие волосы, простая одежда и связка служебных ключей на поясе.",
                    "temporary_name": True,
                    "reason": "Игрок непосредственно встречает дежурного у входа.",
                },
            ],
        }
    )

    assert len(draft.npc_introductions) == 1
    assert draft.npc_introductions[0].canonical_name == "Дежурный"
    decision = normalize_outcome_draft(draft, _movement_contract())
    assert len(decision.npc_introductions) == 1
    assert decision.action_outcomes[0].resolution == "auto_success"


def test_blocked_outcome_requires_authoritative_evidence_quote() -> None:
    wire = _outcome_wire_model(
        1,
        allow_choice=False,
        evidence="Мария ранее сказала: «Я не принимаю таких условий».",
    )

    with pytest.raises(ValueError, match="authoritative-context evidence"):
        wire.model_validate(
            {
                "npc_introductions": [],
                "action_outcomes": [
                    {
                        "action_index": 0,
                        "resolution": "blocked",
                        "blocking_reason": "Мария отказывается.",
                        "blocking_evidence_quote": "Мне просто не нравится запрос игрока.",
                    }
                ]
            }
        )

    parsed = wire.model_validate(
        {
            "npc_introductions": [],
            "action_outcomes": [
                {
                    "action_index": 0,
                    "resolution": "blocked",
                    "blocking_reason": "Мария отказывается от этих условий.",
                    "blocking_evidence_quote": "Я не принимаю таких условий",
                }
            ]
        }
    )
    assert parsed.action_outcomes[0].resolution == "blocked"


def test_blocker_selects_source_id_without_copying_quote() -> None:
    wire = _outcome_wire_model(
        1, allow_choice=False,
        evidence="[Current Scene]\nМария ранее сказала: «Я не принимаю таких условий».\nДверь открыта.",
    )
    parsed = wire.model_validate({
        "npc_introductions": [],
        "action_outcomes": [{
            "action_index": 0, "resolution": "blocked",
            "blocking_reason": "Мария отказывается от этих условий.",
            "blocking_evidence_ref": "E1",
        }],
    })
    assert parsed.action_outcomes[0].resolution == "blocked"
    assert parsed.action_outcomes[0].blocking_evidence_quote == (
        "Мария ранее сказала: «Я не принимаю таких условий»."
    )
    with pytest.raises(ValueError):
        wire.model_validate({
            "npc_introductions": [],
            "action_outcomes": [{
                "action_index": 0, "resolution": "blocked",
                "blocking_reason": "Мария отказывается.", "blocking_evidence_ref": "E99",
            }],
        })


def test_existing_addressee_cannot_be_reintroduced_as_new_person() -> None:
    wire = _outcome_wire_model(0, allow_choice=False, allow_introductions=False)
    assert wire.model_validate({
        "action_outcomes": [], "npc_introductions": [],
        "observable_consequences": ["Мария отвечает на вопрос."],
    }).action_outcomes == []
    with pytest.raises(ValueError):
        wire.model_validate({
            "action_outcomes": [],
            "npc_introductions": [{
                "canonical_name": "Мария", "role": "дежурная",
                "description": "Дежурная в тёмной рабочей куртке спокойно стоит у входа.",
                "appearance": "Короткие волосы, простая одежда и связка ключей на поясе.",
                "reason": "Отвечает на вопрос.",
            }],
            "observable_consequences": ["Мария отвечает на вопрос."],
        })


def test_evidence_matching_tolerates_context_line_wrapping() -> None:
    wire = _outcome_wire_model(1, allow_choice=False, evidence="Дверь закрыта\nна засов.")
    parsed = wire.model_validate({
        "npc_introductions": [],
        "action_outcomes": [{
            "action_index": 0, "resolution": "blocked", "blocking_reason": "Засов закрыт.",
            "blocking_evidence_quote": "закрыта на засов",
        }],
    })
    assert parsed.action_outcomes[0].resolution == "blocked"


def test_long_source_anchor_survives_provider_resolver_roundtrip() -> None:
    wire = _outcome_wire_model(1, allow_choice=False, evidence="Дверь заперта. " * 55)
    payload = {
        "npc_introductions": [],
        "action_outcomes": [{"action_index": 0, "resolution": "blocked",
                             "blocking_reason": "Дверь заперта.", "blocking_evidence_ref": "E0"}],
    }
    first = wire.model_validate(payload).model_dump(mode="json")
    assert wire.model_validate(first).action_outcomes[0].resolution == "blocked"


def test_addressed_question_needs_an_external_result_and_leaves_words_to_the_narrator():
    wire = _outcome_wire_model(0, allow_choice=False, allow_introductions=False)
    assert "direct_response" not in wire.model_json_schema()["properties"]
    contract = PlayerIntentContract(summary="Спрашиваю, откуда он знает моё имя.",
                                    addressed_response_requested=True)
    draft = wire.model_validate({
        "action_outcomes": [], "npc_introductions": [],
        "observable_consequences": ["Контактное лицо кивает и опускает руку."],
    })
    result = normalize_outcome_draft(draft, contract)
    assert result.observable_consequences == ["Контактное лицо кивает и опускает руку."]
    assert result.npc_introductions == []


def test_unsupported_ordinary_travel_block_resolves_without_invented_obstacle() -> None:
    wire = _outcome_wire_model(
        1,
        allow_choice=False,
        evidence="Вход открыт. Обычный проход доступен.",
        ordinary_movement_destinations={0: "Прачечная соседнего дома"},
    )

    parsed = wire.model_validate({
        "npc_introductions": [],
        "action_outcomes": [{
            "action_index": 0,
            "resolution": "blocked",
            "blocking_reason": "Путь закрыт.",
            "blocking_evidence_quote": "Запертая дверь",
        }],
    })

    assert parsed.action_outcomes[0].resolution == "auto_success"
    assert parsed.action_outcomes[0].blocking_reason is None
    assert parsed.observable_consequences == [
        "Переход в место «Прачечная соседнего дома» завершён."
    ]


def test_observation_can_report_newly_discovered_negative_result_without_context_quote() -> None:
    wire = _outcome_wire_model(
        1,
        allow_choice=False,
        evidence="В комнате лежат системные журналы.",
        observation_indices={0},
    )
    parsed = wire.model_validate({
        "npc_introductions": [],
        "action_outcomes": [{
            "action_index": 0,
            "resolution": "blocked",
            "blocking_reason": "В доступных записях нет следов взлома.",
            "observable_outcome": "Проверенные журналы не содержат следов взлома.",
        }],
    })
    assert parsed.action_outcomes[0].resolution == "blocked"
    assert parsed.action_outcomes[0].blocking_evidence_quote is None




@pytest.mark.asyncio
async def test_contact_seeking_without_introduction_resolves_with_nobody_appearing() -> None:
    """Regression (B playtest turn 4): alone in a new place, asking for Степан, the planner
    introduces nobody. The turn must resolve (nobody appears), not fail closed."""
    from types import SimpleNamespace

    from app.models.turn import ChatMessage
    from app.services.turn_outcome_resolver import TurnOutcomeResolver

    class _Router:
        def __init__(self):
            self.calls = []

        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            del provider, selection, kwargs
            self.calls.append(messages[-1].content)
            return {
                "action_outcomes": [{
                    "action_index": 0,
                    "resolution": "auto_success",
                    "observable_outcome": "Кай приходит в слободу и спрашивает о Степане.",
                }],
                "npc_introductions": [],
                "response_speaker_name": "Степан",
                "observable_consequences": ["Степана поблизости не видно."],
            }

    contract = PlayerIntentContract.model_validate({
        "summary": "Иду в трактирную слободу и ищу Степана, чтобы поговорить.",
        "actions": [{
            "action_type": "movement",
            "intent": "Пойти в трактирную слободу.",
            "destination_location": "Трактирная слобода",
        }],
        "addressed_response_requested": True,
        "addressed_character_name": "Степан",
    })
    context = [ChatMessage(role="system", content="Physically present characters: Кай")]
    router = _Router()

    decision = await TurnOutcomeResolver(router).resolve(
        SimpleNamespace(), context, "Иду в слободу, хочу поговорить со Степаном.", contract,
        force_introduce_contact=True,
    )

    assert decision.npc_introductions == []
    assert decision.action_outcomes[0].resolution == "auto_success"
    assert "Степана поблизости не видно." in decision.observable_consequences
    # Guidance is optional and offered once; there is no forced re-ask.
    assert len(router.calls) == 1
    assert "CONTACT-SEEKING" in router.calls[0]


@pytest.mark.asyncio
async def test_travel_shows_the_destinations_typed_cast_and_binds_its_addressee() -> None:
    """Regression (B5 T10): returning to the inn, the resolver never saw the host standing there
    and resolved «Савелий не обнаружен». The destination's typed occupants are now authority."""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.models.turn import ChatMessage
    from app.services.turn_outcome_resolver import TurnOutcomeResolver

    class _Router:
        def __init__(self):
            self.schemas = []

        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            self.schemas.append(response_model.model_json_schema())
            return {
                "action_outcomes": [{"action_index": 0, "resolution": "auto_success",
                                     "observable_outcome": "Кай входит в трактир."}],
                "npc_introductions": [], "response_speaker_name": "Савелий",
            }

    inn, host = uuid4(), uuid4()
    contract = PlayerIntentContract.model_validate({
        "summary": "Иду в трактир и спрашиваю хозяина.",
        "actions": [{"action_type": "movement", "intent": "Вернуться в трактир.",
                     "destination_location": "Трактир", "destination_location_id": inn}],
        "addressed_character_id": host, "addressed_response_requested": True, "addressed_character_name": "Савелий",
    })
    router = _Router()
    decision = await TurnOutcomeResolver(router).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content="Physically present characters: Рыбак")],
        "Иду в трактир, спрошу Савелия.", contract, known_places={str(inn): "Трактир"},
        destination_cast={str(inn): {str(host): "Савелий"}},
    )

    assert decision.addressed_response.speaker_id == host
    assert router.schemas[0]["properties"]["response_speaker_name"]["anyOf"][0]["const"] == "Савелий"
    assert decision.npc_introductions == []


def test_a_step_that_brings_someone_carries_their_typed_introduction() -> None:
    person = {
        "canonical_name": "Речник", "role": "речник",
        "description": "Речник, ходивший этой осенью на Ладогу, вернулся в город.",
        "appearance": "Мужчина в промокшем дорожном кафтане и влажной шапке.",
        "reason": "Хозяин послал за ним.",
    }
    wait = PlayerIntentContract.model_validate(
        {"summary": "Илья ждёт речника.", "actions": [{"action_type": "wait", "intent": "Ждать речника."}]}
    )
    draft = TurnOutcomeDecisionDraft.model_validate({
        "action_outcomes": [{
            "action_index": 0, "resolution": "auto_success",
            "observable_outcome": "В трактир входит речник.", "arriving": person,
        }],
        "npc_introductions": [person],
    })

    decision = normalize_outcome_draft(draft, wait)

    [arrival] = decision.npc_introductions
    assert (arrival.canonical_name, arrival.after_action_index, arrival.arrives) == ("Речник", 0, True)


@pytest.mark.asyncio
async def test_known_offscreen_addressee_does_not_require_a_replacement_speaker():
    from types import SimpleNamespace
    from uuid import uuid4

    from app.models.turn import ChatMessage
    from app.services.turn_outcome_resolver import TurnOutcomeResolver

    class Router:
        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate({
                "npc_introductions": [],
                "action_outcomes": [],
                "response_speaker_name": None,
                "observable_consequences": ["Марта не отвечает."],
            }).model_dump()

    contract = PlayerIntentContract(
        summary="Зову Марту.", addressed_character_name="Марта",
        addressed_response_requested=True,
    )
    decision = await TurnOutcomeResolver(Router()).resolve(
        SimpleNamespace(),
        [ChatMessage(role="system", content="Physically present characters: Борм, Тарин")],
        "Зову Марту.", contract,
        known_cast={str(uuid4()): "Марта"},
        resident_slots=[(str(uuid4()), "смотритель", False)],
    )
    assert decision.npc_introductions == []
    assert decision.addressed_response is None


@pytest.mark.asyncio
async def test_bad_thread_review_preserves_the_player_outcome_and_other_reviews():
    from types import SimpleNamespace

    from app.models.game_master import InitiativePolicy
    from app.models.turn import ChatMessage
    from app.services.turn_outcome_resolver import TurnOutcomeResolver

    class Router:
        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate({
                "npc_introductions": [],
                "action_outcomes": [],
                "observable_consequences": ["Елена отвечает на вопрос."],
                "thread_reviews": {
                    "thread_0": {"status": "active", "evidence": "Неподтверждённая цитата"},
                    "thread_1": {"status": "resolved", "evidence": "E0"},
                },
                "world_move": {"thread_id": "thread_0", "kind": "information",
                               "outcome": "Вестник сообщает о задержке."},
            }).model_dump(mode="json")

    context = [ChatMessage(role="system", content="Пропуск уже доставлен.")]
    decision = await TurnOutcomeResolver(Router()).resolve(
        SimpleNamespace(), context, "Елена, что известно?",
        PlayerIntentContract(summary="Спрашиваю Елену."),
        initiative=(InitiativePolicy(world_moves=["information"]), {"sources": [
            {"thread_id": "thread_0", "source": "Найти вестника."},
            {"thread_id": "thread_1", "source": "Доставить пропуск."},
        ]}),
    )
    assert decision.observable_consequences == ["Елена отвечает на вопрос."]
    assert decision.world_move is None
    [closure] = decision.world_thread_closures
    assert (closure.source, closure.evidence) == ("Доставить пропуск.", "Пропуск уже доставлен.")


@pytest.mark.asyncio
@pytest.mark.parametrize("role_only_record", [False, True])
async def test_an_officer_title_misclassified_as_a_name_does_not_abort_the_turn(role_only_record):
    from types import SimpleNamespace

    from app.models.turn import ChatMessage
    from app.services.turn_outcome_resolver import TurnOutcomeResolver

    text = "Ты должен провести меня к старшему офицеру а мы тут плутаем уже который час"
    result = "Проводник указывает, где найти старшего офицера."
    role_only = {
        "canonical_name": "старший офицер", "mentioned_name": "старший офицер",
        "role": "старший офицер", "reason": "Герой хочет к старшему офицеру.",
        "description": "Старший офицер, о котором пока известно только его звание.",
        "appearance": "Герой ещё не видел офицера и ничего не знает о его внешности.",
        "temporary_name": True, "personal_name_evidence": None,
    }

    class Router:
        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate({
                "action_outcomes": [], "npc_introductions": [],
                "absent_people": [role_only] if role_only_record else [],
                "observable_consequences": [result],
            }).model_dump(mode="json")

    decision = await TurnOutcomeResolver(Router()).resolve(
        SimpleNamespace(),
        [ChatMessage(role="system", content="Physically present characters: Герой, Проводник")],
        text, PlayerIntentContract(summary=text, named_absent_people=["старший офицер"]),
        required_absent=("старший офицер",),
    )
    assert decision.observable_consequences == [result]
    assert decision.npc_introductions == []


@pytest.mark.parametrize("speaker, expected", [
    ("Начальник караула", None),
    ("Веденин", "Веденин"),
    ("newcomer", "Грузчик"),
])
def test_optional_speaker_keeps_the_outcome_and_only_binds_authorized_people(speaker, expected):
    wire = _outcome_wire_model(0, present_names=["Веденин", "Глобин"])
    result = "Герой узнаёт, что лодка ушла ночью."
    introductions = [{
        "canonical_name": "Грузчик", "role": "грузчик",
        "description": "Местный рабочий, переносит мокрые сети с причала в сарай.",
        "appearance": "Промокшая рабочая куртка и грубые верёвочные перчатки.",
        "temporary_name": True, "reason": "Герой обращается к работающему на причале грузчику.",
    }] if speaker == "newcomer" else []
    parsed = wire.model_validate({
        "action_outcomes": [], "observable_consequences": [result],
        "response_speaker_name": speaker, "npc_introductions": introductions,
    })
    # Providers validate and serialize before the resolver validates the same wire payload.
    parsed = wire.model_validate(parsed.model_dump(mode="json"))
    decision = normalize_outcome_draft(parsed, PlayerIntentContract(summary="Спрашиваю про лодку."))
    assert decision.observable_consequences == [result]
    assert (decision.addressed_response.speaker_name if decision.addressed_response else None) == expected
    assert [npc.canonical_name for npc in decision.npc_introductions] == (
        ["Грузчик"] if speaker == "newcomer" else []
    )


def test_unknown_request_reference_does_not_create_continuity_or_drop_the_turn():
    from uuid import uuid4

    published = str(uuid4())
    wire = _outcome_wire_model(0, bound_response_speaker="Алиса", recent_request_ids=(published,))
    payload = {
        "action_outcomes": [], "observable_consequences": ["Алиса повторяет своё решение."],
        "response_speaker_name": "Алиса",
        "request_outcome": {"decision": "unchanged", "continuation_of": str(uuid4())},
    }
    rejected = wire.model_validate(payload)
    assert rejected.request_outcome is None
    assert rejected.observable_consequences == payload["observable_consequences"]
    payload["request_outcome"]["continuation_of"] = published
    assert wire.model_validate(payload).request_outcome.continuation_of == published


@pytest.mark.asyncio
async def test_single_addressed_service_decision_is_available_to_later_turns():
    from types import SimpleNamespace
    from uuid import uuid4

    from app.models.turn import ChatMessage
    from app.services.turn_outcome_resolver import TurnOutcomeResolver

    class Router:
        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate({
                "action_outcomes": [{
                    "action_index": 0, "resolution": "auto_success", "npc_response": "accepted",
                    "observable_outcome": "Марта согласилась осмотреть механизм.",
                }],
                "observable_consequences": ["Марта согласилась осмотреть механизм."],
            }).model_dump()

    speaker_id = uuid4()
    request = "Марта, осмотри механизм."
    contract = PlayerIntentContract(
        summary=request, addressed_response_requested=True, addressed_character_name="Марта",
        npc_request_addressee_id=speaker_id,
        actions=[{"action_type": "service", "intent": request, "requested_actor_id": speaker_id}],
    )
    decision = await TurnOutcomeResolver(Router()).resolve(
        SimpleNamespace(),
        [ChatMessage(role="system", content="Physically present characters: Рэт, Марта")],
        request, contract, request_speaker_id=speaker_id,
    )
    assert decision.addressed_response.speaker_id == speaker_id
    assert decision.addressed_response.request_outcome.decision == "accepted"
    assert decision.addressed_response.request_outcome.standalone is False
