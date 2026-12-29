"""D-36. Two matching signs in different buildings must not redirect the player."""
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.db.repositories.location_repo import LocationRepository
from app.db.scene_state_table import LocationExit
from app.models.location import LocationCreate
from app.services.published_routes import publish_routes, route_catalog, undo_published_routes
from tests.test_qa219_regressions import _world
from tests.test_qa301_remaining import _authority, _directions

pytestmark = pytest.mark.interagent_contract_enforced


@pytest.mark.asyncio
async def test_disclosed_room_uses_selected_parent_and_undo_preserves_other_room(file_db):
    async with file_db() as session:
        cid, hall, pier, _, npc, _, scene = await _world(session)
        old = await LocationRepository(session).create(cid, LocationCreate(
            canonical_name="Приёмная", parent_location_id=hall))
        prose, beat = _directions(npc, f"new_in:{pier}", old.canonical_name,
            profile="Приёмная у ворот, на стене часы с потемневшим циферблатом.")
        source = uuid4()
        receipt = await publish_routes(session, _authority(cid, npc, scene), beat, prose, source)
        await session.commit()

    async with file_db() as session:
        [new_id] = receipt["places"]
        catalog = {row["id"]: row for row in await route_catalog(session, cid)}
        assert catalog[new_id]["parent_id"] == str(pier)
        assert catalog[str(old.id)]["parent_id"] == str(hall)
        exits = select(LocationExit.to_location_id).where(LocationExit.from_location_id == str(hall))
        assert list(await session.scalars(exits)) == [new_id]
        assert await publish_routes(session, _authority(cid, npc, scene), beat, prose, source) == {
            "places": [], "edges": []}
        await undo_published_routes(session, cid, {"published_routes": receipt}, source)
        await session.commit()

    async with file_db() as session:
        places = LocationRepository(session)
        assert (await places.get_by_id(UUID(new_id))).status == "inactive"
        assert (await places.get_by_id(old.id)).status == "active"
        assert list(await session.scalars(exits)) == []


@pytest.mark.asyncio
async def test_new_disclosure_cannot_reuse_a_sibling_by_label(db_session):
    cid, hall, pier, _, npc, _, scene = await _world(db_session)
    sibling = await LocationRepository(db_session).create(cid, LocationCreate(
        canonical_name="Касса", parent_location_id=pier))
    prose, beat = _directions(npc, f"new_in:{pier}", sibling.canonical_name,
        profile="Тесное помещение с медной решёткой и деревянным прилавком.")
    result = await publish_routes(db_session, _authority(cid, npc, scene), beat, prose, uuid4())
    assert result == {"places": [], "edges": []}
    prose, beat = _directions(npc, f"known:{sibling.id}", sibling.canonical_name)
    result = await publish_routes(db_session, _authority(cid, npc, scene), beat, prose, uuid4())
    assert result["edges"][0]["after"]["to_location_id"] == str(sibling.id)
