"""Store per-platform automatic promotions and their source, caption and delivery records."""

import sqlalchemy as sa
from alembic import op

revision = "7f6b0924a315"
down_revision = "5b8e2c41d7a9"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ad_promotion_rules",
        sa.Column("platform", sa.String(20), sa.ForeignKey("accounts.platform"), primary_key=True),
        sa.Column("line_id", sa.String(36), sa.ForeignKey("ad_lines.id"), nullable=False),
        sa.Column("daily_cents", sa.Integer(), nullable=False),
        sa.Column("selection", sa.String(20), nullable=False),
        sa.Column("caption_mode", sa.String(20), nullable=False),
        sa.Column("copy_brief", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("since", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "ad_post_promotions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("source_id", sa.String(36), sa.ForeignKey("posts.id"), nullable=False),
        sa.Column("source_digest", sa.String(64), nullable=False),
        sa.Column("variant", sa.String(16), nullable=False),
        sa.Column("platform", sa.String(20), sa.ForeignKey("ad_promotion_rules.platform"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("line_id", sa.String(36), sa.ForeignKey("ad_lines.id"), nullable=False),
        sa.Column("post_id", sa.String(36), sa.ForeignKey("posts.id")),
        sa.Column("creative_id", sa.String(36), sa.ForeignKey("ad_creatives.id")),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("source_id", "variant"),
    )
    op.create_index("ix_ad_post_promotions_due", "ad_post_promotions", ["status", "next_attempt"])


def downgrade():
    op.drop_table("ad_post_promotions")
    op.drop_table("ad_promotion_rules")
