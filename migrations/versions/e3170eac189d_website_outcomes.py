"""Record completed Tudelu website actions by post or paid creative."""

import sqlalchemy as sa
from alembic import op

revision = "e3170eac189d"
down_revision = "d7b4f0a92c61"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "website_outcomes",
        sa.Column("kind", sa.String(32), primary_key=True),
        sa.Column("receipt", sa.String(64), primary_key=True),
        sa.Column("click_id", sa.String(36), nullable=False),
        sa.Column("clicked_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=False),
        sa.Column("post_id", sa.String(36), sa.ForeignKey("posts.id"), nullable=False),
        sa.Column("creative_id", sa.String(36), sa.ForeignKey("ad_creatives.id")),
        sa.Column("amount_cents", sa.Integer()),
    )
    op.create_index("ix_website_outcomes_click_id", "website_outcomes", ["click_id"])
    op.create_index("ix_website_outcomes_completed_at", "website_outcomes", ["completed_at"])


def downgrade():
    op.drop_table("website_outcomes")
