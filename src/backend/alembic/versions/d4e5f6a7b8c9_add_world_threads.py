"""TE2 projection of directorial threads; lifecycle is replayed from canonical events."""
import sqlalchemy as sa

from alembic import op

revision = "d4e5f6a7b8c9"
down_revision = "c2d3e4f5a6b7"
branch_labels = None
depends_on = None


def upgrade():
    if "world_threads" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "world_threads",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("campaign_id", sa.String(length=36), nullable=False),
        sa.Column("scene_id", sa.String(length=36), nullable=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("related_entity_ids_json", sa.Text(), nullable=False),
        sa.Column("opened_by_event_id", sa.String(length=36), nullable=False),
        sa.Column("last_event_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["scene_id"], ["scenes.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["opened_by_event_id"], ["events.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["last_event_id"], ["events.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_world_threads_campaign_id", "world_threads", ["campaign_id"])
    op.create_index("ix_world_threads_scene_id", "world_threads", ["scene_id"])
    op.create_index("ix_world_threads_status", "world_threads", ["status"])


def downgrade():
    op.drop_table("world_threads")
