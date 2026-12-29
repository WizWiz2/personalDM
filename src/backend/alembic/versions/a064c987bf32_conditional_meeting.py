"""Preserve an optional scheduled event reference on a meeting projection."""
import sqlalchemy as sa
from alembic import op

revision = "a064c987bf32"
down_revision = "f0ab7291ca63"
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("world_threads")
    if not any(col["name"] == "meeting_deadline_id" for col in columns):
        op.add_column("world_threads", sa.Column("meeting_deadline_id", sa.String(36), nullable=True))


def downgrade():
    op.drop_column("world_threads", "meeting_deadline_id")
