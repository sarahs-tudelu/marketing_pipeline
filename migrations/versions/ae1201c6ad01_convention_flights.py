"""Cache convention calendars and persist reviewed venue ad schedules."""

import sqlalchemy as sa
from alembic import op

revision = "ae1201c6ad01"
down_revision = "6ac4f7128e30"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "convention_sources",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("attempted_at", sa.DateTime()),
        sa.Column("checked_at", sa.DateTime()),
        sa.Column("listings", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
    )
    op.create_table(
        "convention_flights",
        sa.Column("event_id", sa.String(250), primary_key=True),
        sa.Column("event", sa.JSON(), nullable=False),
        sa.Column("plan", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("adset_id", sa.String(40), nullable=False),
        sa.Column("ad_id", sa.String(40), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("convention_flights")
    op.drop_table("convention_sources")
