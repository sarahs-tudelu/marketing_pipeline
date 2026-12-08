"""Read what ad platforms target, and record the test lines Studio creates there.

Each line keeps the targeting its ad platform reports. An ad account's saved and custom audiences,
and the catalogue options Studio has looked up, are kept so a new test line only ever uses targeting
the platform itself described. A request for a new line is saved before anything is sent.
"""

import sqlalchemy as sa
from alembic import op

revision = "b8f3d2c6a471"
down_revision = "a4d9e1c57b20"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ad_lines", sa.Column("targeting", sa.JSON(), nullable=True))
    op.add_column("ad_account_syncs", sa.Column("audiences_at", sa.DateTime(), nullable=True))
    op.add_column("ad_account_syncs", sa.Column("audiences_error", sa.Text(), nullable=False, server_default=""))
    op.create_table(
        "ad_targets",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("network", sa.String(length=20), nullable=False),
        sa.Column("account", sa.String(length=100), nullable=False),
        sa.Column("kind", sa.String(length=30), nullable=False),
        sa.Column("remote_id", sa.String(length=200), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("detail", sa.String(length=300), nullable=False),
        sa.Column("size", sa.Integer(), nullable=True),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("usable", sa.Boolean(), nullable=False),
        sa.Column("seen_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("network", "account", "kind", "remote_id"),
    )
    op.create_table(
        "ad_line_requests",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("platform", sa.String(length=20), nullable=False),
        sa.Column("network", sa.String(length=20), nullable=False),
        sa.Column("account", sa.String(length=100), nullable=False),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("plan", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("remote_id", sa.String(length=100), nullable=False),
        sa.Column("line_id", sa.String(length=36), nullable=True),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("actor", sa.String(length=200), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["line_id"], ["ad_lines.id"]),
        sa.ForeignKeyConstraint(["platform"], ["accounts.platform"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key"),
    )


def downgrade():
    op.drop_table("ad_line_requests")
    op.drop_table("ad_targets")
    # Dropped in place: rebuilding these tables would disturb the rows that reference them.
    op.drop_column("ad_account_syncs", "audiences_error")
    op.drop_column("ad_account_syncs", "audiences_at")
    op.drop_column("ad_lines", "targeting")
