from contextlib import contextmanager
from pathlib import Path

import portalocker
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler
from sqlalchemy import case, func, select, text

from .automation import can_automate
from .config import get_settings
from .connections import import_meta_from_env, refresh_all
from .db import make_engine, now, sessions
from .models import MediaJob, Post, PostRepost, PostRetry
from .monitoring import alert, deliver_alerts, event, setup_logging
from .publishing.lifecycle import PostConflict
from .publishing.pipeline import bootstrap, generate, publish_due
from .storage import watch_folder


def unavailable_campaign_posts(db, settings, active):
    """Keep live campaign drafts pending if a connection was lost during rendering."""
    from .campaigns import platform_ready

    pending = db.execute(
        select(Post.id, Post.platform).join(MediaJob, MediaJob.post_id == Post.id).where(
            Post.status.in_(active), Post.ad_only.is_(False), Post.simulation_only.is_(False),
            MediaJob.campaign_id.is_not(None), MediaJob.brief["execution_mode"].as_string() == "live",
        )
    ).all()
    unavailable = {p for p in {row.platform for row in pending} if not platform_ready(db, settings, p)}
    return [row.id for row in pending if row.platform in unavailable]


def advance_queue(db, settings):
    from .models import Account
    from .publishing.gate import run_gate
    from .publishing.scheduler import schedule

    if not can_automate(db, settings, requested=True):
        return
    active = ["draft", "generated", "approved"]
    requested = set(db.scalars(
        select(MediaJob.post_id).join(Post, Post.id == MediaJob.post_id).where(
            MediaJob.state == "complete", MediaJob.brief["workflow"].as_string() == "immediate",
            Post.status.in_(active),
        )
    ))
    retries = set(db.scalars(select(PostRetry.retry_post_id).join(Post, Post.id == PostRetry.retry_post_id).where(
        Post.status.in_(active),
    )))
    requested.update(retries)
    requested.update(db.scalars(select(PostRepost.repost_post_id).join(Post, Post.id == PostRepost.repost_post_id).where(Post.status.in_(active))))
    # Studio ad drafts get captions and checks here. The optimizer owns their delivery.
    studio_draft = (
        Post.style_tags["studio_ad"].as_boolean().is_(True)
        & Post.style_tags["automatic_promotion"].as_string().is_(None)
        & Post.status.in_(["draft", "generated"])
    )
    has_media_job = select(MediaJob.id).where(MediaJob.post_id == Post.id).exists()
    requested.update(db.scalars(select(Post.id).where(studio_draft, ~has_media_job)))
    # Paused accounts must not fill the entire tick limit ahead of active destinations.
    query = select(Post).join(Account, Account.platform == Post.platform).where(
        Account.paused.is_(False), Post.status.in_(active), Post.ad_only.is_(False) | studio_draft,
    )
    if not can_automate(db, settings):
        query = query.where(Post.id.in_(requested))
    if unavailable := unavailable_campaign_posts(db, settings, active):
        query = query.where(Post.id.not_in(unavailable))
    posts = db.scalars(query.order_by(case((Post.id.in_(requested), 0), else_=1), Post.created_at).limit(10)).all()
    for post in posts:
        explicit = post.id in requested
        if not can_automate(db, settings, requested=explicit):
            continue
        if db.get(Account, post.platform).paused:
            continue
        try:
            if post.status == "draft":
                generate(db, settings, post)
            if post.status == "generated" and can_automate(db, settings, requested=explicit):
                run_gate(db, settings, post, **({"live": not post.dry_run} if post.id in retries else {}))
            if post.status == "approved" and not post.ad_only and can_automate(db, settings, requested=explicit):
                schedule(db, settings, post)
        except PostConflict:
            db.rollback()  # The admin or another transaction is already handling this post.
        except ValueError:
            db.rollback()  # Capacity/config errors leave the approved post available.
            alert(
                db,
                "scheduling",
                f"No eligible schedule for post {post.id}; inspect caps, mix and configuration",
                f"schedule:{post.id}:{now().date()}",
            )
            db.commit()


@contextmanager
def worker_lock(engine):
    if engine.dialect.name == "postgresql":
        with engine.connect() as connection:
            if not connection.scalar(text("SELECT pg_try_advisory_lock(805148229)")):
                raise RuntimeError("Another publishing worker is active")
            try:
                yield
            finally:
                connection.execute(text("SELECT pg_advisory_unlock(805148229)"))
    else:
        Path("data").mkdir(exist_ok=True)
        with portalocker.Lock("data/worker.lock", timeout=0):
            yield


def tick(factory, settings):
    with factory() as db:
        refresh_all(db, settings)
        watch_folder(db, settings)
        from .studio.media_studio import activate_planned_jobs, process_jobs, replenish_campaigns

        activate_planned_jobs(db, settings)
        replenish_campaigns(db, settings)
        process_jobs(db, settings)
        from .ads.optimization.experiments import finish_generated_variants

        finish_generated_variants(db, settings)
        advance_queue(db, settings)
        from .ads.optimization.autopilot import review_queue

        # Reviews and caption requests administrators have let Studio make without a person.
        try:
            review_queue(db, settings)
        except Exception as exc:
            db.rollback()  # Publishing below must not wait on a review that could not be made.
            event("automation_review_failed", error=type(exc).__name__)
        publish_due(db, settings)
        held = db.scalar(select(func.count()).select_from(Post).where(Post.status == "held"))
        if held >= settings.held_alert_threshold:
            alert(db, "held_buildup", f"{held} posts are held for correction", "held:" + str(now().date()))
            db.commit()
        if settings.analytics_enabled:
            from .reporting.analytics import collect

            collect(db, settings)
        deliver_alerts(db, settings)


def make_scheduler(factory, settings):
    # max_instances=1 applies to each job, not to the worker. Share one executor across
    # importing, library decoding and rendering to prevent overlapping memory spikes.
    scheduler = BlockingScheduler(timezone="UTC", executors={
        "default": ThreadPoolExecutor(max_workers=2),
        "media": ThreadPoolExecutor(max_workers=1),
    })
    from .ads.jobs import poll_reports
    from .ads.jobs import tick as ads_tick
    from .assets.drive_import import tick as drive_tick
    from .assets.media_search import describe_library
    from .publishing.availability import tick as availability_tick
    from .reporting.usage import tick as usage_tick

    for job in (tick, drive_tick, describe_library):
        scheduler.add_job(
            job, "interval", seconds=settings.worker_interval_seconds,
            args=[factory, settings], max_instances=1, coalesce=True, next_run_time=now(),
            executor="media", misfire_grace_time=None,
        )
    for job in (availability_tick, usage_tick):
        scheduler.add_job(
            job, "interval", seconds=settings.worker_interval_seconds,
            args=[factory, settings], max_instances=1, coalesce=True, next_run_time=now(),
        )
    if settings.convention_daily_scan:
        from .events.conventions import scan_job

        scheduler.add_job(scan_job, "interval", hours=24, args=[factory, settings], next_run_time=now(),
                          max_instances=1, coalesce=True, misfire_grace_time=3600)
    if settings.ads_enabled:
        scheduler.add_job(poll_reports, "interval", minutes=5, args=[factory, settings], max_instances=1, coalesce=True)
        from .ads.optimization.autopilot import tick as autopilot_tick

        # Experiment steps administrators have switched on. It places and starts ads, so it shares the media lane.
        scheduler.add_job(autopilot_tick, "interval", minutes=5, args=[factory, settings],
                          max_instances=1, coalesce=True, executor="media", misfire_grace_time=None)
        scheduler.add_job(ads_tick, "cron", hour=7, minute=15, args=[factory, settings],
                          max_instances=1, coalesce=True, misfire_grace_time=86400)
    if settings.post_promotions_enabled or settings.meta_promotions_enabled:
        from .ads.promotions.automatic import tick as promotion_tick

        scheduler.add_job(promotion_tick, "interval", minutes=5, args=[factory, settings],
                          max_instances=1, coalesce=True, next_run_time=now(), executor="media", misfire_grace_time=None)
    return scheduler


def run():
    settings = get_settings()
    setup_logging()
    engine = make_engine(settings.database_dsn)
    factory = sessions(engine)
    with worker_lock(engine):
        with factory() as db:
            bootstrap(db)
            import_meta_from_env(db, settings)
        scheduler = make_scheduler(factory, settings)
        event("worker_started", interval=settings.worker_interval_seconds)
        try:
            scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            scheduler.shutdown(wait=True)
