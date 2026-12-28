import asyncio
import os
import sys
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# Ensure backend directory is in python path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import settings
from app.db.engine import Base
import app.db.tables  # Important: import all core tables so Base.metadata is populated
import app.db.action_sequence_table  # Ordered compound action records
import app.db.campaign_setup_table  # Session-zero contract table
import app.db.generation_lifecycle_table  # Persisted narrative turn saga checkpoints
import app.db.memory_taxonomy_table  # Fact profiles and transient narrative details
import app.db.narration_validation_table  # Post-generation validation audit
import app.db.scene_bridge_table  # Persistent scene hand-off records
import app.db.scene_location_table  # Structured scene location link
import app.db.scene_state_table  # Authoritative scene runtime state and exits
import app.db.scene_transition_table  # Scene transition audit records
import app.db.thesis_lifecycle_table  # Thesis TTL and reinforcement metadata
import app.db.truth_engine_table  # Truth Engine 2 event/effect/projection tables

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# CLI owns its logging. Embedded startup migrations must preserve the host loggers and handlers.
if config.config_file_name is not None and config.cmd_opts is not None:
    fileConfig(config.config_file_name)

# Set the sqlalchemy.url dynamically from the application settings
config.set_main_option("sqlalchemy.url", settings.DATABASE_URL)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection):
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
