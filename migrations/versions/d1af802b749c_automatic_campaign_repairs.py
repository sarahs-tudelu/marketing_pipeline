"""Return machine-repaired recurring posts to their campaign workflow."""

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "d1af802b749c"
down_revision = "b7d41e9c2a60"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    meta = sa.MetaData()
    jobs, posts, history, requests, retries, controls = (
        sa.Table(name, meta, autoload_with=conn, resolve_fks=False)
        for name in ("media_jobs", "posts", "transitions", "requests", "post_retries", "controls")
    )
    # Take the same delivery lock as the scheduler and media binder on both database engines.
    conn.execute(controls.update().where(controls.c.id == 1).values(revision=controls.c.revision))
    j, p, t, r = jobs.c, posts.c, history.c, requests.c
    parent = j.brief[("replaces", "post_id")].as_string()
    automatic = (j.brief[("replaces", "requested_by")].as_string() == "pipeline") & (
        j.brief[("replaces", "auto_attempt")].as_integer() > 0
    )

    # Older workers marked even the original post as requiring review when they queued a repair.
    # Recover its policy from campaign membership and the history of this particular destination.
    # Draft creation is recorded as admin. Requesting fresh checks also preserves review policy.
    creation = (t.from_status == "") & (t.to_status == "draft") & (t.reason == "Draft created")
    recheck = (t.to_status == "generated") & (t.reason == "Requested automated recheck")
    human_action = (t.actor != "pipeline") & ~(creation | recheck)
    stopped = (t.to_status == "awaiting_review") & (t.from_status != "checked")
    safe_posts = sa.select(p.id).where(
        p.ad_only.is_(False), p.human_approved_digest == "",
        p.remote_id == "", p.live_url == "", p.published_at.is_(None), ~p.error.startswith("ambiguous:"),
        p.id.not_in(sa.select(retries.c.retry_post_id)),
        ~sa.select(t.id).where(t.post_id == p.id, human_action | stopped).exists(),
        ~sa.select(r.id).where(
            r.post_id == p.id, r.irreversible.is_(True) | r.step.in_(["publish", "inbox-init"]),
            r.state.not_in(["rejected", "retryable"]),
        ).exists(),
        # A manual revision can be requested and cancelled while a post is already held,
        # leaving a job record but no lifecycle transition on the original.
        ~sa.select(j.id).where(parent == p.id, sa.func.coalesce(automatic, sa.false()).is_(False)).exists(),
    ).cte("safe_posts")
    safe_ids = sa.select(safe_posts.c.id)
    lineage = sa.select(j.post_id, j.platform).where(
        j.campaign_id.is_not(None), parent.is_(None), j.post_id.in_(safe_ids)
    ).cte("campaign_lineage", recursive=True)
    same_destination = (parent == lineage.c.post_id) & (j.platform == lineage.c.platform)
    lineage = lineage.union(
        sa.select(j.post_id, j.platform).join(lineage, same_destination).where(
            automatic, j.state != "cancelled", j.post_id.in_(safe_ids)
        )
    )
    repair_ids = sa.select(j.id).join(
        lineage, (parent == lineage.c.post_id) & (j.platform == lineage.c.platform)
    ).where(automatic)
    current_posts = sa.select(p.id).where(
        p.id.in_(safe_ids), p.status.in_(["draft", "generated", "held", "awaiting_review"]),
        (p.status != "awaiting_review") | sa.select(t.id).where(
            t.post_id == p.id, t.from_status == "checked", t.to_status == "awaiting_review", t.actor == "pipeline",
        ).exists(),
        ~sa.select(j.id).where(parent == p.id, j.state != "cancelled").exists(),
    )
    candidates = sa.select(j.id, j.brief, j.post_id).where(
        j.id.in_(repair_ids), j.state != "cancelled", j.dismissed_at.is_(None),
        j.brief["workflow"].as_string() == "immediate", j.post_id.is_(None) | j.post_id.in_(current_posts),
    ).with_for_update()
    for job_id, brief, post_id in conn.execute(candidates).all():
        if post_id:
            status = conn.scalar(sa.select(p.status).where(p.id == post_id, p.id.in_(current_posts)).with_for_update())
            if not status:
                continue
            values = {"human_review_required": False}
            if status == "awaiting_review":
                values.update(status="generated", approved_digest="", scheduled_at=None, next_attempt_at=None)
                conn.execute(history.insert().values(
                    post_id=post_id, from_status=status, to_status="generated", actor="migration",
                    reason="Automatic campaign media repair returned for fresh checks",
                    created_at=datetime.now(timezone.utc).replace(tzinfo=None),
                ))
            conn.execute(posts.update().where(p.id == post_id).values(**values))
        conn.execute(jobs.update().where(j.id == job_id).values(brief=brief | {"workflow": "automatic"}))


def downgrade():
    # Review decisions and deliveries made after upgrading retain their recorded lifecycle.
    pass
