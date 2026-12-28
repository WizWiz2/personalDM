"""Optional actor and place of a scheduled meeting, projected by TE2."""
import sqlalchemy as sa
from alembic import op

revision = "f0ab7291ca63"
down_revision = "e7ab4521cd89"
branch_labels = None
depends_on = None
FIELDS = ("meeting_actor_id", "meeting_location_id")


def upgrade():
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("world_threads")}
    for field in FIELDS:
        if field not in existing:
            op.add_column("world_threads", sa.Column(field, sa.String(36), nullable=True))


def downgrade():
    for field in reversed(FIELDS):
        op.drop_column("world_threads", field)
