import math
from datetime import time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, update

from ..config import profiles
from ..db import now
from ..models import Account, Control, MediaJob, Post
from .delivery_privacy import requires_simulation
from .lifecycle import PostConflict, transition

COUNTED = {"scheduled", "publishing", "published", "awaiting_manual"}


def delivery_history(db, post):
    # Removing a published post does not undo the delivery for platform cadence limits.
    removed_after_delivery = (Post.status == "deleted") & Post.published_at.is_not(None)
    return db.scalars(select(Post).where(
        Post.id != post.id, Post.status.in_(COUNTED) | removed_after_delivery
    )).all()


def in_window(at, profile):
    local = at.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(profile.timezone))
    return any(
        time.fromisoformat(a) <= local.time().replace(tzinfo=None) < time.fromisoformat(b)
        for a, b in profile.windows
    )


def companion_posts(db, post):
    """A Tulia episode and a construction study may share a day, even if one was renamed."""
    if post.platform not in {"linkedin", "instagram", "facebook", "youtube"}:
        return set()
    series_id = MediaJob.brief["series_id"].as_string()
    series = db.scalar(select(series_id).where(MediaJob.post_id == post.id))
    companion = {"tulia-mini": "construction", "construction": "tulia-mini"}.get(series)
    if not companion:
        return set()
    return set(db.scalars(select(MediaJob.post_id).where(
        MediaJob.platform == post.platform, MediaJob.post_id.is_not(None), series_id == companion,
    )))


def permitted(at, post, others, profile, settings, respect_target=True, *, companions=()):
    others = [p for p in others if p.status in COUNTED or (p.status == "deleted" and p.published_at)]
    relevant = [
        p
        for p in others
        if p.platform == post.platform and p.account_id == post.account_id
    ]
    moments = [(p.published_at or p.scheduled_at) for p in relevant if p.published_at or p.scheduled_at]
    if not in_window(at, profile):
        return False
    if any(abs((at - t).total_seconds()) < profile.minimum_spacing_minutes * 60 for t in moments):
        return False
    # Check every affected trailing window, including reservations after this candidate.
    for end in [at] + [t for t in moments if at <= t < at + timedelta(hours=24)]:
        count = sum(end - timedelta(hours=24) < t <= end for t in moments)
        if count + 1 > profile.hard_cap:
            return False
    tz = ZoneInfo(profile.timezone)
    date = at.replace(tzinfo=timezone.utc).astimezone(tz).date()
    if respect_target:
        today = [p for p in relevant if (stamp := p.published_at or p.scheduled_at)
                 and stamp.replace(tzinfo=timezone.utc).astimezone(tz).date() == date]
        # Only the soft target admits this pair. All posts count toward spacing and hard caps.
        paired = companions and len(today) == 1 and today[0].id in companions
        if len(today) >= profile.target_per_day and not paired:
            return False
    if post.platform == "tiktok" and sum(p.status == "awaiting_manual" for p in relevant) >= 4:
        return False
    history = [p for p in relevant if at - timedelta(days=7) < (p.published_at or p.scheduled_at) <= at]
    promotions = sum(p.kind == "promotional" for p in history) + (post.kind == "promotional")
    if promotions > math.ceil((len(history) + 1) * profile.promotional_ratio):
        return False
    for previous in others:
        stamp = previous.published_at or previous.scheduled_at
        if (
            previous.campaign == post.campaign
            and previous.platform != post.platform
            and stamp
        ):
            if abs((at - stamp).total_seconds()) < settings.campaign_stagger_minutes * 60:
                return False
    return True


def schedule(db, settings, post, earliest=None):
    # Acquires a database write lock, serializing reservations in SQLite/PostgreSQL.
    db.execute(update(Control).where(Control.id == 1).values(revision=Control.revision + 1))
    db.refresh(post)
    if post.ad_only:
        raise ValueError("Paid creative is scheduled through its advertising flight.")
    control, account = db.get(Control, 1), db.get(Account, post.platform)
    if control.killed or account.paused:
        raise ValueError("Publishing is paused")
    if post.status != "approved":
        db.rollback()
        raise PostConflict("This post has already changed status. Refresh its page to see its schedule.")
    from .human_review import human_approval_current

    if not human_approval_current(db, post):
        transition(db, post, "awaiting_review", "Content changed; human review required")
        post.human_approved_digest = ""
        db.commit()
        raise PostConflict("Review and approve this media and caption before scheduling.")
    post.simulation_only = requires_simulation(db, post)
    post.dry_run = reservation_is_simulated(db, settings, post, account)
    post.account_id = account.external_id or "dry-" + post.platform
    profile = profiles(settings)[post.platform]
    candidate = max(earliest or now(), now()).replace(second=0, microsecond=0) + timedelta(minutes=1)
    others = delivery_history(db, post)
    companions = companion_posts(db, post)
    for _ in range(60 * 24 * 31):
        if permitted(candidate, post, others, profile, settings, companions=companions):
            post.scheduled_at = candidate
            transition(db, post, "scheduled", f"Reserved {candidate.isoformat()} UTC; dry_run={post.dry_run}")
            db.commit()
            return candidate
        candidate += timedelta(minutes=1)
    db.rollback()
    raise ValueError("No slot available within 31 days: caps, spacing, pending TikTok inbox, or content mix")


def reservation_is_simulated(db, settings, post, account):
    if post.simulation_only:
        return True
    from ..adapters import adapter
    from .reposts import sources
    from .retries import original_post

    selected = adapter(settings, db, post)
    original = original_post(db, post) or next(iter(sources(db, post)), None)
    if original and not original.dry_run and (original.account_id != account.external_id or selected.dry):
        raise ValueError("Retry requires the original live account with live posting enabled")
    return original.dry_run if original else selected.dry
