"""Persist outstanding advertiser report requests across worker runs."""

import sqlalchemy as sa
from alembic import op

revision = "c031a7b8e529"
down_revision = "ab4201f013a9"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ad_lines", sa.Column("pending_report", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("ad_lines", "pending_report")
