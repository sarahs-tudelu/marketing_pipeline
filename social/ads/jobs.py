"""Run daily restatements and a single weekly allocation in the existing worker."""

from datetime import timedelta

import httpx
from sqlalchemy import select

from ..db import now
from ..monitoring import alert
from . import creative, crm, limits, linkedin, research
from .allocation import agent_selected, apply_budget, monday, plan_week
from .data import audit, locked_policy, policy, replace_days
from .events import discover, official_calendar
from .models import AdAudit, AdCreative, AdDay, AdDecision, AdExperiment, AdLine
from .providers import AdsAPI


def sync_line(db, settings, line, client, today):
    started = now()
    api = AdsAPI(db, settings, line, client)
    end = today - timedelta(days=1)
    # Also fill missed days after an outage. Each platform receives at most seven days per query.
    earliest = min(today.replace(day=1), today - timedelta(days=28 + policy(db).lag_days))
    known = set(
        db.scalars(select(AdDay.day).where(AdDay.line_id == line.id, AdDay.day.between(earliest, end)))
    )
    start = earliest
    while start < today - timedelta(days=7) and start in known:
        start += timedelta(days=1)
    windows = []
    while start <= end:
        last = min(end, start + timedelta(days=6))
        windows.append((start, last, api.report(start, last)))
        start = last + timedelta(days=1)
    locked_policy(db)
    db.refresh(line)
    if line.report_started_at and line.report_started_at > started:
        db.rollback()
        return
    for start, last, rows in windows:
        replace_days(db, line, start, last, rows)
    line.report_started_at = started
    db.commit()


def run_daily(db, settings, client, today):
    errors = []

    def attempt(label, fn):
        try:
            fn()
            db.commit()
        except Exception as exc:
            db.rollback()
            errors.append(label)
            alert(
                db,
                "ads_sync",
                f"Ads {label} failed ({type(exc).__name__}). Check credentials and provider access.",
                f"ads:{label}:{today}",
            )
            db.commit()

    attempt("LinkedIn ads authorization", lambda: linkedin.refresh(db, settings, client))
    for line in db.scalars(select(AdLine).order_by(AdLine.id)).all():
        attempt("metrics " + line.id, lambda: sync_line(db, settings, line, client, today))
    for row in db.scalars(select(AdCreative).where(AdCreative.remote_id != "")).all():

        def observe():
            line = db.get(AdLine, row.line_id)
            creative.observe_delivery(db, row, AdsAPI(db, settings, line, client))

        attempt("creative " + row.id, observe)
    if settings.ads_crm_feed_url:
        attempt("CRM", lambda: crm.sync_feed(db, settings, client))
    from .experiments import conclude

    for split in db.scalars(select(AdExperiment).where(AdExperiment.status == "running")).all():
        try:
            conclude(db, split, today)
            db.commit()
        except ValueError:
            db.rollback()  # The split has not accumulated a complete stopping window.
    if settings.ads_predicthq_token.get_secret_value():
        attempt("events", lambda: discover(db, settings, client, today))
    if settings.ads_official_sources != "{}" and settings.ai_mode == "live":
        attempt("official events", lambda: official_calendar(db, settings, client, today))
    for line in db.scalars(select(AdLine).where(AdLine.pool.in_(["event", "test"]))).all():
        if limits.stop_reason(db, line, today):
            attempt(
                "flight limit " + line.id,
                lambda: limits.enforce(db, settings, line, AdsAPI(db, settings, line, client), today),
            )
    attempt("trends", lambda: research.trends(db, settings, client, today))
    if settings.convention_daily_scan:
        from ..conventions import refresh_schedules

        attempt("convention calendars", lambda: refresh_schedules(db, settings, client))
    report = plan_week(db, today, target_cents=settings.ads_target_cpa_cents)
    db.commit()
    live_agent = settings.ads_agent_enabled and settings.ai_mode == "live"
    if (
        not report.data.get("allocation_review")
        or (live_agent and report.data["allocation_review"]["review_mode"] != "agent")
        or (
            report.data["ready"]
            and not db.scalar(
                select(AdAudit.id).where(
                    AdAudit.action == "weekly_report", AdAudit.subject == str(monday(today))
                )
            )
        )
    ):

        def weekly():
            research.weekly_agent(db, settings, client, today)
            if report.data["ready"]:
                audit(db, "worker", "weekly_report", str(monday(today)))

        attempt("weekly report", weekly)
    if settings.ads_writes_enabled and policy(db).mode != "recommend":
        decisions = db.scalars(
            select(AdDecision)
            .where(AdDecision.week == monday(today), AdDecision.status == "pending")
            .order_by((AdDecision.after - AdDecision.before))
        ).all()
        for d in decisions:
            state = policy(db)
            if d.after == 0 or (settings.ads_agent_enabled and (not live_agent or not agent_selected(db, d))):
                continue
            if d.after > d.before and (
                state.mode != "managed" or (d.after - d.before) * 7 > state.approval_cents
            ):
                continue
            line = db.get(AdLine, d.line_id)
            attempt(
                "budget " + d.id,
                lambda: apply_budget(db, settings, d, AdsAPI(db, settings, line, client), today, "worker"),
            )
    audit(db, "worker", "daily", str(today), {"errors": errors})
    db.commit()
    return errors


def tick(factory, settings):
    if not settings.ads_enabled:
        return
    with factory() as db, httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as client:
        run_daily(db, settings, client, now().date())
