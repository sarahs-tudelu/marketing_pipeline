"""Record who each advertising line targets, and which audience a style guides.

Existing lines start as General, so their ads keep the wording they have. Existing style guidance
keeps applying to every audience.
"""

import sqlalchemy as sa
from alembic import op

revision = "a4d9e1c57b20"
down_revision = "c3e8a2f61d97"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ad_lines", sa.Column("audience", sa.String(40), nullable=False, server_default="general"))
    op.add_column("ad_playbook", sa.Column("audience", sa.String(40), nullable=False, server_default=""))


def downgrade():
    # Dropped in place: rebuilding ad_lines would disturb the rows that reference it.
    op.drop_column("ad_playbook", "audience")
    op.drop_column("ad_lines", "audience")
