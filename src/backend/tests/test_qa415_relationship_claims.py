"""P4/P7 — the speaker may assert a bond. The payee and a payment alone never close one."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.turn import ChatMessage
from app.services.action_plan_compiler import ActionPlanCompiler
from app.services.player_intent_interpreter import PlayerIntentContractDraft, normalize_intent_draft
from app.services.relationship_ledger import relationship_catalog
from app.services.turn_outcome_resolver import TurnOutcomeResolver, _outcome_wire_model
from app.services.turn_undo_service import TurnUndoService
from tests.test_qa219_regressions import _world
from tests.test_qa415_meetings import Router, _authority
from tests.test_k3_relationship_changes import _publish


def _intent(*claims):
    text = " ".join(quote for _, quote in claims)
    draft = PlayerIntentContractDraft(summary=text, actions=[], relationship_claims=[
        dict(kind=kind, evidence=quote) for kind, quote in claims
    ] + [dict(kind="settle", evidence="Нет в сообщении")])
    return normalize_intent_draft(draft, text)


def test_payment_is_not_a_new_bond_and_cannot_end_an_unknown_one():
    claim = _intent(("settle", "Считаю, что мы в расчёте."))
    assert [c.evidence for c in claim.relationship_claims] == [claim.summary]
    hero, npc = str(uuid4()), str(uuid4())
    wire = _outcome_wire_model(0, known_cast={hero: "Ada", npc: "Jo"},
                               relationship_claims=tuple(claim.relationship_claims))
    base = dict(action_outcomes=[], npc_introductions=[], observable_consequences=["Он взял монеты."])
    for bad in [{"B0": {"op": "end", "ref": "R1"}},
                {"B0": {"op": "new", "subject": hero, "object": npc,
                        "relation_type": "loan", "description": "a coin"}}]:
        with pytest.raises(ValidationError):
            wire.model_validate({**base, "relationship_changes": bad})
    assert wire.model_validate({**base, "relationship_changes": {"B0": None}}).relationship_changes.B0 is None


async def _resolve(contract, hero, npc, catalog, **changes):
    return await TurnOutcomeResolver(Router(relationship_changes=changes)).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content=f"Physically present characters: Алиса [id={npc}]")],
        contract.summary, contract, known_cast={str(hero): "Вера", str(npc): "Алиса"}, relations=catalog)


@pytest.mark.asyncio
async def test_independent_claims_one_confirmed_one_disputed_then_settlement_and_undo(file_db):
    async with file_db() as session:
        cid, _, _, hero, npc, _, scene = await _world(session)
        contract = _intent(("recognize", "Я должна тебе монету."), ("recognize", "И ещё кольцо."))
        decision = await _resolve(contract, hero, npc, {}, B0=dict(
            op="new", subject=str(hero), object=str(npc), relation_type="долг", description="Вера должна Алисе монету"),
            B1=None)
        auth = await _authority(session, cid, scene, await ActionPlanCompiler(session).compile(cid, contract, decision))
        [bond] = auth.relationship_changes
        assert (bond.subject_id, bond.object_id, bond.claim_index) == (hero, npc, 0)
        assert auth.narrator_payload()["canon"]["B1"] == auth.repair_payload()["canon"]["B1"]
        assert auth.citable_refs()["B1"] in auth.outcome_preview()
        assert auth.citable_refs()["B0"] in auth.outcome_preview()
        await _publish(session, cid, scene, contract.summary, auth.relationship_changes)
    async with file_db() as session:
        catalog = await relationship_catalog(session, cid, {str(hero)})
        [row] = catalog.values()
        contract = _intent(("settle", "Теперь мы в расчёте."))
        decision = await _resolve(contract, hero, npc, catalog, B0=dict(op="end", ref="R1"))
        auth = await _authority(session, cid, scene, await ActionPlanCompiler(session).compile(cid, contract, decision))
        [closed] = auth.relationship_changes
        assert str(closed.relationship_id) == row["id"] and closed.op == "end"
        confirmed = auth.citable_refs()["B0"]
        late = auth.model_copy(deep=True)
        late.action_sequence = {"steps": [{"source_action_index": 0, "status": "blocked"}]}
        late.retain_executed_effects()
        assert not late.relationship_changes and late.citable_refs()["B0"] != confirmed
        await _publish(session, cid, scene, contract.summary, auth.relationship_changes)
    async with file_db() as session:
        assert not await relationship_catalog(session, cid, {str(hero)})
        assert await TurnUndoService(session).undo_last_pair(cid)
        await session.commit()
    async with file_db() as session:
        assert await relationship_catalog(session, cid, {str(hero)}) == catalog


def test_settlement_choices_are_limited_to_the_claimed_pair():
    from app.providers.llm_provider import LLMProvider

    hero, payee, third = [str(uuid4()) for _ in range(3)]
    claim = _intent(("settle", "Мы квиты.")).relationship_claims[0].model_copy(
        update={"counterparty_id": payee})
    wire = _outcome_wire_model(
        0, controlled_id=hero, known_cast={hero: "А", payee: "Б", third: "В"},
        relations={
            "R1": {"subject_id": hero, "object_id": third},
            "R2": {"subject_id": third, "object_id": payee},
            "R3": {"subject_id": payee, "object_id": hero},
        }, relationship_claims=(claim,))
    LLMProvider._strict_schema(LLMProvider._compact_schema(wire.model_json_schema()))
    base = dict(action_outcomes=[], npc_introductions=[], observable_consequences=["Он принял монеты."])
    with pytest.raises(ValidationError):
        wire.model_validate({**base, "relationship_changes": {}})
    for ref in ["R1", "R2"]:
        with pytest.raises(ValidationError):
            wire.model_validate({**base, "relationship_changes": {"B0": {"op": "end", "ref": ref}}})
    result = wire.model_validate({**base, "relationship_changes": {"B0": {"op": "end", "ref": "R3"}}})
    assert result.relationship_changes.B0.ref == "R3"


@pytest.mark.asyncio
async def test_unrelated_changes_cannot_bypass_a_disputed_claim_but_keep_other_people():
    hero, npc, third = [str(uuid4()) for _ in range(3)]
    text = "Ты мне обещала расчёт."
    draft = PlayerIntentContractDraft(
        summary=text, actions=[], relationship_claims=[dict(kind="settle", evidence=text, counterparty_id=npc)])
    contract = normalize_intent_draft(draft, text)
    row = dict(id=str(uuid4()), subject_id=hero, object_id=npc, subject="Анна", object="Фея",
               relation_type="обязательство", description="Расчёт")
    result = await TurnOutcomeResolver(Router(relationship_changes={
        "B0": None, "other": [dict(op="end", ref="R1"), dict(
            op="new", subject=npc, object=third, relation_type="союз", description="Они объединились.")],
    })).resolve(SimpleNamespace(), [ChatMessage(role="system", content=f"Controlled character: {hero}")],
                text, contract, known_cast={hero: "Анна", npc: "Фея", third: "Ада"}, relations={"R1": row})
    assert [(str(c.subject_id), str(c.object_id)) for c in result.relationship_changes] == [(npc, third)]


def test_strict_provider_omits_fixed_null_settlement_without_losing_the_turn():
    from app.providers.llm_provider import LLMProvider

    claim = _intent(("settle", "Теперь мы квиты."))
    wire = _outcome_wire_model(0, known_cast={str(uuid4()): "А", str(uuid4()): "Б"},
                               relationship_claims=tuple(claim.relationship_claims))
    strict = LLMProvider._strict_schema(LLMProvider._compact_schema(wire.model_json_schema()))
    fields = strict["$defs"]["BondDecisions"]["properties"]
    assert "B0" not in fields
    result = wire.model_validate(dict(action_outcomes=[], npc_introductions=[],
        observable_consequences=["Он принял монеты."], relationship_changes={"other": []}))
    assert result.relationship_changes.B0 is None
