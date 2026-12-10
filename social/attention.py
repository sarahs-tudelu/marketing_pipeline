"""The latest post in each explicit retry, media revision or repost history."""

from sqlalchemy import Text, cast, func, select, tuple_, union

from .models import CheckResult, MediaJob, Post, PostAvailability, PostRepost, PostRetry, Transition
from .studio.recovery import CHECKS, check_details


def attention_query(*columns):
    parent = MediaJob.brief[("replaces", "post_id")].as_string()
    edges = union(
        select(parent.label("parent"), MediaJob.post_id.label("child")).where(
            MediaJob.state != "cancelled", MediaJob.post_id.is_not(None), parent.is_not(None)
        ),
        select(PostRetry.original_post_id, PostRetry.retry_post_id),
        # A deleted repost can be requested again from its unavailable original.
        select(PostRepost.original_post_id, PostRepost.repost_post_id)
        .join(Post, Post.id == PostRepost.repost_post_id)
        .where(Post.status != "deleted"),
    ).cte("renditions")
    parents = select(edges.c.parent)
    leaves = select(edges.c.child).distinct().where(edges.c.child.not_in(parents)).cte("leaves")
    # Trace each leaf through its connected history. A delivery retry can move a media job
    # to its successor, and older histories may have more than one finished branch.
    neighbors = (
        select(edges.c.parent.label("a"), edges.c.child.label("b"))
        .union_all(select(edges.c.child, edges.c.parent))
        .cte("neighbors")
    )
    history = select(leaves.c.child.label("leaf"), cast(leaves.c.child, Text).label("node")).cte(
        "history", recursive=True
    )
    history = history.union(
        select(history.c.leaf, cast(neighbors.c.b, Text)).join(neighbors, neighbors.c.a == history.c.node)
    )
    families = select(history.c.leaf, func.min(history.c.node).label("family")).group_by(history.c.leaf).cte()
    ranked = (
        select(
            Post.id,
            func.row_number()
            .over(partition_by=families.c.family, order_by=(Post.created_at.desc(), Post.id.desc()))
            .label("rank"),
        )
        .join(families, families.c.leaf == Post.id)
        .cte()
    )
    closed = select(MediaJob.post_id).where(MediaJob.dismissed_at.is_not(None), MediaJob.post_id.is_not(None))
    unavailable = select(PostAvailability.post_id).where(
        PostAvailability.state.in_(["unavailable", "unknown"])
    )
    return (
        select(*columns)
        .select_from(Post)
        .where(
            Post.id.not_in(parents),
            Post.id.not_in(select(ranked.c.id).where(ranked.c.rank > 1)),
            (Post.status != "failed") | Post.id.not_in(closed),
            Post.status.in_(["held", "failed", "awaiting_review", "awaiting_manual"])
            | ((Post.status == "published") & Post.id.in_(unavailable)),
        )
    )


def attention_details(db, posts, availability):
    stopped = [post.id for post in posts if post.status in {"held", "failed"}]
    reasons, repairs = {}, {}
    if stopped:
        latest = (
            select(func.max(Transition.id))
            .join(Post, Post.id == Transition.post_id)
            .where(
                Post.id.in_(stopped),
                Transition.to_status == Post.status,
                Transition.from_status != Transition.to_status,
            )
            .group_by(Transition.post_id)
        )
        reasons = dict(
            db.execute(select(Transition.post_id, Transition.reason).where(Transition.id.in_(latest))).all()
        )
        held = [
            post.id
            for post in posts
            if post.status == "held" and reasons.get(post.id, "").startswith("Pre-publish checks:")
        ]
        if held:
            latest_check = (
                select(func.max(CheckResult.id))
                .where(CheckResult.post_id.in_(held))
                .group_by(CheckResult.post_id)
            )
            latest_run = select(CheckResult.post_id, CheckResult.run_id).where(
                CheckResult.id.in_(latest_check)
            )
            failures = db.scalars(
                select(CheckResult)
                .where(
                    tuple_(CheckResult.post_id, CheckResult.run_id).in_(latest_run),
                    CheckResult.passed.is_(False),
                )
                .order_by(CheckResult.id)
            )
            by_post = {}
            for check in failures:
                title = CHECKS.get(check.name, (check.name, ""))[0]
                details = check_details(check)
                by_post.setdefault(check.post_id, []).append(" ".join([title, *details[:1]]))
            reasons.update({pid: " ".join(lines) for pid, lines in by_post.items()})
        parent = MediaJob.brief[("replaces", "post_id")].as_string()
        for source, job_id, state, error, owner_id in db.execute(
            select(parent, MediaJob.id, MediaJob.state, MediaJob.error, MediaJob.brief["media_owner_id"].as_string())
            .where(
                parent.in_(stopped),
                MediaJob.post_id.is_(None),
                MediaJob.state != "cancelled",
                MediaJob.dismissed_at.is_(None),
            )
            .order_by(MediaJob.created_at, MediaJob.id)
        ):
            if state == "waiting_media" and (owner := db.get(MediaJob, owner_id)):
                job_id, state, error = owner.id, owner.state, owner.error
            repairs[source] = {"id": job_id, "state": state, "error": error}
    details = {}
    for post in posts:
        if post.status == "published":
            presence = availability.get(post.id)
            reason = (presence and presence.reason) or "Review availability on the platform."
        elif post.status == "awaiting_review":
            reason = "Ready for approval."
        elif post.status == "awaiting_manual":
            reason = "Complete delivery in the TikTok app."
        elif post.status == "held":
            reason = reasons.get(post.id) or post.error
        else:
            reason = post.error or reasons.get(post.id)
        details[post.id] = {"reason": reason or "See post history.", "repair": repairs.get(post.id)}
    return details
