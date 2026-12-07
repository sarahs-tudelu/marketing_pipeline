"""Record each platform's website clicks for advertising lines and single ads."""

import sqlalchemy as sa
from alembic import op

revision = "c3e8a2f61d97"
down_revision = "d1af802b749c"
branch_labels = None
depends_on = None


def upgrade():
    # Earlier days stay empty: the platforms restate only recent days, and "not read" differs from zero.
    for table in ("ad_days", "platform_ad_days"):
        op.add_column(table, sa.Column("website_clicks", sa.Integer(), nullable=True))


def downgrade():
    for table in ("platform_ad_days", "ad_days"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("website_clicks")
