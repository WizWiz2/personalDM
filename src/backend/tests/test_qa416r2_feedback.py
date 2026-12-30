from datetime import datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.turns import GenerationAlreadyRunningError, _raise_input_error
from app.models.addressed_response import AddressedResponse, RequestOutcome
from app.models.turn import TurnRead
from tests.test_qa220_regressions import _auth

pytestmark = pytest.mark.product_contract


@pytest.mark.parametrize("term", ["После смены.", None])
def test_conditional_request_survives_preview_and_reload(term):
    auth = _auth()
    auth.addressed_response = AddressedResponse(
        speaker_id=uuid4(), speaker_name="Алиса",
        request_outcome=RequestOutcome(decision="conditional", condition=term),
    )
    turn = TurnRead(id=uuid4(), campaign_id=auth.campaign_id, scene_id=None,
                    acting_character_id=None, role="assistant", content="Она кивает.",
                    parent_turn_id=None, model_name=None, token_count=None, created_at=datetime.now(),
                    status="active", context_snapshot={"turn_authority": auth.model_dump(mode="json")})
    [line] = auth.outcome_preview()
    assert "Алиса" in line and (term or "пока не уточнено") in line
    assert turn.information == [line]
    turn.status = "undone"
    assert turn.information == []


def test_pending_generation_has_player_facing_conflict():
    with pytest.raises(HTTPException) as error:
        _raise_input_error(uuid4(), GenerationAlreadyRunningError("internal job id"))
    assert error.value.status_code == 409
    assert error.value.detail == "Мастер ещё завершает предыдущий ход. Повтори отправку через несколько секунд."
