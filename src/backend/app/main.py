import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.archive import router as archive_router
from app.api.campaigns import router as campaigns_router
from app.api.debugger import router as debugger_router
from app.api.entities import router as entities_router
from app.api.locations import router as locations_router
from app.api.masters import router as masters_router
from app.api.memory import router as memory_router
from app.api.runtime_providers import router as runtime_providers_router
from app.api.scene_state import router as scene_state_router
from app.api.scenes import router as scenes_router
from app.api.session_zero import router as session_zero_router
from app.api.turns import router as turns_router
from app.api.visuals import router as visuals_router
from app.api.world_state import router as world_state_router
from app.config import settings
from app.db.engine import AsyncSessionLocal, get_session
from app.db.startup_migrations import migrate_database_on_startup
from app.runtime import install_runtime
from app.runtime_paths import frontend_dist_dir, is_packaged_dist
from app.services.generation_startup_recovery import recover_interrupted_generations
from app.services.post_turn_processor import PostTurnWorker

install_runtime()


@asynccontextmanager
async def lifespan(app: FastAPI):
    os.makedirs(settings.DATA_DIR, exist_ok=True)
    os.makedirs(
        os.path.join(settings.DATA_DIR, settings.IMAGE_GENERATED_SUBDIR),
        exist_ok=True,
    )
    print("[personalDM] Starting backend server")
    if settings.TE2_SEMANTIC_MODE != "writer":
        logging.getLogger(__name__).warning(
            "PDM_TE2_SEMANTIC_MODE=%s. Legacy semantic proposals remain enabled. "
            "Typed outcomes still publish synchronously.", settings.TE2_SEMANTIC_MODE,
        )
    print(f"[personalDM] Data dir: {settings.DATA_DIR}")
    print(
        f"[personalDM] Text provider: {settings.TEXT_PROVIDER} "
        f"({settings.LLM_MODEL} @ {settings.LLM_BASE_URL})"
    )
    print(
        f"[personalDM] Image provider: {settings.IMAGE_PROVIDER} "
        + (
            f"({settings.IMAGE_CLOUD_MODEL} @ {settings.IMAGE_CLOUD_BASE_URL})"
            if settings.IMAGE_PROVIDER == "cloud"
            else (
                f"({settings.IMAGE_BASE_URL})"
                if settings.IMAGE_PROVIDER == "local" and settings.IMAGE_ENABLED
                else "(disabled)"
            )
        )
    )
    worker = None
    worker_task = None
    if get_session not in app.dependency_overrides:
        # N-7: all revisions must be present before API and background jobs
        # can touch the existing user library. Unknown legacy schemas fail safe.
        await migrate_database_on_startup()
        # N-13: SIGKILL can leave an active user input with a running generation.
        # Compensate/close every interrupted attempt before accepting new player actions.
        async with AsyncSessionLocal() as session:
            await recover_interrupted_generations(session)
        worker = PostTurnWorker()
        worker_task = asyncio.create_task(worker.run(), name="post-turn-worker")
        app.state.post_turn_worker = worker
    try:
        yield
    finally:
        if worker and worker_task:
            worker.stop()
            await worker_task
        from app.providers.llm_provider import close_model_clients

        await close_model_clients()
        print("[personalDM] Shutting down backend server")


app = FastAPI(
    title="Personal DM API",
    description="Local AI Game Master Backend Core Engine",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "tauri://localhost",
        "http://tauri.localhost",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount(
    "/generated",
    StaticFiles(
        directory=os.path.join(settings.DATA_DIR, settings.IMAGE_GENERATED_SUBDIR),
        check_dir=False,
    ),
    name="generated",
)

app.include_router(campaigns_router)
app.include_router(session_zero_router)
app.include_router(turns_router)
app.include_router(scenes_router)
app.include_router(scene_state_router)
app.include_router(entities_router)
app.include_router(locations_router)
app.include_router(memory_router)
app.include_router(masters_router)
app.include_router(world_state_router)
app.include_router(debugger_router)
app.include_router(archive_router)
app.include_router(visuals_router)
app.include_router(runtime_providers_router)




def _mount_packaged_frontend(application: FastAPI) -> None:
    """Serve prebuilt GUI for packaged zip / frozen exe builds."""
    if not is_packaged_dist():
        return
    dist_dir = frontend_dist_dir()
    index = dist_dir / "index.html"
    if not index.is_file():
        return

    from fastapi.responses import FileResponse

    @application.get("/{full_path:path}")
    async def spa_fallback(full_path: str):
        # API/static routes registered above win; this only catches UI paths.
        if full_path.startswith("api/") or full_path in {"health", "docs", "openapi.json", "redoc"}:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Not Found")
        candidate = dist_dir / full_path
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "version": "0.1.0",
        "text_provider": settings.TEXT_PROVIDER,
        "model": settings.LLM_MODEL,
        "image_provider": settings.IMAGE_PROVIDER,
        "image_enabled": settings.IMAGE_ENABLED,
    }

_mount_packaged_frontend(app)
