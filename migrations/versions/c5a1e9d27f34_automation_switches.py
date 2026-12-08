"""Keep the automation switches administrators set.

Each switch allows or withholds one kind of action Studio can take without a person. A switch that
was never set keeps its default, so applying this changes nothing Studio does.
"""

import sqlalchemy as sa
from alembic import op

revision = "c5a1e9d27f34"
down_revision = "b8f3d2c6a471"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ad_policy", sa.Column("automation", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("ad_policy", "automation")
