"""P24: a person encountered on entering a new room cannot occupy the departure slot."""

from types import SimpleNamespace

import pytest

from app.db.repositories.location_repo import LocationRepository
from app.db.repositories.scene_repo import SceneRepository
from app.db.repositories.turn_repo import TurnRepository
from app.db.tables import Character
from app.models.location import LocationUpdate
from app.models.player_intent import PlayerActionIntent, PlayerIntentContract
from app.models.turn import ChatMessage, TurnCreate
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.action_sequence_executor import ActionSequenceExecutor
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from tests.test_qa219_regressions import _world

pytestmark = pytest.mark.interagent_contract_enforced


def _trip(origin, destination=None):
    return PlayerIntentContract(
        summary="Зайти в мастерскую и поздороваться.",
        addressed_response_requested=True,
        actions=[
            PlayerActionIntent(
                action_type="movement",
                intent="Войти в мастерскую",
                destination_location="Мастерская",
                destination_location_id=destination,
                destination_parent_location_id=None if destination else origin,
            )
        ],
    )


@pytest.mark.asyncio
async def test_departure_keeper_never_offered_for_destination(db_session):
    cid, origin, target, *_ = await _world(db_session)
    for place in (origin, target):
        await LocationRepository(db_session).update(
            place, LocationUpdate(custom_fields={"resident_role": "мастер"})
        )
    compiler = ActionPlanCompiler(db_session)
    assert await compiler.resident_slots(cid, _trip(origin, target)) == [
        (str(target), "мастер", False)
    ]
    assert await compiler.resident_slots(cid, _trip(origin)) == []


class Encounter:
    async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
        if "patches" in response_model.model_fields:
            return {
                "patches": [
                    {
                        "action_index": 0,
                        "name": "Мастерская",
                        "resident_role": "мастер",
                        "profile": "Небольшая рабочая комната с верстаком и печью у дальней стены. Свет из окна падает прямо на инструменты.",
                    }
                ]
            }
        return response_model.model_validate(
            {
                "action_outcomes": [
                    {
                        "action_index": 0,
                        "resolution": "auto_success",
                        "observable_outcome": "Вера входит.",
                        "safe_mundane": True,
                    }
                ],
                "npc_introductions": [
                    {
                        "cast_id": "npc:1",
                        "canonical_name": "Мастер",
                        "role": "мастер",
                        "reason": "За работой в мастерской.",
                        "temporary_name": True,
                        "description": "Человек за верстаком подгоняет планку по размеру.",
                        "appearance": "Пожилой мужчина в кожаном фартуке с пятнами клея.",
                        "after_action_index": 0,
                        "resident_slot": None,
                    }
                ],
                "response_speaker_name": "newcomer",
                "response_after_action_index": 0,
            }
        ).model_dump()


@pytest.mark.asyncio
async def test_contact_bound_to_executed_entry_and_new_room(file_db):
    async with file_db() as session:
        cid, origin, _, hero, old, _, scene = await _world(session)
        contract = _trip(origin)
        resolver = TurnOutcomeResolver(Encounter())
        decision = await resolver.resolve(
            SimpleNamespace(),
            [ChatMessage(role="system", content="Physically present characters: Вера")],
            contract.summary,
            contract,
            known_cast={str(old): "Алиса"},
            resident_slots=[],
        )
        [person] = decision.npc_introductions
        assert (person.local_ref, person.resident_slot, person.after_action_index) == (
            "npc:1",
            None,
            0,
        )
        plan = await ActionPlanCompiler(session).compile(
            cid, contract, decision, player_input=contract.summary
        )
        user = await TurnRepository(session).create(
            cid, TurnCreate(role="user", content=contract.summary, scene_id=scene)
        )

        async def authority(target):
            return await TurnAuthorityService(session).build(
                campaign_id=cid,
                trigger_turn_id=user.id,
                player_input=contract.summary,
                source_scene_id=scene,
                target_scene_id=target,
                plan=plan,
                acting_character_id=None,
            )

        blocked = await ActionSequenceExecutor(session).execute(
            cid, scene, user.id, plan.action_sequence
        )
        assert blocked.steps[0].status == "blocked"
        plan.scene_transition.execution_report = blocked.model_dump(mode="json")
        refused = await authority(scene)
        assert not refused.allowed_new_npcs and not refused.addressed_response
        compiler = ActionPlanCompiler(session)
        missing = await compiler.missing_destination_profiles(cid, contract, decision)
        decision = await resolver.enrich_destination_profiles(
            SimpleNamespace(), contract.summary, decision, missing
        )
        plan = await compiler.compile(cid, contract, decision, player_input=contract.summary)
        user = await TurnRepository(session).create(
            cid, TurnCreate(role="user", content=contract.summary, scene_id=scene)
        )
        report = await ActionSequenceExecutor(session).execute(
            cid, scene, user.id, plan.action_sequence
        )
        plan.scene_transition.execution_report = report.model_dump(mode="json")
        target = report.final_scene_id
        assert target != scene
        allowed = await authority(target)
        room = await SceneRepository(session).get_location_id(target)
        assert room and room != origin
        assert [n.resident_slot for n in allowed.allowed_new_npcs] == [str(room)]
        assert allowed.addressed_response.speaker_name == allowed.allowed_new_npcs[0].canonical_name
        await TurnOutcomeMaterializer(session).materialize(allowed, source_turn_id=user.id)
        await session.commit()
    async with file_db() as check:
        [created] = set(await SceneRepository(check).get_participants(target)) - {hero}
        assert created != old
        assert (await check.get(Character, str(created))).current_location_id == str(room)
        assert (await check.get(Character, str(old))).current_location_id == str(origin)


def test_destination_encounter_cannot_precede_last_movement():
    from pydantic import ValidationError
    from app.services.turn_outcome_resolver import _outcome_wire_model

    wire = _outcome_wire_model(
        2, movement_indices={0, 1}, new_destination_contact=True, known_cast={}
    )
    raw = {
        "action_outcomes": [
            {"action_index": i, "resolution": "auto_success", "observable_outcome": "Вошла."}
            for i in range(2)
        ],
        "npc_introductions": [
            {
                "cast_id": "npc:1",
                "canonical_name": "Мастер",
                "role": "мастер",
                "reason": "Работает у окна.",
                "after_action_index": 1,
                "description": "Человек за верстаком подгоняет планку по размеру.",
                "appearance": "Пожилой мужчина в кожаном фартуке с пятнами клея.",
            }
        ],
    }
    assert wire.model_validate(raw).npc_introductions[0].after_action_index == 1
    raw["npc_introductions"][0]["after_action_index"] = 0
    with pytest.raises(ValidationError):
        wire.model_validate(raw)
