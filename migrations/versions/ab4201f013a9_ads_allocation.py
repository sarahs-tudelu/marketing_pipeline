"""Join the convention and optimizer migrations and isolate advertising authorization."""

import sqlalchemy as sa
from alembic import op

revision = "ab4201f013a9"
down_revision = ("fd37f5ddd357", "ae1201c6ad01")
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ad_authorizations",
        sa.Column("platform", sa.String(20), primary_key=True),
        sa.Column("credentials", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime()),
        sa.Column("refresh_expires_at", sa.DateTime()),
        sa.Column("auth_error", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("ad_authorizations")
