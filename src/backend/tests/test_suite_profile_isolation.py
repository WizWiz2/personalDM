import os
from pathlib import Path

from app.config import _default_data_dir, settings
from app.db.engine import engine
from app.services.performance_telemetry_guard import _performance_log_path


def _user_profile_library() -> Path:
    explicit = os.environ.pop("PDM_DATA_DIR", None)
    try:
        return Path(_default_data_dir()).resolve()
    finally:
        if explicit is not None:
            os.environ["PDM_DATA_DIR"] = explicit


def test_suite_never_touches_the_players_library():
    """Startup migrations, generation recovery and telemetry must not reach the real profile."""
    profile = _user_profile_library()
    touched = [
        Path(settings.DATA_DIR).resolve(),
        Path(engine.url.database).resolve().parent,
        _performance_log_path().parent,
    ]
    for path in touched:
        assert path != profile and profile not in path.parents and path != profile.parent
