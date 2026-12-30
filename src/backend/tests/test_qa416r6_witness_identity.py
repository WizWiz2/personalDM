"""R5: one input asks four questions of two physically present namesakes."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.models.turn import ChatMessage
from app.models.turn_authority import TurnAuthority
from app.services.player_intent_interpreter import PlayerIntentInterpreter
from app.services.turn_outcome_resolver import TurnOutcomeResolver
from tests.test_qa415_meetings import Router

pytestmark = pytest.mark.interagent_contract_enforced


@pytest.mark.asyncio
async def test_four_inquiries_keep_their_own_frozen_witness(file_db):
    from app.db.repositories.campaign_repo import CampaignRepository
    from app.db.repositories.entity_repo import EntityRepository
    from app.db.repositories.scene_repo import SceneRepository
    from app.db.repositories.turn_repo import TurnRepository
    from app.models.character import CharacterCreate
    from app.models.turn import TurnCreate
    from app.services.action_plan_compiler import ActionPlanCompiler
    from app.services.context_pipeline import ContextPipeline, ContextRequest, SceneStateContextProvider
    from app.services.turn_authority_service import TurnAuthorityService
    from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
    from tests.test_turn_saga_world_move import _world

    async with file_db() as session:
        cid, scene, bystander, hall, _ = await _world(session)
        hero = (await CampaignRepository(session).get_by_id(cid)).player_character_id
        mechanic, sailor = [
            (await EntityRepository(session).create_character(cid, CharacterCreate(
                canonical_name="Алекс Мор", current_location_id=hall,
                custom_fields={"agreed_personal_name":"Алекс Мор", "role":role}))).id
            for role in ("Механик","Матрос")
        ]
        for actor in (mechanic, sailor, bystander):
            await SceneRepository(session).add_participant(scene, actor)
        messages, _ = await ContextPipeline([SceneStateContextProvider(session)]).enrich(
            ContextRequest(campaign_id=cid, scene_id=scene), [ChatMessage(role="system",content="")], {})
        visible = PlayerIntentInterpreter._authoritative_context(messages)
        assert "Present witness roles:" in visible and "Матрос" in visible and str(sailor) in visible
        await session.commit()
    text = "Алекс-механик, когда проверяли ящик и где ключ? Алекс-матрос, чем помогал и что заметил?"
    questions = ["Когда проверяли ящик?", "Где ключ?", "Чем помогал?", "Что заметил?"]
    replies = ["Вечером.", "На связке.", "Пересчитывал груз.", "Увидел пятно."]
    actors = [mechanic, mechanic, sailor, sailor]
    router = Router(summary=text, actions=[], inquiries=[
        {"source":"witness", "question":q, "witness_actor":str(actor)} for q, actor in zip(questions, actors)],
        addressed_response_requested=True, addressed_character_name="Алекс Мор",
        information_request_only=True)
    analyzer = SimpleNamespace(stated_acts=lambda _: (), analyze=lambda *_: SimpleNamespace(
        action_roles=[], uniform_action_role=None, information_request_only=True, information_recipient="npc"))
    intent = await PlayerIntentInterpreter(router, analyzer).interpret(SimpleNamespace(), messages, text)
    assert [q.witness_actor for q in intent.inquiries] == actors
    router = Router(answers={f"Q{i}":{"status":"answered","detail":reply} for i,reply in enumerate(replies)},
                    observable_consequences=replies)
    decision = await TurnOutcomeResolver(router).resolve(SimpleNamespace(), messages, text, intent,
        known_cast={str(mechanic): "Алекс Мор", str(sailor): "Алекс Мор"})
    async with file_db() as session:
        plan = await ActionPlanCompiler(session).compile(cid, intent, decision)
        user = await TurnRepository(session).create(cid, TurnCreate(role="user",content=text,scene_id=scene))
        auth = await TurnAuthorityService(session).build(campaign_id=cid,trigger_turn_id=user.id,
            player_input=text,source_scene_id=scene,target_scene_id=scene,plan=plan,acting_character_id=None)
        await TurnOutcomeMaterializer(session).materialize(auth,source_turn_id=user.id)
        assert [(r.speaker_id,r.status) for r in auth.information_results] == [(a,"answered") for a in actors]
        assert [r.speaker_role for r in auth.information_results] == ["Механик"]*2+["Матрос"]*2
        assert auth.observable_consequences == []
        assert auth.beat_owner_id is None
        assert not auth.established_facts
        await session.commit()


@pytest.mark.parametrize("case", ["absent", "unresolved", "self", "bystander", "blocked", "after_departure", "before_departure"])
def test_exact_binding_never_borrows_the_global_beat(case):
    hero, witness, other = uuid4(), uuid4(), uuid4()
    actor = "unresolved" if case == "unresolved" else hero if case == "self" else witness
    supplier = other if case == "bystander" else hero if case == "self" else witness
    people = [dict(id=hero,name="Герой"), dict(id=other,name="Алекс Мор")]
    if case != "absent":
        people.append(dict(id=witness,name="Алекс Мор",role="Механик",
                           before_departure=case in ("after_departure", "before_departure")))
    auth = TurnAuthority(campaign_id=uuid4(), trigger_turn_id=uuid4(), player_input="Ключ где?",
        player_character_id=hero, physical_cast=people,
        addressed_response=dict(speaker_id=other,speaker_name="Алекс Мор"),beat_owner_id=other,
        action_sequence={"steps":[dict(action_type="movement", source_action_index=0,status="blocked")]}
            if case == "blocked" else None,
        information_results=[dict(source="witness",question="Где ключ?",witness_actor=actor,
                                  speaker_id=supplier,status="answered",detail="На полке.",
                                  before_departure=case=="before_departure")])
    auth.bind_information()
    [result] = auth.information_results
    if case == "before_departure":
        assert result.speaker_id == witness and result.status == "answered"
    else:
        assert result.status == "unavailable" and result.speaker_id is None
        assert all("На полке" not in line for line in auth.outcome_preview())


def test_strict_witness_wire_blocks_absent_and_self_actor_and_hides_duplicate_fields():
    from pydantic import ValidationError
    from app.models.turn_information import Inquiry
    from app.services.player_intent_interpreter import _intent_wire_model
    from app.services.turn_outcome_resolver import _outcome_wire_model
    from app.providers.llm_provider import LLMProvider
    hero, witness, absent = uuid4(), uuid4(), uuid4()
    context = [ChatMessage(role="system",content=f"Controlled character: {hero}\nPhysically present characters: Я [id={hero}], Свидетель [id={witness}]")]
    intent = _intent_wire_model(context)
    for bad in (hero, absent):
        with pytest.raises(ValidationError):
            intent.model_validate(dict(summary="Вопрос", actions=[], inquiries=[
                dict(source="witness",question="Когда?",witness_actor=str(bad))]))
    assert intent.model_validate(dict(summary="Вопрос",actions=[],inquiries=[
        dict(source="witness",question="Когда?",witness_actor="unresolved")]))
    q = Inquiry(source="witness",question="Когда?",witness_actor=witness)
    model = _outcome_wire_model(0,inquiries=(q,))
    strict = LLMProvider._strict_schema(LLMProvider._compact_schema(model.model_json_schema()))
    assert "answers" in strict["required"]
    assert not set(strict["properties"]) & {"observable_consequences","character_beats","narration_guidance"}
