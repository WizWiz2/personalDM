import asyncio
import atexit
import os
import shutil
import tempfile

# Before any app import: settings, the global engine and the telemetry log resolve their paths
# at import time. TestClient startup runs migrations and generation recovery on that database,
# so it must never be the player's library.
_SUITE_DATA_ROOT = tempfile.mkdtemp(prefix="pdm-tests-")
os.environ["PDM_DATA_DIR"] = os.path.join(_SUITE_DATA_ROOT, "library")
atexit.register(shutil.rmtree, _SUITE_DATA_ROOT, ignore_errors=True)

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.engine import Base, get_session
from app.main import app
from app.models.narration_validation import NarrationValidationResult
from app.models.turn import ChatMessage
from app.services.narration_validator import NarrationValidator
from app.services.post_turn_dispatcher import PostTurnDispatcher
from app.services.turn_authority_planner import (
    CoordinatedTurnPlan,
    TurnAuthorityPlanner,
)
from app.services.turn_authority_validator import TurnAuthorityValidator
from app.services.turn_intent_pipeline import TurnIntentPlanningPipeline
from app.services.turn_planner import TurnPlan, TurnPlanner


@pytest.fixture(scope="session")
def event_loop():
    """Create an instance of the default event loop for each test case."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


def _coordinated_from_legacy(plan: TurnPlan) -> CoordinatedTurnPlan:
    """Preserve old deterministic test intent while public runtime consumes typed authority."""
    if isinstance(plan, CoordinatedTurnPlan):
        return plan
    if plan.action_sequence.steps:
        disposition = "sequence"
    elif plan.scene_transition.required:
        disposition = plan.scene_transition.transition_type
    else:
        disposition = "stay"
    return CoordinatedTurnPlan(
        **plan.model_dump(mode="python"),
        scene_disposition=disposition,
        npc_introductions=[],
    )


@pytest.fixture(autouse=True)
def mock_turn_planner(request):
    """Keep old deterministic tests meaningful while production uses frozen-intent planning.

    Unmarked endpoint tests historically patched ``TurnPlanner.plan``. They still get that exact
    deterministic plan, but through the current ``TurnIntentPlanningPipeline`` entry point.

    ``interagent_contract_enforced`` means the old typed Planner→Authority→Validator hand-off is the
    thing under test. Those tests therefore route a real/explicitly patched ``TurnAuthorityPlanner``
    through the current production entry point instead of bypassing it. This preserves the contract
    during the strangler migration without making the retired planner the production owner again.

    ``product_contract`` tests own their planning seam explicitly and receive no generic bridge.
    """
    legacy_plan = TurnPlan(
        player_intent="Resolve the player's latest action.",
        resolution="observation",
        observable_consequences=["The action produces one visible consequence."],
        character_beats=[],
        narration_guidance=["Keep the response grounded and concise."],
        ending_hook="Return a meaningful situation to the player.",
    )

    async def bridge_authority_plan(_self, selection, context_messages, *, latest_user_input=None):
        # Tests may temporarily replace TurnPlanner.plan inside their own `with patch(...)` block.
        # Calling it here deliberately sees that more-specific patch.
        legacy = await TurnPlanner(AsyncMock()).plan(selection, context_messages)
        return _coordinated_from_legacy(legacy)

    async def bridge_intent_pipeline(
        _self,
        *,
        campaign_id,
        user_input,
        context_messages,
        selection,
    ):
        legacy = await TurnPlanner(AsyncMock()).plan(selection, context_messages)
        plan = _coordinated_from_legacy(legacy)
        return plan, {"architecture": "legacy_test_bridge"}

    async def bridge_interagent_pipeline(
        _self,
        *,
        campaign_id,
        user_input,
        context_messages,
        selection,
    ):
        # Respect a test's own patch of TurnAuthorityPlanner.plan (golden playthrough does this), or
        # otherwise exercise the real legacy typed planner with the pipeline's control router.
        planner = TurnAuthorityPlanner(_self._router)
        plan = await planner.plan(
            selection,
            context_messages,
            latest_user_input=user_input,
        )
        return plan, {"architecture": "legacy_interagent_test_bridge"}

    interagent_enabled = bool(
        request.node.get_closest_marker("interagent_contract_enforced")
    )
    product_enabled = bool(request.node.get_closest_marker("product_contract"))

    with patch(
        "app.services.turn_planner.TurnPlanner.plan",
        new_callable=AsyncMock,
        return_value=legacy_plan,
    ):
        if product_enabled:
            yield
        elif interagent_enabled:
            with patch.object(
                TurnIntentPlanningPipeline,
                "plan",
                new=bridge_interagent_pipeline,
            ):
                yield
        else:
            with patch.object(
                TurnAuthorityPlanner,
                "plan",
                new=bridge_authority_plan,
            ), patch.object(
                TurnIntentPlanningPipeline,
                "plan",
                new=bridge_intent_pipeline,
            ):
                yield


@pytest.fixture(autouse=True)
def deterministic_narration_validator(request):
    """Unit tests stay offline; old validator fixtures bridge into the new public gate.

    This lets existing tests keep expressing semantic verdicts while
    ``interagent_contract_enforced`` exercises the real TurnAuthorityValidator transport.
    Product contracts may still use this deterministic validator seam unless they explicitly opt
    into the inter-agent marker; their main contract is the externally visible state transition.
    """
    result = NarrationValidationResult(
        verdict="pass",
        summary="Deterministic test harness accepted the mocked narration.",
        violations=[],
    )
    enforce_old = request.node.get_closest_marker("narration_validator_enforced")
    enforce_authority = request.node.get_closest_marker("interagent_contract_enforced")

    old_patch = (
        patch.object(
            NarrationValidator,
            "validate",
            new_callable=AsyncMock,
            return_value=result,
        )
        if not enforce_old
        else None
    )

    async def bridge_authority_validation(_self, selection, authority, candidate_text, *, require_outcomes=False,
                                          context_prefix=""):
        legacy = NarrationValidator(None, None)
        checked = await legacy.validate(
            selection,
            [
                ChatMessage(
                    role="system",
                    content="Deterministic compatibility bridge for a typed authority verdict.",
                )
            ],
            candidate_text,
            confirmed_speaker_name=authority.acting_character_name,
        )
        # This seam substitutes for the COMPLETE current gate, including item
        # audit. Tests of that audit opt out with interagent_contract_enforced.
        checked = checked.model_copy(deep=True)
        checked._item_states_verified = checked.verdict == "pass"
        checked._outcomes_verified = require_outcomes and checked.verdict == "pass"
        return checked

    authority_patch = (
        patch.object(
            TurnAuthorityValidator,
            "validate",
            new=bridge_authority_validation,
        )
        if not enforce_authority
        else None
    )

    if old_patch:
        old_patch.start()
    if authority_patch:
        authority_patch.start()
    try:
        yield
    finally:
        if authority_patch:
            authority_patch.stop()
        if old_patch:
            old_patch.stop()


@pytest.fixture(autouse=True)
def deterministic_post_turn_timing(request):
    """Existing tests may inspect memory immediately; production gameplay never waits for it."""
    previous = PostTurnDispatcher.wait_inline_for_tests
    PostTurnDispatcher.wait_inline_for_tests = not bool(
        request.node.get_closest_marker("post_turn_background_enforced")
    )
    try:
        yield
    finally:
        PostTurnDispatcher.wait_inline_for_tests = previous


@pytest.fixture(autouse=True)
def legacy_test_session_zero_bootstrap(request):
    """Do not rewrite every pre-session-zero unit test as a full game setup.

    Production code has no bypass. Existing tests that exercise unrelated turn,
    proposal or replay behavior mock only the new entry gate. Tests marked
    ``session_zero_enforced`` run through the real gate and full completion flow.
    """
    if request.node.get_closest_marker("session_zero_enforced"):
        yield
        return
    with patch(
        "app.services.session_zero_service.SessionZeroService.require_completed",
        new_callable=AsyncMock,
        return_value=None,
    ):
        yield


def _concurrent_sqlite(dbapi_connection, _record):
    # Production concurrency without production FK enforcement, which legacy fixtures predate.
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


@pytest_asyncio.fixture(scope="function")
async def test_engine(tmp_path):
    # A file, not :memory:. An in-memory database is one connection shared by every session, so
    # a background job's COMMIT/ROLLBACK lands inside another session's open transaction and
    # silently drops its rows. Production sessions each own a connection; tests must too.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    event.listen(engine.sync_engine, "connect", _concurrent_sqlite)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    yield engine

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)

    await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def db_session(test_engine) -> AsyncIterator[AsyncSession]:
    AsyncSessionLocal = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    async with AsyncSessionLocal() as session:
        yield session


@pytest_asyncio.fixture(scope="function")
async def client(db_session) -> AsyncIterator[TestClient]:
    async def _get_test_session():
        yield db_session

    app.dependency_overrides[get_session] = _get_test_session

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()


@pytest_asyncio.fixture(scope="function")
async def file_db(tmp_path):
    """A real SQLite file with production pragmas; returns a session factory.

    Use two sessions from it to observe what one of them actually committed, or two
    factories (``file_db.second_engine()``) to contend for the single-writer lock.
    """
    from sqlalchemy import event

    from app.db.engine import set_sqlite_pragma

    url = f"sqlite+aiosqlite:///{tmp_path / 'campaign.db'}"
    engines = []

    def make_engine():
        engine = create_async_engine(url)
        event.listen(engine.sync_engine, "connect", set_sqlite_pragma)
        engines.append(engine)
        return engine

    engine = make_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    factory.second_engine = lambda: async_sessionmaker(
        bind=make_engine(), class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    yield factory
    for item in engines:
        await item.dispose()
