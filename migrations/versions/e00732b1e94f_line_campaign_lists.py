"""Let an advertising line run several Studio campaigns, or all of them.

Each line keeps the campaign it was registered with. A line that already receives automatic
promotions has been running posts from every campaign, so it is set to all of them.
"""

import sqlalchemy as sa
from alembic import op

revision = "e00732b1e94f"
down_revision = "8b21d74ca90e"
branch_labels = None
depends_on = None

lines = sa.table(
    "ad_lines", sa.column("id", sa.String), sa.column("campaign_id", sa.String), sa.column("campaign_ids", sa.JSON)
)


def keep_partial_indexes(batch, bind):
    # Rebuilding the SQLite table must keep these unique only among lines that aren't deleted.
    if bind.dialect.name != "sqlite":
        return
    for obj in ("budget", "report"):
        name = "uq_ad_lines_current_" + obj
        batch.drop_index(name)
        batch.create_index(name, ["network", "account", obj + "_id"], unique=True,
                           sqlite_where=sa.text("deleted_at IS NULL"))


def change_table(upgrading):
    bind = op.get_bind()
    if upgrading:
        with op.batch_alter_table("ad_lines") as batch:
            batch.add_column(sa.Column("campaign_ids", sa.JSON(), nullable=False, server_default="[]"))
        promoted = set(bind.scalars(sa.text("SELECT line_id FROM ad_promotion_rules")))
        for key, campaign in bind.execute(sa.select(lines.c.id, lines.c.campaign_id)).all():
            bind.execute(lines.update().where(lines.c.id == key)
                         .values(campaign_ids=[] if key in promoted else [campaign]))
        with op.batch_alter_table("ad_lines") as batch:
            batch.alter_column("campaign_ids", existing_type=sa.JSON(), server_default=None)
            batch.drop_column("campaign_id")
            keep_partial_indexes(batch, bind)
        return
    with op.batch_alter_table("ad_lines") as batch:
        batch.add_column(sa.Column("campaign_id", sa.String(36), nullable=True))
    # The previous schema holds one campaign per line: the first listed, or for a line that ran
    # all of them, the first by name.
    fallback = bind.scalar(sa.text("SELECT id FROM media_campaigns ORDER BY name, id LIMIT 1"))
    for key, ids in bind.execute(sa.select(lines.c.id, lines.c.campaign_ids)).all():
        campaign = ids[0] if ids else fallback
        if campaign is None:
            raise RuntimeError("The previous schema needs a Studio campaign for every advertising line.")
        bind.execute(lines.update().where(lines.c.id == key).values(campaign_id=campaign))
    with op.batch_alter_table("ad_lines") as batch:
        batch.alter_column("campaign_id", existing_type=sa.String(36), nullable=False)
        batch.create_foreign_key("ad_lines_campaign_id_fkey", "media_campaigns", ["campaign_id"], ["id"])
        batch.drop_column("campaign_ids")
        keep_partial_indexes(batch, bind)


def migrate(upgrading):
    if op.get_bind().dialect.name != "sqlite":
        change_table(upgrading)
        return
    # Rebuild the referenced SQLite table as one transaction, keeping its child rows intact.
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            bind.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                change_table(upgrading)
                if bind.exec_driver_sql("PRAGMA foreign_key_check").first():
                    raise RuntimeError("Advertising line migration found a broken foreign key")
            except BaseException:
                bind.exec_driver_sql("ROLLBACK")
                raise
            bind.exec_driver_sql("COMMIT")
        finally:
            bind.exec_driver_sql("PRAGMA foreign_keys=ON")


def upgrade():
    migrate(True)


def downgrade():
    migrate(False)
