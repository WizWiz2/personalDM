from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.memory_operations import MemoryOperationsService
from app.services.thesis_curator import DesiredThesis, ThesisCurator


class FakeSceneRepository:
    def __init__(self, theses):
        self.theses = theses
        self.updates = []
        self.created = []

    async def list_theses_by_scene(self, scene_id, active_only=True):
        return [item for item in self.theses if not active_only or item.status == "active"]

    async def update_thesis(self, thesis_id, update):
        self.updates.append((thesis_id, update.status))
        for thesis in self.theses:
            if thesis.id == thesis_id and update.status is not None:
                thesis.status = update.status
        return True

    async def create_thesis(self, scene_id, data, source_turn_id=None):
        self.created.append((scene_id, data, source_turn_id))
        created = thesis(priority=data.priority)
        created.thesis_type = data.thesis_type.value
        created.text = data.text
        created.visibility = data.visibility
        created.related_entity_ids = data.related_entity_ids
        self.theses.append(created)
        return created


class FakeSession:
    async def flush(self):
        return None


class AuditableFakeSession(FakeSession):
    async def execute(self, *_args, **_kwargs):
        return None


class FullLifecycleFakeSession(AuditableFakeSession):
    async def get(self, *_args, **_kwargs):
        return None

    def add(self, *_args, **_kwargs):
        return None


def thesis(*, priority=5, created_offset=0, pinned=False, thesis_type="tension"):
    created = datetime.utcnow() + timedelta(seconds=created_offset)
    return SimpleNamespace(
        id=uuid4(),
        thesis_type=thesis_type,
        related_entity_ids=[],
        priority=priority,
        pinned=pinned,
        text="Группа должна выбрать путь.",
        visibility="dm",
        status="active",
        created_at=created,
        updated_at=created,
    )


@pytest.mark.asyncio
async def test_same_id_named_twice_is_applied_once():
    current = thesis(priority=5, thesis_type="intention")
    repo = FakeSceneRepository([current])
    curator = ThesisCurator(FakeSession())
    curator._scene_repo = repo

    result = await curator.reconcile(
        uuid4(),
        uuid4(),
        [
            DesiredThesis(thesis_type="intention", text="Первый вариант.", priority=9,
                          existing_thesis_id=current.id),
            DesiredThesis(thesis_type="intention", text="Второй вариант.", priority=3,
                          existing_thesis_id=current.id),
        ],
    )

    assert current.status == "superseded"
    assert [data.text for _, data, _ in repo.created] == ["Первый вариант."]
    assert result.duplicate_scopes == 1


@pytest.mark.asyncio
async def test_unmentioned_working_memory_survives_curator_pass():
    open_thread = thesis(priority=5)
    repo = FakeSceneRepository([open_thread])
    curator = ThesisCurator(FakeSession())
    curator._scene_repo = repo

    result = await curator.reconcile(uuid4(), uuid4(), desired=[])

    assert open_thread.status == "active"
    assert result.kept == 1
    assert result.resolved == 0


@pytest.mark.asyncio
async def test_similar_text_without_id_creates_a_new_thesis():
    """Identity is the id: matching words never merge two theses."""
    current = thesis(priority=5, thesis_type="intention")
    repo = FakeSceneRepository([current])
    curator = ThesisCurator(FakeSession())
    curator._scene_repo = repo

    result = await curator.reconcile(
        uuid4(),
        uuid4(),
        [DesiredThesis(thesis_type="intention", text=current.text, priority=5)],
    )

    assert current.status == "active"
    assert result.created == 1
    assert result.kept == 1


@pytest.mark.asyncio
async def test_pinned_thesis_cannot_be_resolved_by_id():
    pinned = thesis(pinned=True, thesis_type="intention")
    repo = FakeSceneRepository([pinned])
    curator = ThesisCurator(FakeSession())
    curator._scene_repo = repo

    result = await curator.reconcile(uuid4(), uuid4(), [], resolve_thesis_ids={pinned.id})

    assert pinned.status == "active"
    assert result.resolved == 0


@pytest.mark.asyncio
async def test_curator_does_not_call_old_scope_based_record_reconcile(monkeypatch):
    calls = []

    async def record_reconcile(self, scene_id, source_turn_id, desired):
        calls.append((scene_id, source_turn_id, desired))

    monkeypatch.setattr(MemoryOperationsService, "record_reconcile", record_reconcile)
    repo = FakeSceneRepository([thesis()])
    curator = ThesisCurator(AuditableFakeSession())
    curator._scene_repo = repo

    await curator.reconcile(uuid4(), uuid4(), desired=[])

    assert calls == []


@pytest.mark.asyncio
async def test_curator_semantic_read_cannot_create_profile_before_llm(db_session):
    """A first Curator pass must not take SQLite's writer lock on a missing profile."""
    from app.db.repositories.campaign_repo import CampaignRepository
    from app.db.repositories.scene_repo import SceneRepository
    from app.db.thesis_lifecycle_table import ThesisLifecycleProfile
    from app.models.campaign import CampaignCreate
    from app.models.scene import SceneCreate
    from app.models.scene_thesis import SceneThesisCreate, ThesisType

    campaign_id = uuid4()
    await CampaignRepository(db_session).create(
        campaign_id, CampaignCreate(name="Read-only Curator"),
    )
    scenes = SceneRepository(db_session)
    scene = await scenes.create(campaign_id, SceneCreate(title="Тихая комната"))
    item = await scenes.create_thesis(scene.id, SceneThesisCreate(
        thesis_type=ThesisType.TENSION,
        text="Станция может потерять питание.",
        priority=6,
        visibility="dm",
    ))

    key = await ThesisCurator(db_session)._existing_semantic_key(item)
    assert key is None
    assert await db_session.get(ThesisLifecycleProfile, str(item.id)) is None
