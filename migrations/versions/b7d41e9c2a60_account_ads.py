"""Read every ad in a connected ad account, not only those in registered lines.

Ads are kept per ad account, so one made in an ads manager outside a registered line is reported
too. Each ad records its latest status and content. Existing per-ad results move across: an ad
recorded under two registrations of the same line keeps one history.
"""

import sqlalchemy as sa
from alembic import op

revision = "b7d41e9c2a60"
down_revision = "6cfa642bdd36"
branch_labels = None
depends_on = None

COUNTS = ("engagements", "reactions", "comments", "shares", "saves", "video_views")
DAY_COLUMNS = ("day", "spend", "impressions", "clicks", "conversions", *COUNTS)


def day_columns(key):
    return [
        sa.Column(key, sa.String(length=36), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("spend", sa.Integer(), nullable=False),
        sa.Column("impressions", sa.Integer(), nullable=False),
        sa.Column("clicks", sa.Integer(), nullable=False),
        sa.Column("conversions", sa.Double(), nullable=False),
        *(sa.Column(name, sa.Integer(), nullable=True) for name in COUNTS),
    ]


def upgrade():
    op.create_table(
        "platform_ads",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("network", sa.String(length=20), nullable=False),
        sa.Column("account", sa.String(length=100), nullable=False),
        sa.Column("remote_id", sa.String(length=200), nullable=False),
        sa.Column("line_id", sa.String(length=36), nullable=True),
        sa.Column("platform", sa.String(length=20), nullable=False),
        sa.Column("group_id", sa.String(length=200), nullable=False),
        sa.Column("group_name", sa.String(length=300), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("status", sa.String(length=60), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("preview_url", sa.Text(), nullable=False),
        sa.Column("post_ref", sa.String(length=300), nullable=False),
        sa.Column("post_url", sa.Text(), nullable=False),
        sa.Column("creative_id", sa.String(length=36), nullable=True),
        sa.Column("post_id", sa.String(length=36), nullable=True),
        sa.Column("seen_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["creative_id"], ["ad_creatives.id"]),
        sa.ForeignKeyConstraint(["line_id"], ["ad_lines.id"]),
        sa.ForeignKeyConstraint(["post_id"], ["posts.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("network", "account", "remote_id"),
    )
    op.create_table(
        "platform_ad_days",
        *day_columns("ad_id"),
        sa.ForeignKeyConstraint(["ad_id"], ["platform_ads.id"]),
        sa.PrimaryKeyConstraint("ad_id", "day"),
    )
    op.create_table(
        "ad_account_syncs",
        sa.Column("network", sa.String(length=20), nullable=False),
        sa.Column("account", sa.String(length=100), nullable=False),
        sa.Column("through", sa.Date(), nullable=True),
        sa.Column("attempted_at", sa.DateTime(), nullable=True),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column("listed_at", sa.DateTime(), nullable=True),
        sa.Column("list_error", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("network", "account"),
    )
    bind = op.get_bind()
    # A current registration's copy of an ad wins over one kept under a deleted registration.
    items = bind.execute(sa.text(
        "SELECT i.id, l.network, l.account, i.remote_id, i.line_id, l.platform, l.report_id, i.name, i.creative_id,"
        " l.deleted_at, c.post_id FROM ad_items i JOIN ad_lines l ON l.id = i.line_id"
        " LEFT JOIN ad_creatives c ON c.id = i.creative_id ORDER BY l.deleted_at IS NULL, l.deleted_at, i.id"
    )).all()
    kept, moved = {}, {}
    for key, network, account, remote, line, platform, group, name, creative, deleted, post in items:
        ad = kept.setdefault((network, account, remote), {"id": key})
        ad.update(network=network, account=account, remote_id=remote, line_id=None if deleted else line,
                  platform="" if network == "meta" else platform, group_id=group, name=name or ad.get("name", ""),
                  creative_id=creative or ad.get("creative_id"), post_id=post or ad.get("post_id"))
        moved[key] = ad["id"]
    for ad in kept.values():
        bind.execute(sa.text(
            "INSERT INTO platform_ads (id, network, account, remote_id, line_id, platform, group_id, group_name, name,"
            " status, state, text, preview_url, post_ref, post_url, creative_id, post_id)"
            " VALUES (:id, :network, :account, :remote_id, :line_id, :platform, :group_id, '', :name,"
            " '', '', '', '', '', '', :creative_id, :post_id)"
        ), ad)
    seen = set()
    columns = ", ".join(DAY_COLUMNS)
    for row in bind.execute(sa.text(f"SELECT item_id, {columns} FROM ad_item_days")).mappings().all():
        target = moved[row["item_id"]]
        if (target, row["day"]) in seen:
            continue  # Registrations never share a day, so this only drops an exact repeat.
        seen.add((target, row["day"]))
        bind.execute(sa.text(f"INSERT INTO platform_ad_days (ad_id, {columns}) VALUES (:ad_id, "
                             + ", ".join(":" + c for c in DAY_COLUMNS) + ")"), dict(row) | {"ad_id": target})
    # Restate from the earliest day any line of the account had reached.
    for network, account, through in bind.execute(sa.text(
        "SELECT l.network, l.account, MIN(s.through) FROM ad_item_syncs s JOIN ad_lines l ON l.id = s.line_id"
        " GROUP BY l.network, l.account"
    )).all():
        bind.execute(sa.text(
            "INSERT INTO ad_account_syncs (network, account, through, error, list_error)"
            " VALUES (:network, :account, :through, '', '')"
        ), {"network": network, "account": account, "through": through})
    op.drop_table("ad_item_syncs")
    op.drop_table("ad_item_days")
    op.drop_table("ad_items")


def downgrade():
    op.create_table(
        "ad_items",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("line_id", sa.String(length=36), nullable=False),
        sa.Column("remote_id", sa.String(length=200), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("creative_id", sa.String(length=36), nullable=True),
        sa.ForeignKeyConstraint(["creative_id"], ["ad_creatives.id"]),
        sa.ForeignKeyConstraint(["line_id"], ["ad_lines.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("line_id", "remote_id"),
    )
    op.create_table(
        "ad_item_days",
        *day_columns("item_id"),
        sa.ForeignKeyConstraint(["item_id"], ["ad_items.id"]),
        sa.PrimaryKeyConstraint("item_id", "day"),
    )
    op.create_table(
        "ad_item_syncs",
        sa.Column("line_id", sa.String(length=36), nullable=False),
        sa.Column("through", sa.Date(), nullable=True),
        sa.ForeignKeyConstraint(["line_id"], ["ad_lines.id"]),
        sa.PrimaryKeyConstraint("line_id"),
    )
    bind = op.get_bind()
    # The earlier schema kept only ads in registered lines.
    bind.execute(sa.text(
        "INSERT INTO ad_items (id, line_id, remote_id, name, creative_id)"
        " SELECT id, line_id, remote_id, name, creative_id FROM platform_ads WHERE line_id IS NOT NULL"
    ))
    columns = ", ".join(DAY_COLUMNS)
    bind.execute(sa.text(
        f"INSERT INTO ad_item_days (item_id, {columns}) SELECT d.ad_id, {', '.join('d.' + c for c in DAY_COLUMNS)}"
        " FROM platform_ad_days d JOIN platform_ads a ON a.id = d.ad_id WHERE a.line_id IS NOT NULL"
    ))
    bind.execute(sa.text(
        "INSERT INTO ad_item_syncs (line_id, through) SELECT l.id, s.through FROM ad_lines l"
        " JOIN ad_account_syncs s ON s.network = l.network AND s.account = l.account WHERE l.deleted_at IS NULL"
    ))
    op.drop_table("ad_account_syncs")
    op.drop_table("platform_ad_days")
    op.drop_table("platform_ads")
