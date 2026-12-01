"""shared ads optimizer"""

import sqlalchemy as sa
from alembic import op

revision = "fd37f5ddd357"
down_revision = "6ac4f7128e30"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ad_audit",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("when", sa.DateTime(), nullable=False),
        sa.Column("actor", sa.String(length=200), nullable=False),
        sa.Column("action", sa.String(length=70), nullable=False),
        sa.Column("subject", sa.String(length=150), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "ad_events",
        sa.Column("id", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=250), nullable=False),
        sa.Column("starts", sa.Date(), nullable=False),
        sa.Column("ends", sa.Date(), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("verified_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "ad_policy",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("monthly_cents", sa.Integer(), nullable=False),
        sa.Column("event_cents", sa.Integer(), nullable=False),
        sa.Column("reserve_percent", sa.Integer(), nullable=False),
        sa.Column("platform_percent", sa.Integer(), nullable=False),
        sa.Column("daily_floor", sa.Integer(), nullable=False),
        sa.Column("approval_cents", sa.Integer(), nullable=False),
        sa.Column("lag_days", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(length=20), nullable=False),
        sa.Column("killed", sa.Boolean(), nullable=False),
        sa.Column("started", sa.Date(), nullable=True),
        sa.Column("crm_through", sa.Date(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "ad_reports",
        sa.Column("week", sa.Date(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("narrative", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("week"),
    )
    op.create_table(
        "ad_signals",
        sa.Column("id", sa.String(length=100), nullable=False),
        sa.Column("source", sa.String(length=200), nullable=False),
        sa.Column("signal", sa.Text(), nullable=False),
        sa.Column("observed", sa.Date(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "ad_lines",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("campaign_id", sa.String(length=36), nullable=False),
        sa.Column("platform", sa.String(length=20), nullable=False),
        sa.Column("network", sa.String(length=20), nullable=False),
        sa.Column("account", sa.String(length=100), nullable=False),
        sa.Column("report_id", sa.String(length=100), nullable=False),
        sa.Column("budget_id", sa.String(length=100), nullable=False),
        sa.Column("daily_cents", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("pool", sa.String(length=20), nullable=False),
        sa.Column("event_id", sa.String(length=100), nullable=True),
        sa.Column("location", sa.String(length=200), nullable=False),
        sa.Column("through", sa.Date(), nullable=True),
        sa.Column("report_started_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["campaign_id"],
            ["media_campaigns.id"],
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["ad_events.id"],
        ),
        sa.ForeignKeyConstraint(
            ["platform"],
            ["accounts.platform"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("network", "account", "budget_id"),
        sa.UniqueConstraint("network", "account", "report_id"),
    )
    op.create_table(
        "ad_creatives",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("post_id", sa.String(length=36), nullable=False),
        sa.Column("line_id", sa.String(length=36), nullable=False),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("remote_id", sa.String(length=200), nullable=False),
        sa.ForeignKeyConstraint(
            ["line_id"],
            ["ad_lines.id"],
        ),
        sa.ForeignKeyConstraint(
            ["post_id"],
            ["posts.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("post_id", "line_id"),
    )
    op.create_table(
        "ad_days",
        sa.Column("line_id", sa.String(length=36), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("spend", sa.Integer(), nullable=False),
        sa.Column("impressions", sa.Integer(), nullable=False),
        sa.Column("clicks", sa.Integer(), nullable=False),
        sa.Column("conversions", sa.Double(), nullable=False),
        sa.Column("saves", sa.Integer(), nullable=False),
        sa.Column("shares", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["line_id"],
            ["ad_lines.id"],
        ),
        sa.PrimaryKeyConstraint("line_id", "day"),
    )
    op.create_table(
        "ad_decisions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("week", sa.Date(), nullable=False),
        sa.Column("line_id", sa.String(length=36), nullable=False),
        sa.Column("before", sa.Integer(), nullable=False),
        sa.Column("after", sa.Integer(), nullable=False),
        sa.Column("reason", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("reviewer", sa.String(length=200), nullable=False),
        sa.ForeignKeyConstraint(
            ["line_id"],
            ["ad_lines.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("week", "line_id"),
    )
    op.create_table(
        "ad_experiments",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("platform", sa.String(length=20), nullable=False),
        sa.Column("source_id", sa.String(length=36), nullable=False),
        sa.Column("starts", sa.Date(), nullable=False),
        sa.Column("cap_cents", sa.Integer(), nullable=False),
        sa.Column("control", sa.JSON(), nullable=False),
        sa.Column("variant", sa.JSON(), nullable=False),
        sa.Column("hypothesis", sa.Text(), nullable=False),
        sa.Column("arms", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.ForeignKeyConstraint(
            ["platform"],
            ["accounts.platform"],
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["posts.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "ad_leads",
        sa.Column("id", sa.String(length=100), nullable=False),
        sa.Column("line_id", sa.String(length=36), nullable=True),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("qualified", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["line_id"],
            ["ad_lines.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "ad_playbook",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("experiment_id", sa.String(length=36), nullable=False),
        sa.Column("platform", sa.String(length=20), nullable=False),
        sa.Column("tags", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("approved_at", sa.DateTime(), nullable=True),
        sa.Column("actor", sa.String(length=200), nullable=False),
        sa.ForeignKeyConstraint(
            ["experiment_id"],
            ["ad_experiments.id"],
        ),
        sa.ForeignKeyConstraint(
            ["platform"],
            ["accounts.platform"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("experiment_id"),
    )
    op.add_column("posts", sa.Column("ad_only", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("posts", sa.Column("style_tags", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("posts", "style_tags")
    op.drop_column("posts", "ad_only")
    op.drop_table("ad_playbook")
    op.drop_table("ad_leads")
    op.drop_table("ad_experiments")
    op.drop_table("ad_decisions")
    op.drop_table("ad_days")
    op.drop_table("ad_creatives")
    op.drop_table("ad_lines")
    op.drop_table("ad_signals")
    op.drop_table("ad_reports")
    op.drop_table("ad_policy")
    op.drop_table("ad_events")
    op.drop_table("ad_audit")
