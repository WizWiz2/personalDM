"""Capture the prior time order when a transition reuses a scene."""
import sqlalchemy as sa
from alembic import op

revision = "e7ab4521cd89"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("scene_transitions")
    if not any(col["name"] == "previous_time_order" for col in columns):
        op.add_column("scene_transitions", sa.Column("previous_time_order", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("scene_transitions", "previous_time_order")
