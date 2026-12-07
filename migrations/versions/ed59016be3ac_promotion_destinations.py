"""Keep a separate promotion history per destination for each published source."""

import sqlalchemy as sa
from alembic import op

revision = "ed59016be3ac"
down_revision = "e00732b1e94f"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "ad_promotion_rules", sa.Column("source_platform", sa.String(20), nullable=False, server_default="")
    )
    op.add_column(
        "ad_promotion_rules", sa.Column("destination_options", sa.JSON(), nullable=False, server_default="{}")
    )
    table = "ad_post_promotions"
    previous = next(
        c
        for c in sa.inspect(op.get_bind()).get_unique_constraints(table)
        if c["column_names"] == ["source_id", "variant"]
    )
    with op.batch_alter_table(
        table, naming_convention={"uq": "uq_%(table_name)s_%(column_0_N_name)s"}
    ) as batch:
        batch.drop_constraint(previous["name"] or "uq_ad_post_promotions_source_id_variant", type_="unique")
        batch.create_unique_constraint(
            "uq_promotion_source_platform_variant", ["source_id", "platform", "variant"]
        )


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT COUNT(*) FROM ad_promotion_rules WHERE source_platform <> '' "
            "OR platform IN ('google','youtube','microsoft','chatgpt','reddit')"
        )
    ):
        raise RuntimeError("The previous schema cannot represent cross-platform promotion rules.")
    with op.batch_alter_table("ad_post_promotions") as batch:
        batch.drop_constraint("uq_promotion_source_platform_variant", type_="unique")
        batch.create_unique_constraint("uq_ad_post_promotions_source_id_variant", ["source_id", "variant"])
    op.drop_column("ad_promotion_rules", "source_platform")
    op.drop_column("ad_promotion_rules", "destination_options")
