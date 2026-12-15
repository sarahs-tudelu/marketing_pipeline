"""Current media attempts shown in Studio and used to gate recurring campaign batches."""

import hashlib
import json

from sqlalchemy import case, func, select, update
from sqlalchemy.orm import load_only

from social.publishing.human_review import UNPUBLISHED_STATES, delivery_reported, possible_delivery_requests
from social.publishing.lifecycle import PostConflict

from ..db import now
from ..models import MediaCampaign, MediaJob, Post, PostRetry
from .planning.idea_plan import _platform_names

DELIVERY_STATES = {"approved", "scheduled", "publishing", "awaiting_manual", "published"}
ATTENTION_STATES = {"held", "failed", "uncertain"}


def dismiss_completed(db, job, post_id):
    # A delivery retry can reassign this job to a new post while the old card is open.
    closed_posts = select(Post.id).where(Post.status.in_(["failed", "published"]))
    changed = db.execute(
        update(MediaJob)
        .where(
            MediaJob.id == job.id,
            MediaJob.state == "complete",
            MediaJob.post_id == post_id,
            MediaJob.post_id.is_(None) | MediaJob.post_id.in_(closed_posts),
        )
        .values(dismissed_at=job.dismissed_at or now()),
        execution_options={"synchronize_session": False},
    )
    if not changed.rowcount:
        raise PostConflict("This job or its post has changed. Review its current status before removing it.")


def replaced_posts():
    original = MediaJob.brief[("replaces", "post_id")].as_string()
    return select(original).where(MediaJob.state != "cancelled", original.is_not(None)).correlate(None)


def current_attempts(*columns):
    return (
        select(*columns)
        .select_from(MediaJob)
        .outerjoin(Post, Post.id == MediaJob.post_id)
        .where(
            MediaJob.dismissed_at.is_(None),
            MediaJob.state != "cancelled",
            Post.status.is_(None) | (Post.status != "deleted"),
            MediaJob.post_id.is_(None) | MediaJob.post_id.not_in(replaced_posts()),
        )
    )


def unfinished():
    # Completed library-only work has no post. TikTok inbox delivery completes Studio's part.
    return (MediaJob.state != "complete") | Post.status.not_in(["published", "awaiting_manual", "deleted"])


def standalone_posts():
    return (
        Post.id.not_in(select(MediaJob.post_id).where(MediaJob.post_id.is_not(None)))
        & Post.id.not_in(replaced_posts())
        & ~select(PostRetry.original_post_id).where(PostRetry.original_post_id == Post.id).exists()
    )


def in_progress_count(db):
    jobs = current_attempts(func.count(MediaJob.id)).where(
        unfinished(), MediaJob.state != "waiting_media", Post.status.is_(None) | Post.status.not_in(DELIVERY_STATES)
    )
    posts = select(func.count(Post.id)).where(
        standalone_posts(), Post.status.not_in(DELIVERY_STATES | {"deleted"})
    )
    return db.scalar(select(jobs.scalar_subquery() + posts.scalar_subquery()))


def campaign_attempts(campaign_id):
    # Revisions are separate jobs without a campaign_id. Follow the post being replaced,
    # since several platforms can share one rendering job's output.
    attempts = (
        select(MediaJob.id, MediaJob.post_id).where(MediaJob.campaign_id == campaign_id).cte(recursive=True)
    )
    children = (
        select(MediaJob.id, MediaJob.post_id)
        .join(attempts, MediaJob.brief[("replaces", "post_id")].as_string() == attempts.c.post_id)
        .where(MediaJob.state != "cancelled")
    )
    attempts = attempts.union(children)
    return MediaJob.id.in_(select(attempts.c.id))


def _batch_waits(db, campaign_id, platforms=None, *, ready=None):
    query = current_attempts(MediaJob.platform, MediaJob.state, Post.status, MediaJob.brief["media_destinations"]).where(
        campaign_attempts(campaign_id), unfinished(),
        (MediaJob.state != "complete") | Post.ad_only.is_not(True) | Post.status.not_in(["approved", "awaiting_review"])
    )
    if platforms:
        # A stopped renderer from a platform removed by an edit may still own other destinations.
        query = query.where(MediaJob.platform.in_(platforms) | MediaJob.state.not_in(["failed", "uncertain"])
                            | MediaJob.brief["media_destinations"].as_string().is_not(None))
    campaign = db.get(MediaCampaign, campaign_id)
    if campaign and campaign.brief.get("rights") == "not_public":
        # Review and delivery of a simulation can continue independently of the next media batch.
        query = query.where((MediaJob.state != "complete") | Post.simulation_only.is_(False))
    query = query.where(MediaJob.state != "waiting_media").order_by(MediaJob.created_at, MediaJob.id)
    for platform, state, post_status, destinations in db.execute(query):
        name = _platform_names([platform])
        if state != "complete":
            # A renderer owns every waiting member until the shared media is finished.
            targets = set(destinations or [platform])
            if platforms and targets.isdisjoint(platforms):
                # Preserve the generation lock across a change to the saved audience.
                targets = set(platforms)
            elif ready and not targets.isdisjoint(ready) and campaign.brief.get("rights") == "not_public":
                # Keep the existing single-generation limit for simulated campaigns.
                targets = set(ready)
            if destinations:
                yield targets, f"The shared media job for {_platform_names(list(destinations))} in the previous batch is {state}."
            else:
                yield targets, f"The {name} media job in the previous batch is {state}."
        elif post_status == "failed":
            yield {platform}, f"The {name} post in the previous batch failed. Retry it or close the failed attempt."
        else:
            # Once bound, the owner's post is independent of its other destinations.
            yield {platform}, f"The {name} post in the previous batch is {post_status.replace('_', ' ')}."


def batch_wait_reason(db, campaign_id, platforms=None):
    return next((reason for _, reason in _batch_waits(db, campaign_id, platforms)), "")


def _campaign_waits(db, campaign, *, ready=None):
    platforms = campaign.brief["platforms"]
    yield from _batch_waits(db, campaign.id, platforms, ready=ready)
    ideas = db.execute(
        current_attempts(MediaJob.platform, MediaJob.state, MediaJob.brief["media_owner_id"].as_string().label("owner_id"))
        .where(
            MediaJob.platform.in_(platforms),
            MediaJob.brief["workflow"].as_string().in_(["next", "immediate"]),
            MediaJob.state != "complete",
        )
        .order_by(MediaJob.created_at, MediaJob.id)
    )
    for idea in ideas:
        if idea.owner_id and (owner := db.get(MediaJob, idea.owner_id)):
            destinations = _platform_names(list(owner.brief["media_destinations"]))
            yield {idea.platform}, f"Waiting for the admin's requested post idea on {destinations} ({owner.state})."
        else:
            yield {idea.platform}, f"Waiting for the admin's requested post idea on {_platform_names([idea.platform])} ({idea.state})."


def campaign_wait_reason(db, campaign):
    return next((reason for _, reason in _campaign_waits(db, campaign)), "")


def campaign_destinations(db, settings, campaign):
    """Restrict only this occurrence. Keep the saved selection and one clock for all destinations."""
    from ..campaigns import platform_ready
    from ..models import Account

    platforms = campaign.brief["platforms"]
    if campaign.brief.get("ad_only"):
        # Paid creative goes to review and has no organic connection requirement.
        reason = campaign_wait_reason(db, campaign)
        if not reason and any(not (account := db.get(Account, p)) or account.paused for p in platforms):
            reason = "Waiting for selected platforms to be unpaused."
        return ([] if reason else platforms), reason

    ready = [p for p in platforms if platform_ready(db, settings, p)]
    if not ready:
        return [], campaign_wait_reason(db, campaign) or "Waiting for a live, connected and unpaused platform."
    waiting = set()
    first_reason = ""
    for targets, reason in _campaign_waits(db, campaign, ready=ready):
        if not targets.isdisjoint(ready):
            waiting.update(targets)
            first_reason = first_reason or reason
    eligible = [p for p in ready if p not in waiting]
    return eligible, "" if eligible else first_reason


def recent_media_jobs(db, campaign_id=None, *, include_review=True):
    excluded = DELIVERY_STATES if include_review else DELIVERY_STATES | {"awaiting_review"}
    query = (
        current_attempts(MediaJob, Post, Post.id.in_(possible_delivery_requests()))
        .options(load_only(Post.status, Post.remote_id, Post.published_at, Post.live_url, Post.error))
        .where(MediaJob.state != "waiting_media", Post.status.is_(None) | Post.status.not_in(excluded),
               MediaJob.brief["media_owner_id"].as_string().is_(None) | MediaJob.post_id.is_not(None))
    )
    if campaign_id:
        query = query.where(campaign_attempts(campaign_id), unfinished()).order_by(MediaJob.created_at)
    else:
        query = query.order_by(case((unfinished(), 0), else_=1), MediaJob.created_at.desc())
        if not include_review:
            library_history = (
                select(MediaJob.id)
                .where(
                    MediaJob.state == "complete", MediaJob.post_id.is_(None), MediaJob.dismissed_at.is_(None)
                )
                .order_by(MediaJob.created_at.desc(), MediaJob.id)
                .limit(100)
            )
            query = query.where(unfinished() | MediaJob.id.in_(library_history))
    query = query.order_by(MediaJob.id)
    if include_review:
        query = query.limit(100)
    return [
        (
            job,
            post.status if post else None,
            bool(
                job.state == "complete"
                and post
                and post.status in UNPUBLISHED_STATES
                and not delivery_reported(post)
                and not delivery_request
            ),
        )
        for job, post, delivery_request in db.execute(query)
    ]


def queue_posts(*columns, campaign_id=None, review_only=False):
    """Every reviewable post, plus drafts without media jobs that need their own card."""
    current = current_attempts(MediaJob.post_id)
    if campaign_id:
        current = current.where(campaign_attempts(campaign_id))
    visible = (Post.status == "awaiting_review") & Post.id.in_(current)
    if not campaign_id:
        states = (
            Post.status == "awaiting_review"
            if review_only
            else Post.status.not_in(DELIVERY_STATES | {"deleted"})
        )
        visible |= standalone_posts() & states
    return select(*columns).where(visible).order_by(Post.created_at, Post.id)


def job_progress(job, post_status, can_delete):
    return {
        "id": job.id,
        "platform": job.platform,
        "platforms": list(job.brief.get("media_destinations", [job.platform])),
        "state": job.state,
        "stage": job.stage,
        "generation_phase": job.brief.get("active_generation", ""),
        "shared_render_from": job.brief.get("shared_render_from", ""),
        "task_id": job.task_id,
        "retry_count": len(job.brief.get("failed_tasks", [])),
        "saved_scenes": sum(h.get("stage") == "scene" for h in job.task_history),
        "error": job.error,
        "asset_id": job.output_asset_id,
        "post_id": job.post_id,
        "post_status": post_status,
        "can_delete_draft": can_delete,
        "completed_clips": sum(bool(s.get("output_asset_id")) for s in job.brief.get("video_segments", [])),
    }


def queue_contents(db, campaign_id=None):
    jobs = recent_media_jobs(db, campaign_id, include_review=False)
    post_query = queue_posts(
        Post.id,
        Post.campaign,
        Post.ad_only,
        Post.platform,
        Post.status,
        Post.remote_id,
        Post.published_at,
        Post.live_url,
        Post.error,
        Post.id.in_(possible_delivery_requests()).label("delivery_request"),
        campaign_id=campaign_id,
    )
    sections = {name: {"jobs": [], "posts": []} for name in ("review", "attention", "generation")}
    for job, status, can_delete in jobs:
        section = "attention" if job.state in ATTENTION_STATES or status in ATTENTION_STATES else "generation"
        sections[section]["jobs"].append((job, status, can_delete))
    post_updates = []
    for post in db.execute(post_query):
        section = (
            "review"
            if post.status == "awaiting_review"
            else "attention"
            if post.status in ATTENTION_STATES
            else "generation"
        )
        can_delete = post.status in UNPUBLISHED_STATES and not (
            delivery_reported(post) or post.delivery_request
        )
        sections[section]["posts"].append((post, can_delete))
        post_updates.append((post.id, post.status, post.campaign, post.platform, post.error, can_delete))
    waiting = 0
    if campaign_id:
        waiting = db.scalar(
            current_attempts(func.count(MediaJob.id)).where(
                campaign_attempts(campaign_id), Post.ad_only.is_(False), Post.status.in_(DELIVERY_STATES), unfinished()
            )
        )
    snapshot = [[job_progress(*row) for row in jobs], post_updates, waiting]
    return {
        "queue_sections": sections,
        "visible_ids": {job.id for job, _, _ in jobs},
        "queue_revision": hashlib.sha256(json.dumps(snapshot).encode()).hexdigest(),
        "waiting_delivery": waiting,
    }
