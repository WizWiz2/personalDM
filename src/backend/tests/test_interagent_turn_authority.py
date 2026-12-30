import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.turn_authority_validator import NarrationFindings
from app.db.repositories.campaign_repo import CampaignRepository
from app.db.repositories.entity_repo import EntityRepository
from app.db.repositories.location_repo import LocationRepository
from app.db.repositories.scene_repo import SceneRepository
from app.models.campaign import CampaignCreate, CampaignUpdate
from app.models.character import CharacterCreate
from app.models.location import LocationCreate
from app.models.narration_validation import NarrationValidationResult
from app.models.provider_config import ProviderConfigRead
from app.models.scene import SceneCreate
from app.models.turn import ChatMessage
from app.models.turn_authority import PlannedNpcIntroduction
from app.providers.llm_provider import LLMProviderTruncatedError
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline
from app.services.context_compiler import ContextCompiler
from app.services.npc_identity_binding import IdentityBindingDecision
from app.services.role_model_router import ModelRole, RoleModelSelection
from app.services.turn_authority_planner import (
    CoordinatedTurnPlan,
    SemanticPlanReview,
    TurnAuthorityPlanner,
)
from app.services.turn_authority_service import TurnAuthorityService
from app.services.turn_authority_validator import TurnAuthorityValidator
from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
from app.services.turn_planner import ActionSequencePlan, ActionStepPlan


class FakeControlRouter:
    def __init__(self, plan: CoordinatedTurnPlan):
        self.plan = plan
        self.narration_validation_calls = 0

    async def resolve(self, campaign_id, role):
        # The semantic narration guard may ask for a dedicated evaluator. Returning None exercises
        # its documented fallback to the validator selection supplied by the caller.
        assert role == ModelRole.EVALUATOR
        return None

    async def generate_json(
        self,
        provider,
        selection,
        messages,
        *,
        max_tokens,
        temperature,
        response_model,
    ):
        if response_model is CoordinatedTurnPlan:
            return self.plan.model_dump(mode="json")
        if response_model is SemanticPlanReview:
            return {"verdict": "pass", "summary": "План согласован.", "issues": []}
        if response_model is IdentityBindingDecision:
            return {
                "designation_kind": "description",
                "binding_source": "planned_outcome",
                "introduction_index": 0,
                "participation": "encountered",
                "designation": "role_reference",
                "encounter_source": "planned_outcome",
                "encounter_evidence": self.plan.observable_consequences[0],
                "designation_source": "planned_outcome",
                "designation_evidence": self.plan.observable_consequences[0],
                "reason": "The role designation refers to the person opening the door.",
            }
        if isinstance(response_model, type) and issubclass(response_model, NarrationFindings):
            self.narration_validation_calls += 1
            frame = json.loads(messages[1].content.split("[TURN FACTS]\n", 1)[1].split("\n\n", 1)[0])
            return {"physical_people": [{"sentence": "S0", "cast_ref": k} for k, p in frame["physical_cast"].items()
                                         if p["name"] in {"Рэт", "Ночной дежурный"}]}
        raise AssertionError(response_model)


async def _world(db_session: AsyncSession):
    campaign_id = uuid4()
    campaigns = CampaignRepository(db_session)
    entities = EntityRepository(db_session)
    locations = LocationRepository(db_session)
    scenes = SceneRepository(db_session)
    await campaigns.create(campaign_id, CampaignCreate(name="Authority contract"))
    alley = await locations.create(campaign_id, LocationCreate(canonical_name="Переулок"))
    player = await entities.create_character(
        campaign_id,
        CharacterCreate(canonical_name="Рэт", current_location_id=alley.id),
    )
    known_absent = await entities.create_character(
        campaign_id,
        CharacterCreate(canonical_name="Шептун"),
    )
    await campaigns.update(campaign_id, CampaignUpdate(player_character_id=player.id))
    scene = await scenes.create(
        campaign_id,
        SceneCreate(title="У фабрики", location_id=alley.id),
    )
    await scenes.add_participant(scene.id, player.id, allow_movement=True)
    await db_session.commit()
    return campaign_id, player, known_absent, scene


@pytest.mark.asyncio
async def test_routed_protagonist_never_receives_an_autonomous_beat(
    db_session: AsyncSession,
):
    """PC turns use second-person prose; third-person NPC beat checks cannot apply."""
    campaign_id, player, _absent, scene = await _world(db_session)
    authority = await TurnAuthorityService(db_session).build(
        campaign_id=campaign_id,
        trigger_turn_id=uuid4(),
        player_input="Я осматриваю дверь.",
        source_scene_id=scene.id,
        target_scene_id=scene.id,
        plan=CoordinatedTurnPlan(
            player_intent="Осмотреть дверь.",
            resolution="conversation",
        ),
        acting_character_id=player.id,
    )
    assert authority.player_character_id == player.id
    assert authority.beat_owner_id is None
    assert authority.beat_owner_name is None
    assert authority.acting_character_id is None
    assert authority.scene_disposition != "actor_turn"


@pytest.mark.asyncio
async def test_explicit_npc_actor_keeps_its_beat(
    db_session: AsyncSession,
):
    """Filtering the protagonist must not disable an actual present NPC's beat."""
    campaign_id, _player, _absent, scene = await _world(db_session)
    place = await SceneRepository(db_session).get_location_id(scene.id)
    npc = await EntityRepository(db_session).create_character(
        campaign_id,
        CharacterCreate(canonical_name="Грета", current_location_id=place),
    )
    await SceneRepository(db_session).add_participant(
        scene.id, npc.id, allow_movement=True,
    )
    authority = await TurnAuthorityService(db_session).build(
        campaign_id=campaign_id,
        trigger_turn_id=uuid4(),
        player_input="Спрашиваю Грету.",
        source_scene_id=scene.id,
        target_scene_id=scene.id,
        plan=CoordinatedTurnPlan(
            player_intent="Поговорить с Гретой.",
            resolution="conversation",
        ),
        acting_character_id=npc.id,
    )
    assert authority.beat_owner_id == npc.id
    assert authority.beat_owner_name == "Грета"
    assert authority.acting_character_id == npc.id


def _planned_doorman() -> CoordinatedTurnPlan:
    return CoordinatedTurnPlan(
        player_intent="Постучать в дверь и поговорить с тем, кто откроет.",
        resolution="conversation",
        npc_introductions=[
            PlannedNpcIntroduction(
                canonical_name="Дежурный фабрики",
                role="ночной дежурный",
                description=(
                    "Усталый ночной дежурный фабрики, осторожный с незнакомцами и привыкший "
                    "держаться у двери, пока не поймёт цель визита."
                ),
                appearance=(
                    "Коренастый мужчина около пятидесяти лет с небритым лицом, короткими седыми "
                    "волосами, тёмной рабочей курткой и тяжёлым фонарём на ремне."
                ),
                voice="Низкий хрипловатый голос; отвечает короткими настороженными фразами.",
                reason="Игрок прямо постучал в обитаемую фабрику.",
                temporary_name=True,
            )
        ],
        observable_consequences=["Дверь открывает Дежурный фабрики."],
        ending_hook="Дежурный ждёт вопроса.",
    )


def _selection(campaign_id):
    config = ProviderConfigRead(
        id=uuid4(),
        campaign_id=campaign_id,
        base_url="http://localhost:11434/v1",
        model_name="fake-control",
        has_api_key=False,
        context_window=4096,
        created_at=datetime.now(UTC),
    )
    return RoleModelSelection(
        role=ModelRole.PLANNER,
        config=config,
        api_key=None,
        fallback_config=config,
        fallback_api_key=None,
        source="test",
    )


@pytest.mark.interagent_contract_enforced
@pytest.mark.asyncio
async def test_planner_authority_validator_and_materializer_share_one_new_npc_contract(
    db_session: AsyncSession,
):
    campaign_id, _player, _known_absent, scene = await _world(db_session)
    expected = _planned_doorman()
    router = FakeControlRouter(expected)
    selection = _selection(campaign_id)

    planner = TurnAuthorityPlanner(router)
    plan = await planner.plan(
        selection,
        [
            ChatMessage(role="system", content="Current scene: alley"),
            ChatMessage(role="user", content="Стучу в фабрику"),
        ],
    )
    # The model may propose a descriptive designation, but without personal-name evidence the
    # authority boundary owns canonicalization and collapses it to the grounded temporary role.
    assert plan.npc_introductions[0].canonical_name == "Ночной дежурный"
    assert plan.npc_introductions[0].temporary_name is True
    authority = await TurnAuthorityService(db_session).build(
        campaign_id=campaign_id,
        trigger_turn_id=uuid4(),
        player_input="Стучу в фабрику",
        source_scene_id=scene.id,
        target_scene_id=scene.id,
        plan=plan,
        acting_character_id=None,
    )

    assert authority.allowed_new_npc_names == ["Ночной дежурный"]
    assert authority.allowed_new_npcs[0].temporary_name is True
    assert "Шептун" in authority.known_absent_character_names

    materialized = await TurnOutcomeMaterializer(db_session).materialize(
        authority,
        source_turn_id=uuid4(),
    )
    validator_selection = RoleModelSelection(
        role=ModelRole.NARRATION_VALIDATOR,
        config=selection.config,
        api_key=None,
        fallback_config=selection.fallback_config,
        fallback_api_key=None,
        source="test",
    )
    verdict = await TurnAuthorityValidator(router).validate(
        validator_selection,
        authority,
        "На стук дверь открывает Ночной дежурный и смотрит на Рэта.",
    )
    assert verdict.verdict == "pass"
    assert verdict.violations == []
    # One validator call per narration: no second semantic re-review.
    assert router.narration_validation_calls == 1

    assert len(materialized.introduced_character_ids) == 1
    introduced_id = materialized.introduced_character_ids[0]
    introduced = await EntityRepository(db_session).get_character(introduced_id)
    assert introduced is not None
    assert introduced.canonical_name == "Ночной дежурный"
    assert introduced.custom_fields["temporary_name"] is True
    assert introduced.custom_fields["role"] == "ночной дежурный"
    participants = await SceneRepository(db_session).get_participants(scene.id)
    assert introduced_id in participants


def test_auto_success_movement_without_structured_boundary_is_invalid():
    with pytest.raises(ValidationError):
        CoordinatedTurnPlan(
            player_intent="Выйти из переулка в таверну.",
            resolution="sequence",
            action_sequence=ActionSequencePlan(
                steps=[
                    ActionStepPlan(
                        action_type="movement",
                        intent="Идти в таверну",
                        resolution="auto_success",
                        safe_mundane=True,
                        observable_outcome="Герой приходит в таверну.",
                    )
                ]
            ),
            ending_hook="В таверне.",
        )


@pytest.mark.asyncio
async def test_actor_context_never_lists_player_under_other_present_npcs(
    db_session: AsyncSession,
):
    campaign_id, player, _known_absent, scene = await _world(db_session)
    scene_repo = SceneRepository(db_session)
    npc = await EntityRepository(db_session).create_character(
        campaign_id,
        CharacterCreate(
            canonical_name="Грета",
            current_location_id=await scene_repo.get_location_id(scene.id),
        ),
    )
    await scene_repo.add_participant(scene.id, npc.id, allow_movement=True)

    messages, metadata = await ContextCompiler(db_session, context_providers=[]).compile_context(
        campaign_id,
        acting_character_id=npc.id,
        scene_id=scene.id,
        current_user_content="Что вы видели?",
    )
    system = messages[0].content
    assert "[PLAYER-CONTROLLED PROTAGONIST: Рэт]" in system
    other_npcs = system.split("[Other Present NPCs]", 1)[1]
    assert "- Рэт (Status:" not in other_npcs
    assert metadata["player_controlled_protagonist_id"] == str(player.id)


class StopWithoutPunctuationProvider:
    def __init__(self):
        self.last_telemetry = {}

    async def generate_stream(self, *args, **kwargs):
        self.last_telemetry = {"finish_reason": "stop", "status": "truncated"}
        raise LLMProviderTruncatedError(
            "LLM produced unfinished response",
            partial_text="Ответ заканчивается именем Рэт",
        )
        yield  # pragma: no cover


@pytest.mark.asyncio
async def test_explicit_provider_stop_beats_terminal_punctuation_heuristic(
    db_session: AsyncSession,
):
    campaign_id = uuid4()
    config = ProviderConfigRead(
        id=uuid4(),
        campaign_id=campaign_id,
        base_url="http://localhost:11434/v1",
        model_name="fake-narrator",
        has_api_key=False,
        context_window=4096,
        created_at=datetime.now(UTC),
    )
    selection = RoleModelSelection(
        role=ModelRole.NARRATOR,
        config=config,
        api_key=None,
        fallback_config=config,
        fallback_api_key=None,
        source="test",
    )
    pipeline = AuthorityNarrationPipeline(
        db_session,
        router=object(),
        provider=StopWithoutPunctuationProvider(),
    )
    text, telemetry = await pipeline._generate_text(
        [ChatMessage(role="system", content="Narrate")],
        selection,
        temperature=0.2,
    )
    assert text == "Ответ заканчивается именем Рэт"
    assert telemetry["completion_recovered_from_false_punctuation_truncation"] is True


@pytest.mark.asyncio
async def test_people_left_behind_by_a_typed_trip_are_present_before_departure(
    db_session: AsyncSession,
):
    """verify274 T7: «жму Варну руку, возвращаюсь в трактир». Varn shook hands before the trip, so
    he is not a known-absent person of this turn; prose of the handshake was rejected twice."""
    campaign_id, player, _absent, yard = await _world(db_session)
    locations, scenes, entities = (
        LocationRepository(db_session), SceneRepository(db_session), EntityRepository(db_session))
    inn = await locations.create(campaign_id, LocationCreate(canonical_name="Трактир"))
    rider = await entities.create_character(
        campaign_id, CharacterCreate(canonical_name="Варн", current_location_id=yard.location_id))
    await scenes.add_participant(yard.id, rider.id, allow_movement=True)
    hall = await scenes.create(campaign_id, SceneCreate(title="Зал", location_id=inn.id))
    await scenes.add_participant(hall.id, player.id, allow_movement=True)
    await db_session.commit()

    authority = await TurnAuthorityService(db_session).build(
        campaign_id=campaign_id, trigger_turn_id=uuid4(),
        player_input="Жму Варну руку и возвращаюсь в трактир.",
        source_scene_id=yard.id, target_scene_id=hall.id, plan=None, acting_character_id=None,
    )
    assert authority.present_before_departure == ["Варн"]
    assert "Варн" not in authority.known_absent_character_names
    assert "Шептун" in authority.known_absent_character_names
    assert authority.validator_payload()["present_before_departure"] == ["Варн"]
