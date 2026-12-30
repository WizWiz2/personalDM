"""R6-D2: after a failed prose repair, publish only the verified document read."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.models.turn import ChatMessage, TurnCreate
from app.models.turn_authority import TurnAuthority
from app.services.authority_narration_pipeline import AuthorityNarrationPipeline, NarrationSentenceRepair
from app.services.narration_publication_guard import NarrationPublicationGuard
from app.services import provisional_narration
from app.db.repositories.turn_repo import TurnRepository
from tests.test_streaming_validation import _Provider
from tests.test_turn_saga_world_move import _world

pytestmark = pytest.mark.interagent_contract_enforced
CONTENT = "Мартын Соколов — корабельный врач.\nМартын Соколов — корабельный повар."
BAD = "Запись гласит: А. Руднев заступил на вахту."


def authority(*, move=False, take=False, **kwargs):
    hero, item, room = uuid4(), uuid4(), uuid4()
    origin = uuid4() if move else room
    name = "вахтенная ведомость"
    steps = []
    def step(action_type, outcome, **fields):
        steps.append(dict(step_index=len(steps), source_action_index=len(steps),
            action_type=action_type, status="completed", observable_outcome=outcome,
            source_location_id=str(room), target_location_id=str(room),
            created_items=[], item_property_changes=[], **fields))
    if move:
        step("movement", "Вход в каюту.", transition_id=str(uuid4()))
        steps[-1]["source_location_id"] = str(origin)
    if take:
        step("inventory", "Ведомость взята.", item_id=str(item), item_name=name,
            item_operation="take", item_previous_location_id=str(room),
            item_result_owner_id=str(hero))
    read_index = len(steps)
    step("observation", f"{name}: {CONTENT}")
    auth = TurnAuthority(campaign_id=kwargs.pop("campaign_id", uuid4()),
        trigger_turn_id=kwargs.pop("trigger_turn_id", uuid4()), player_character_id=hero,
        player_input="Читаю вахтенную ведомость.", source_scene_id=uuid4(), target_scene_id=uuid4(),
        source_location_id=origin, source_location_path=["Коридор" if move else "Каюта"],
        target_location_path=["Каюта"], place_frame={"location_id":str(room)},
        scene_disposition="sequence", known_absent_character_names=["Мартын Соколов", "Мартын Соколов"],
        item_states=[dict(item_id=item, name=name, owner_id=hero if take else None,
            location_id=None if take else room, revealed_content=CONTENT, content_source_step_id=uuid4())],
        item_states_loaded=True,
        information_results=[dict(source="document", question="Что написано?", action_index=read_index,
            item_id=item, status="answered", detail=CONTENT)],
        action_sequence={"status":"prepared", "steps":steps},
        **kwargs)
    return auth.executed_sequence_owns_outcomes()


@pytest.mark.parametrize("move,take", [(False,False), (False,True), (True,True)])
def test_exact_receipt_preserves_order_and_source(move, take):
    auth = authority(move=move,take=take)
    text = NarrationPublicationGuard.document_receipt(auth)
    assert text and text.count(CONTENT) == 1 and text.count("Мартын Соколов") == 2
    assert ("Текущее место" in text) == move
    assert ("теперь у героя" in text) == take
    assert text.index("записано") < text.index(CONTENT)


@pytest.mark.parametrize("defect", ["wrong_content", "missing_source", "wrong_item", "failed_step",
    "extra_action", "wrong_owner", "extra_effect", "unknown_answer", "uncovered_consequence"])
def test_receipt_cannot_mask_uncovered_effects_or_document_provenance(defect):
    auth = authority(take=True)
    result = auth.information_results[0]
    steps = auth.action_sequence["steps"]
    state = auth.item_states[0]
    if defect == "wrong_content": steps[1]["observable_outcome"] = BAD
    elif defect == "missing_source": state.content_source_step_id = None
    elif defect == "wrong_item": result.item_id = uuid4()
    elif defect == "failed_step": steps[1]["status"] = "blocked"
    elif defect == "extra_action": steps.append(dict(steps[1], step_index=2, source_action_index=2))
    elif defect == "wrong_owner": steps[0]["item_result_owner_id"] = str(uuid4())
    elif defect == "extra_effect": auth.pending_player_choice = "Кого обыскать?"
    elif defect == "unknown_answer": result.detail = BAD
    elif defect == "uncovered_consequence": auth.observable_consequences.append(BAD)
    assert NarrationPublicationGuard.document_receipt(auth) is None


@pytest.mark.asyncio
async def test_pipeline_keeps_verified_opening_and_does_not_retry_rejected_document_again(file_db, monkeypatch):
    valid_prefix = "На столе лежат бумаги."
    seen = []
    writes = []
    monkeypatch.setattr(provisional_narration, "publish", lambda _, text: seen.append(text))
    async with file_db() as session:
        cid, scene, _, _, _ = await _world(session)
        request = await TurnRepository(session).create(cid, TurnCreate(role="user", content="Что написано?", scene_id=scene))
        auth = authority(campaign_id=cid, trigger_turn_id=request.id)
        selection = SimpleNamespace(config=SimpleNamespace(model_name="test"),api_key=None,source="test")
        async def generate(provider, selected, messages, *, response_model, **kw):
            if response_model is NarrationSentenceRepair:
                writes.append("repair")
                return {"replacement":BAD}
            candidate = messages[1].content.split("[CANDIDATE NARRATION]\n",1)[1].split("\n\n",1)[0]
            claims = [{"sentence":"S1" if valid_prefix in candidate else "S0", "kind":"answer",
                       "faithful":False, "source":"document", "speaker_ref":None}] if BAD in candidate else []
            return {"physical_people":[], "inquiry_rendering":{"Q0":claims}}
        router = SimpleNamespace(resolve=AsyncMock(return_value=selection), generate_json=generate)
        provider = _Provider([valid_prefix+" ",BAD], [])
        result = await AuthorityNarrationPipeline(session,router,provider).generate(
            campaign_id=cid, trigger_turn_id=request.id,scene_id=scene,authority=auth,
            narrator_messages=[ChatMessage(role="system",content="Пиши.")],narrator_selection=selection)
        assert result.validation_status == "safe_fallback"
        assert result.telemetry["narration_validation"]["publication_guard"]["source"] == "document_receipt"
        assert seen and all(result.text.startswith(update) for update in seen)
        assert result.text.startswith(valid_prefix) and BAD not in result.text
        assert CONTENT in result.text
        assert len(writes) <= 1
        assert provider.seen.count(("stream_end",None)) == 1
