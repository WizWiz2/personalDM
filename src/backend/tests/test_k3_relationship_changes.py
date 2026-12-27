"""K3.4: relationships and debts are written by the typed outcome; an existing one is chosen by ref."""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.db.repositories.relationship_repo import RelationshipRepository
from app.db.repositories.turn_repo import TurnRepository
from app.models.player_intent import PlayerIntentContract
from app.models.turn import ChatMessage, TurnCreate
from app.models.turn_authority import RelationshipChange, TurnAuthority
from app.services.relationship_ledger import record_relationship_changes, relationship_catalog
from app.services.turn_outcome_resolver import TurnOutcomeResolver, _outcome_wire_model
from app.services.turn_undo_service import TurnUndoService
from tests.test_qa219_regressions import _world


async def _publish(db_session, cid, scene, text, changes):
    turns = TurnRepository(db_session)
    user = await turns.create(cid, TurnCreate(role="user", content=text, scene_id=scene))
    assistant = await turns.create(cid, TurnCreate(
        role="assistant", content="Ответ.", scene_id=scene, parent_turn_id=user.id))
    authority = TurnAuthority(campaign_id=cid, trigger_turn_id=user.id, player_input=text,
                              target_scene_id=scene, relationship_changes=changes)
    await record_relationship_changes(db_session, authority, assistant.id)
    await db_session.commit()


async def _current(db_session, subject):
    return [(item.relation_type, item.description)
            for item in await RelationshipRepository(db_session).get_for_character(subject)]


@pytest.mark.asyncio
async def test_a_debt_starts_ends_by_ref_and_undo_restores_it(db_session):
    cid, _, _, hero, npc, _, scene = await _world(db_session)
    await _publish(db_session, cid, scene, "Алиса, одолжи монету.", [RelationshipChange(
        op="new", subject_id=hero, object_id=npc, relation_type="долг", description="должен Алисе монету")])
    assert await _current(db_session, hero) == [("долг", "должен Алисе монету")]

    [(ref, row)] = (await relationship_catalog(db_session, cid, {str(hero)})).items()
    assert (ref, row["subject"], row["object"]) == ("R1", "Вера", "Алиса")
    await _publish(db_session, cid, scene, "Возвращаю монету.", [RelationshipChange(
        op="end", relationship_id=row["id"], subject_id=hero, object_id=npc,
        relation_type=row["relation_type"], description=row["description"])])
    assert await _current(db_session, hero) == []

    assert await TurnUndoService(db_session).undo_last_pair(cid)
    [restored] = (await relationship_catalog(db_session, cid, {str(hero)})).values()
    assert restored["id"] == row["id"]
    assert await _current(db_session, hero) == [("долг", "должен Алисе монету")]


def test_relationship_changes_bind_cast_ids_and_catalog_refs():
    hero, npc = str(uuid4()), str(uuid4())
    relations = {"R1": {"id": str(uuid4()), "subject_id": hero, "object_id": npc, "subject": "Вера",
                        "object": "Алиса", "relation_type": "долг", "description": "должна монету"}}
    wire = _outcome_wire_model(0, known_cast={hero: "Вера", npc: "Алиса"}, relations=relations)
    base = {"action_outcomes": [], "npc_introductions": [], "observable_consequences": ["Алиса кивает."]}
    wire.model_validate({**base, "relationship_changes": [{"op": "end", "ref": "R1"}]})
    for bad in ({"op": "end", "ref": "R2"}, {"op": "end"},
                {"op": "new", "subject": hero, "object": str(uuid4()), "relation_type": "долг", "description": "x"},
                {"op": "new", "ref": "R1", "subject": hero, "object": npc, "relation_type": "долг", "description": "x"},
                {"op": "revise", "ref": "R1"}):
        with pytest.raises(ValidationError):
            wire.model_validate({**base, "relationship_changes": [bad]})
    alone = {hero: "Вера"}
    assert _outcome_wire_model(0, known_cast=alone, allow_introductions=False).model_json_schema()[
        "properties"]["relationship_changes"]["maxItems"] == 0
    # QA-413 D-4: a bond with the person met this turn is typed through "newcomer".
    assert _outcome_wire_model(0, known_cast=alone).model_json_schema()[
        "properties"]["relationship_changes"]["maxItems"] == 4


@pytest.mark.asyncio
async def test_resolver_resolves_refs_to_rows_and_drops_self_relations():
    hero, npc, row_id = uuid4(), uuid4(), uuid4()
    relations = {"R1": {"id": str(row_id), "subject_id": str(hero), "object_id": str(npc), "subject": "Вера",
                        "object": "Алиса", "relation_type": "долг", "description": "должна монету"}}

    class Router:
        async def generate_json(self, provider, selection, messages, *, response_model, **kwargs):
            return response_model.model_validate({
                "npc_introductions": [], "action_outcomes": [], "observable_consequences": ["Монета возвращена."],
                "relationship_changes": [
                    {"op": "end", "ref": "R1"}, {"op": "end", "ref": "R1"},
                    {"op": "new", "subject": str(npc), "object": str(npc), "relation_type": "доверие",
                     "description": "сама себе"},
                    {"op": "new", "subject": str(npc), "object": str(hero), "relation_type": "доверие",
                     "description": "доверяет Вере"},
                ],
            }).model_dump(mode="json")

    decision = await TurnOutcomeResolver(Router()).resolve(
        SimpleNamespace(), [ChatMessage(role="system", content="Лавка.")], "Возвращаю монету.",
        PlayerIntentContract(summary="Возвращаю долг."), known_cast={str(hero): "Вера", str(npc): "Алиса"},
        relations=relations,
    )
    assert [(item.op, item.relationship_id, item.subject_id, item.relation_type)
            for item in decision.relationship_changes] == [
        ("end", row_id, hero, "долг"), ("new", None, npc, "доверие")]


@pytest.mark.asyncio
async def test_a_loan_from_the_person_met_this_turn_becomes_a_debt_with_them(db_session):
    """QA-413 D-4: «попрошу у хозяйки в долг медяк» with the hostess introduced this turn wrote no debt."""
    from app.models.turn_authority import PlannedNpcIntroduction
    from app.services.turn_outcome_materializer import TurnOutcomeMaterializer
    from app.services.turn_outcome_resolver import _bound_relationship_changes
    from app.services.relationship_ledger import record_relationship_changes
    from app.services.turn_outcome_resolver import RelationshipChangeDraft

    cid, _, _, hero, _, _, scene = await _world(db_session)
    draft = RelationshipChangeDraft(op="new", subject=str(hero), object="newcomer", relation_type="долг",
                                    description="должна хозяйке медяк до полудня")
    assert _bound_relationship_changes([draft], {}, {str(hero)}) == []  # no newcomer this turn
    [change] = _bound_relationship_changes([draft], {}, {str(hero)}, {"newcomer"})

    turns = TurnRepository(db_session)
    user = await turns.create(cid, TurnCreate(role="user", content="Одолжи медяк.", scene_id=scene))
    assistant = await turns.create(cid, TurnCreate(role="assistant", content="Ответ.", scene_id=scene,
                                                   parent_turn_id=user.id))
    authority = TurnAuthority(
        campaign_id=cid, trigger_turn_id=user.id, player_input=user.content, target_scene_id=scene,
        allowed_new_npcs=[PlannedNpcIntroduction(canonical_name="Хозяйка таверны", local_ref="newcomer", role="хозяйка",
                                                 reason="Стоит за стойкой.")],
        relationship_changes=[change],
    )
    materialized = await TurnOutcomeMaterializer(db_session).materialize(authority, source_turn_id=assistant.id)
    assert await record_relationship_changes(db_session, authority, assistant.id) == 1
    await db_session.commit()
    [row] = await RelationshipRepository(db_session).get_for_character(hero)
    assert (row.relation_type, str(row.object_id)) == ("долг", str(materialized.introduced_character_ids[0]))


@pytest.mark.asyncio
async def test_same_pair_can_have_two_independent_debts_and_repay_one_by_id(file_db):
    from app.services.active_canon_replay import ActiveCanonReplayService

    async with file_db() as session:
        cid, _, _, hero, npc, _, scene = await _world(session)
        changes = [RelationshipChange(
            op="new", subject_id=hero, object_id=npc, relation_type="долг", description=description,
        ) for description in ("Вернуть монету", "Вернуть книгу")]
        await _publish(session, cid, scene, "Беру взаймы.", changes)
        catalog = await relationship_catalog(session, cid, {str(hero)})
        assert len(catalog) == 2
        coin, book = sorted(catalog.values(), key=lambda row: row["description"], reverse=True)
        await _publish(session, cid, scene, "Возвращаю монету.", [RelationshipChange(
            op="end", relationship_id=coin["id"], subject_id=hero, object_id=npc,
            relation_type=coin["relation_type"], description=coin["description"])])
        await ActiveCanonReplayService(session).replay(cid)
        await session.commit()
    async with file_db() as check:
        [remaining] = (await relationship_catalog(check, cid, {str(hero)})).values()
        assert remaining["id"] == book["id"]
        assert await TurnUndoService(check).undo_last_pair(cid)
        await check.commit()
    async with file_db() as check:
        restored = await relationship_catalog(check, cid, {str(hero)})
        assert {r["id"] for r in restored.values()} == {book["id"], coin["id"]}


@pytest.mark.asyncio
async def test_missing_relationship_id_cannot_end_a_similar_debt(db_session):
    cid, _, _, hero, npc, _, scene = await _world(db_session)
    debt = RelationshipChange(op="new", subject_id=hero, object_id=npc,
                              relation_type="долг", description="Вернуть книгу")
    await _publish(db_session, cid, scene, "Беру книгу.", [debt])
    before = await relationship_catalog(db_session, cid, {str(hero)})
    await _publish(db_session, cid, scene, "Возвращаю другое.", [
        debt.model_copy(update={"op": "end", "relationship_id": uuid4()})])
    assert await relationship_catalog(db_session, cid, {str(hero)}) == before


@pytest.mark.asyncio
async def test_ending_a_legacy_debt_preserves_the_new_one(db_session):
    from app.models.relationship import RelationshipCreate

    cid, _, _, hero, npc, _, scene = await _world(db_session)
    legacy = await RelationshipRepository(db_session).create(cid, RelationshipCreate(
        subject_id=hero, object_id=npc, relation_type="долг", description="Вернуть монету"))
    await _publish(db_session, cid, scene, "Беру книгу.", [RelationshipChange(
        op="new", subject_id=hero, object_id=npc, relation_type="долг", description="Вернуть книгу")])
    await _publish(db_session, cid, scene, "Возвращаю монету.", [RelationshipChange(
        op="end", relationship_id=legacy.id, subject_id=hero, object_id=npc,
        relation_type=legacy.relation_type, description=legacy.description)])
    assert await _current(db_session, hero) == [("долг", "Вернуть книгу")]
