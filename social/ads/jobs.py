"""Run daily restatements and a single weekly allocation in the existing worker."""

from datetime import date, timedelta

import httpx
from sqlalchemy import select

from ..db import now
from ..monitoring import alert
from . import crm, limits, targeting
from .data import audit, locked_policy, policy, replace_days, reported_days
from .events import discover, official_calendar
from .models import AdAudit, AdCreative, AdDecision, AdExperiment, AdLine
from .optimization import research
from .optimization.allocation import agent_selected, apply_budget, monday, plan_week
from .optimization.trends import trends
from .platforms import PAID_ONLY
from .promotions import creative, linkedin
from .providers import AdsAPI
from .reporting import ad_results
from .reporting.report_providers import ExpiredReport


def queue_report(db, line, start, end):
    locked_policy(db)
    db.refresh(line)
    if line.deleted_at is not None:
        return
    pending = line.pending_report or {"start": str(start), "target": str(end)}
    line.pending_report = pending | {"target": max(pending["target"], str(end))}
    db.commit()  # Retain the window even if the advertiser cannot prepare yesterday's report yet.


def advance_report(db, api, line):
    """Submit or poll one window. A missing download never certifies zero spend."""
    locked_policy(db)
    db.refresh(line)
    pending = line.pending_report
    if not pending:
        return False
    start, end = date.fromisoformat(pending["start"]), date.fromisoformat(pending["target"])
    last = min(end, start + timedelta(days=30))
    if pending.get("id"):
        last = date.fromisoformat(pending["last"])
        expires = timedelta(hours=23) if line.network == "microsoft" else timedelta(days=3)
        if now() - line.report_started_at < expires:
            try:
                rows = api.fetch_report(pending["id"])
            except ExpiredReport:
                line.pending_report = {"start": str(start), "target": str(end)}
                db.commit()
                raise
            if rows is None:
                db.commit()
                return False
            replace_days(db, line, start, last, rows)
            line.pending_report = (
                None if last == end else {"start": str(last + timedelta(days=1)), "target": str(end)}
            )
            db.commit()
            return last == end
    report_id = api.submit_report(start, last)
    if not report_id:
        raise ValueError("The advertiser did not return a report request ID.")
    line.pending_report = {"start": str(start), "last": str(last), "target": str(end), "id": report_id}
    line.report_started_at = now()
    db.commit()
    return False


def sync_line(db, settings, line, client, today):
    started = now()
    db.refresh(line)
    if line.deleted_at is not None:
        return
    end = today - timedelta(days=1)
    # Fill missed days after an outage and restate the most recent seven completed days.
    earliest = min(today.replace(day=1), today - timedelta(days=28 + policy(db).lag_days))
    api = AdsAPI(db, settings, line, client)
    restate_from = today - timedelta(days=7)
    covered = {
        day for day, deleted_at in db.execute(reported_days(line, earliest, end).add_columns(AdLine.deleted_at))
        if deleted_at is not None or day < restate_from
    }
    start = earliest
    while start in covered:
        start += timedelta(days=1)
    if line.network == "microsoft" and start <= end:
        queue_report(db, line, start, end)
        advance_report(db, api, line)
        return
    windows = []
    while start <= end:
        last = min(end, start + timedelta(days=6))
        windows.append((start, last, api.report(start, last)))
        start = last + timedelta(days=1)
    # Video budgets are managed in Google Ads. Include the latest native commitment in portfolio pacing.
    video_budget = api.budget(line) if line.platform == "youtube" else None
    locked_policy(db)
    db.refresh(line)
    if line.deleted_at is not None or (line.report_started_at and line.report_started_at > started):
        db.rollback()
        return
    for start, last, rows in windows:
        replace_days(db, line, start, last, rows)
    if not windows:
        line.through = max(line.through or end, end)
    if video_budget is not None:
        line.daily_cents, line.active = video_budget, bool(video_budget)
    line.report_started_at = started
    db.commit()


def attempt_with_alerts(db, today, errors):

    def attempt(label, fn):
        try:
            result = fn()
            db.commit()
            return result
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

    return attempt


def run_daily(db, settings, client, today):
    errors = []
    attempt = attempt_with_alerts(db, today, errors)
    attempt("LinkedIn ads authorization", lambda: linkedin.refresh(db, settings, client))
    registered = select(AdLine).where(AdLine.deleted_at.is_(None))
    for line in db.scalars(registered.order_by(AdLine.id)).all():
        attempt("metrics " + line.id, lambda: sync_line(db, settings, line, client, today))
    # Per-ad results cover whole ad accounts, including ads made outside the registered lines.
    for (network, account), lines in ad_results.accounts(db).items():
        attempt(f"ad results {network} {account}",
                lambda: ad_results.sync_account(db, settings, lines, client, today))
    # What each registered line targets, and the audiences its ad account holds.
    for (network, account), lines in targeting.accounts(db).items():
        attempt(f"targeting {network} {account}", lambda: targeting.sync_account(db, settings, lines, client))
    # Studio's own ads on the ads-only platforms are also read while an unanswered request is unsettled.
    unsettled = AdCreative.status.in_(["sending", "uncertain"]) & AdLine.platform.in_(list(PAID_ONLY))
    for row in db.scalars(select(AdCreative).join(AdLine).where(
            AdLine.deleted_at.is_(None), (AdCreative.remote_id != "") | unsettled)).all():

        def observe():
            line = db.get(AdLine, row.line_id)
            creative.observe_delivery(db, row, AdsAPI(db, settings, line, client))

        attempt("creative " + row.id, observe)
    if settings.ads_crm_feed_url:
        attempt("CRM", lambda: crm.sync_feed(db, settings, client))
    from .optimization import winners
    from .optimization.experiments import conclude
    from .switches import ACTOR, on

    for split in db.scalars(select(AdExperiment).where(AdExperiment.status == "running")).all():
        try:
            conclude(db, split, today)
            db.commit()
        except ValueError:
            db.rollback()  # The split has not accumulated a complete stopping window.
            continue
        if split.status == "winner" and on(db, "agent_promote"):
            # Before the limits below pause the winning test line, so it carries on as a core line.
            try:
                winners.promote(db, settings, client, split, ACTOR, today)
            except ValueError:
                db.rollback()  # The experiment step says why, and Studio tries again later.
    if settings.ads_predicthq_token.get_secret_value():
        attempt("events", lambda: discover(db, settings, client, today))
    if settings.ads_official_sources != "{}" and settings.ai_mode == "live":
        attempt("official events", lambda: official_calendar(db, settings, client, today))
    for line in db.scalars(registered.where(AdLine.pool.in_(["event", "test"]))).all():
        if limits.stop_reason(db, line, today):
            attempt(
                "flight limit " + line.id,
                lambda: limits.enforce(db, settings, line, AdsAPI(db, settings, line, client), today),
            )
    attempt("trends", lambda: trends(db, settings, client, today))
    if settings.convention_daily_scan:
        from social.events.conventions import refresh_schedules

        attempt("convention calendars", lambda: refresh_schedules(db, settings, client))
    weekly_cycle(db, settings, client, today, attempt)
    audit(db, "worker", "daily", str(today), {"errors": errors})
    db.commit()
    return errors


def weekly_cycle(db, settings, client, today, attempt):
    report = plan_week(db, today)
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


def poll_reports(factory, settings):
    with factory() as db, httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as client:
        today = now().date()
        attempt = attempt_with_alerts(db, today, [])
        query = select(AdLine).where(AdLine.pending_report.is_not(None))
        finished = False
        for line in db.scalars(query).all():

            def poll():
                api = AdsAPI(db, settings, line, client)
                return advance_report(db, api, line)

            if attempt("metrics " + line.id, poll):
                finished = True
        if finished and not db.scalar(query.where(AdLine.active.is_(True), AdLine.pool == "core").limit(1)):
            weekly_cycle(db, settings, client, today, attempt)
            db.commit()


def tick(factory, settings):
    if not settings.ads_enabled:
        return
    with factory() as db, httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as client:
        run_daily(db, settings, client, now().date())
