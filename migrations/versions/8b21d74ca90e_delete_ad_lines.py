"""Keep deleted line history and release its provider IDs for a new registration."""

import sqlalchemy as sa
from alembic import op

revision = "8b21d74ca90e"
down_revision = "7f6b0924a315"
branch_labels = None
depends_on = None


def change_table(upgrading):
    bind = op.get_bind()
    convention = {"uq": "uq_%(table_name)s_%(column_0_N_name)s"}
    old = {tuple(c["column_names"]): c["name"] for c in sa.inspect(bind).get_unique_constraints("ad_lines")}
    with op.batch_alter_table("ad_lines", naming_convention=convention) as batch:
        if upgrading:
            batch.add_column(sa.Column("deleted_at", sa.DateTime(), nullable=True))
        for obj in ("budget", "report"):
            cols = ("network", "account", obj + "_id")
            legacy = "uq_ad_lines_" + "_".join(cols)
            current = "uq_ad_lines_current_" + obj
            if upgrading:
                batch.drop_constraint(old[cols] or legacy, type_="unique")
                batch.create_index(current, list(cols), unique=True, sqlite_where=sa.text("deleted_at IS NULL"),
                                   postgresql_where=sa.text("deleted_at IS NULL"))
            else:
                batch.drop_index(current)
                batch.create_unique_constraint(legacy, list(cols))
        if not upgrading:
            batch.drop_column("deleted_at")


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
    if op.get_bind().scalar(sa.text("SELECT COUNT(*) FROM ad_lines WHERE deleted_at IS NOT NULL")):
        raise RuntimeError("The previous schema cannot represent deleted advertising lines.")
    migrate(False)
