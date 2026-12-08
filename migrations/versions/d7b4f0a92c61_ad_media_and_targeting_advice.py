"""Keep each ad platform's copy of a Studio asset, and the targeting the weekly review asks for.

An ad's image or video is sent to LinkedIn once and its ID kept here, so placing an ad no longer needs
a hand-made link. Targeting the weekly review wants tried but Studio can't set up itself is kept for
an administrator to add on the ad platform. Both tables start empty, so applying this changes nothing.
"""

import sqlalchemy as sa
from alembic import op

revision = "d7b4f0a92c61"
down_revision = "c5a1e9d27f34"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ad_media",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("network", sa.String(length=20), nullable=False),
        sa.Column("account", sa.String(length=100), nullable=False),
        sa.Column("asset_id", sa.String(length=36), nullable=False),
        sa.Column("checksum", sa.String(length=64), nullable=False),
        sa.Column("remote_id", sa.String(length=200), nullable=False),
        sa.Column("ready", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["asset_id"], ["assets.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ad_media_asset_id", "ad_media", ["asset_id"])
    op.create_table(
        "ad_targeting_advice",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("platform", sa.String(length=20), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=150), nullable=False),
        sa.Column("audience", sa.String(length=40), nullable=False),
        sa.Column("location", sa.String(length=200), nullable=False),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("line_id", sa.String(length=36), nullable=True),
        sa.Column("actor", sa.String(length=200), nullable=False),
        sa.Column("reviewer", sa.String(length=200), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["line_id"], ["ad_lines.id"]),
        sa.ForeignKeyConstraint(["platform"], ["accounts.platform"]),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade():
    op.drop_table("ad_targeting_advice")
    op.drop_index("ix_ad_media_asset_id", table_name="ad_media")
    op.drop_table("ad_media")
