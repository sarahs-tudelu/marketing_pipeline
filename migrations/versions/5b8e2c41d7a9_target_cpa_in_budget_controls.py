"""Keep the target cost per qualified lead with the other saved budget controls."""

import os

import sqlalchemy as sa
from alembic import op
from dotenv import dotenv_values

revision = "5b8e2c41d7a9"
down_revision = "c031a7b8e529"
branch_labels = None
depends_on = None


def environment_target():
    # The target used to come from ADS_TARGET_CPA_CENTS; keep a value the server still sets.
    saved = dotenv_values(os.environ.get("TUDELU_ENV_FILE", ".env"))
    value = (os.environ.get("ADS_TARGET_CPA_CENTS") or saved.get("ADS_TARGET_CPA_CENTS") or "").strip()
    return int(value) if value.isdigit() else 0


def upgrade():
    op.add_column(
        "ad_policy", sa.Column("target_cpa_cents", sa.Integer(), nullable=False, server_default="0")
    )
    if cents := environment_target():
        op.execute(sa.text("UPDATE ad_policy SET target_cpa_cents = :cents").bindparams(cents=cents))


def downgrade():
    op.drop_column("ad_policy", "target_cpa_cents")
