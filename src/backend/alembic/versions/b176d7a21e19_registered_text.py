"""Keep the opening inscription separate from an executed content disclosure."""
import sqlalchemy as sa
from alembic import op

revision = "b176d7a21e19"
down_revision = "a064c987bf32"
branch_labels = None
depends_on = None


def upgrade():
    if not any(c["name"] == "registered_text" for c in sa.inspect(op.get_bind()).get_columns("items")):
        op.add_column("items", sa.Column("registered_text", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("items", "registered_text")
