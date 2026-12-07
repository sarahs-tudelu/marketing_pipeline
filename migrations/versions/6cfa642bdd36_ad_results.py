"""Keep each ad's daily results and the Studio ad a CRM lead's paid touch named."""

import sqlalchemy as sa
from alembic import op

revision = "6cfa642bdd36"
down_revision = "ed59016be3ac"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ad_leads", sa.Column("creative_id", sa.String(length=36), nullable=True))
    op.create_table(
        "ad_items",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("line_id", sa.String(length=36), nullable=False),
        sa.Column("remote_id", sa.String(length=200), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("creative_id", sa.String(length=36), nullable=True),
        sa.ForeignKeyConstraint(["creative_id"], ["ad_creatives.id"]),
        sa.ForeignKeyConstraint(["line_id"], ["ad_lines.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("line_id", "remote_id"),
    )
    op.create_table(
        "ad_item_days",
        sa.Column("item_id", sa.String(length=36), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("spend", sa.Integer(), nullable=False),
        sa.Column("impressions", sa.Integer(), nullable=False),
        sa.Column("clicks", sa.Integer(), nullable=False),
        sa.Column("conversions", sa.Double(), nullable=False),
        *(sa.Column(name, sa.Integer(), nullable=True)
          for name in ("engagements", "reactions", "comments", "shares", "saves", "video_views")),
        sa.ForeignKeyConstraint(["item_id"], ["ad_items.id"]),
        sa.PrimaryKeyConstraint("item_id", "day"),
    )
    op.create_table(
        "ad_item_syncs",
        sa.Column("line_id", sa.String(length=36), nullable=False),
        sa.Column("through", sa.Date(), nullable=True),
        sa.ForeignKeyConstraint(["line_id"], ["ad_lines.id"]),
        sa.PrimaryKeyConstraint("line_id"),
    )


def downgrade():
    op.drop_table("ad_item_syncs")
    op.drop_table("ad_item_days")
    op.drop_table("ad_items")
    with op.batch_alter_table("ad_leads") as batch:
        batch.drop_column("creative_id")
