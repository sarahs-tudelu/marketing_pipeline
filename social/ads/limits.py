"""End a short flight at its time or spend limit, independently of the weekly core budget cycle."""

from datetime import timedelta

from sqlalchemy import func, select

from ..models import Account, Control
from ..monitoring import alert
from .data import audit, locked_policy
from .models import AdAudit, AdDay, AdEvent, AdExperiment


def stop_reason(db, line, today):
    if line.deleted_at is not None:
        return ""
    if line.pool == "event":
        event = db.get(AdEvent, line.event_id)
        if not event or event.status != "confirmed" or today > event.ends:
            return "Event closed, cancelled or awaiting verification."
        if today < event.starts - timedelta(days=3):
            return "The event flight has not started."
    if line.pool == "test":
        for e in db.scalars(select(AdExperiment).order_by(AdExperiment.starts.desc())):
            if line.id not in (e.arms.get("control_line"), e.arms.get("variant_line")):
                continue
            if e.status != "running" or today >= e.starts + timedelta(days=14):
                return "The matched experiment has ended."
            spend = (
                db.scalar(
                    select(func.sum(AdDay.spend)).where(AdDay.line_id == line.id, AdDay.day >= e.starts)
                )
                or 0
            )
            if spend >= e.cap_cents // 2:
                return "The arm has reached its testing reserve."
            break
    return ""


def enforce(db, settings, line, provider, today):
    state = locked_policy(db)
    db.refresh(line)
    reason = stop_reason(db, line, today)
    if not reason:
        return
    alert(
        db,
        "ad_flight_limit",
        f"{line.platform} line {line.report_id}: {reason}",
        f"flight-limit:{line.id}:{today}",
    )
    if not (
        settings.ads_enabled
        and settings.ads_writes_enabled
        and state.mode in {"decreases", "managed"}
        and state.started
        and today >= state.started + timedelta(days=14)
    ) or (state.killed or db.get(Control, 1).killed or db.get(Account, line.platform).paused):
        return
    last = db.scalar(
        select(AdAudit)
        .where(
            AdAudit.subject == line.id, AdAudit.action.in_(["flight_pause_claim", "flight_pause_verified"])
        )
        .order_by(AdAudit.id.desc())
        .limit(1)
    )
    before = provider.budget(line)
    if before == 0:
        line.active = False
        if last and last.action == "flight_pause_claim":
            audit(
                db, "worker", "flight_pause_verified", line.id, {"before": last.details["before"], "after": 0}
            )
        return
    if last and last.action == "flight_pause_claim":
        return
    audit(db, "worker", "flight_pause_claim", line.id, {"reason": reason, "before": before})
    db.commit()
    state = locked_policy(db)
    db.refresh(line)
    if (
        not stop_reason(db, line, today)
        or state.killed
        or state.mode == "recommend"
        or db.get(Control, 1).killed
    ):
        return
    provider.set_budget(line, 0)
    observed = provider.budget(line)
    if observed != 0:
        raise ValueError("Provider has not confirmed the flight pause.")
    line.active = False
    audit(db, "worker", "flight_pause_verified", line.id, {"before": before, "after": observed})
    db.commit()
