"""Weekly proposals are reproducible. Only this module can authorize budget mutations."""

import calendar
import random
from collections import Counter
from datetime import timedelta
from statistics import mean, pstdev

from sqlalchemy import func, select

from social.db import now
from social.models import Account, Control

from ..data import audit, locked_policy, reported_days, require_registered
from ..models import AdAudit, AdDay, AdDecision, AdExperiment, AdLead, AdLine, AdReport
from ..reporting.insights import delivery, delivery_columns

POSTERIOR_DRAWS = 10_000


def monday(day):
    return day - timedelta(days=day.weekday())


def totals(db, line, start, end):
    """A line's results over the days given. Website clicks are None where the platform didn't report them;
    `website_spend` and `website_impressions` cover only the days that did."""
    *values, saves, shares = db.execute(
        select(*delivery_columns(AdDay), func.sum(AdDay.saves), func.sum(AdDay.shares))
        .where(AdDay.line_id == line.id, AdDay.day.between(start, end))
    ).one()
    leads = db.scalar(
        select(func.count())
        .select_from(AdLead)
        .where(AdLead.line_id == line.id, AdLead.qualified.is_(True), AdLead.day.between(start, end))
    )
    return delivery(values) | dict(saves=saves or 0, shares=shares or 0, leads=leads)


def website_click_rate(stats, least=100):
    """Website clicks ÷ the impressions on days that reported them, once there are enough impressions."""
    if stats.get("website_clicks") is None or stats.get("website_impressions", 0) < least:
        return None
    return stats["website_clicks"] / stats["website_impressions"]


def click_through_rate(stats, least=100):
    return stats["clicks"] / stats["impressions"] if stats["impressions"] >= least else None


def reserved_tests(db, first, end):
    return (
        db.scalar(
            select(func.sum(AdExperiment.cap_cents)).where(
                AdExperiment.starts >= first - timedelta(days=13), AdExperiment.starts < end
            )
        )
        or 0
    )


def daily_pool(db, policy, today, pool="core"):
    days = calendar.monthrange(today.year, today.month)[1]
    if pool == "event":
        limit = policy.event_cents
    else:
        reserve = policy.monthly_cents * policy.reserve_percent // 100
        first = today.replace(day=1)
        reserve = max(reserve, reserved_tests(db, first, first + timedelta(days=days)))
        limit = reserve if pool == "test" else policy.monthly_cents - reserve
    spent = (
        db.scalar(
            select(func.sum(AdDay.spend))
            .join(AdLine)
            .where(AdLine.pool == pool, AdDay.day.between(today.replace(day=1), today - timedelta(days=1)))
        )
        or 0
    )
    remaining = days - today.day + 1
    pace = min(limit // days, (limit - spent) // remaining)
    if pool in {"core", "test"}:
        other = "test" if pool == "core" else "core"
        other_spent = (
            db.scalar(
                select(func.sum(AdDay.spend))
                .join(AdLine)
                .where(
                    AdLine.pool == other, AdDay.day.between(today.replace(day=1), today - timedelta(days=1))
                )
            )
            or 0
        )
        other_daily = (
            db.scalar(
                select(func.sum(AdLine.daily_cents)).where(AdLine.active.is_(True), AdLine.pool == other)
            )
            or 0
        )
        pace = min(pace, (policy.monthly_cents - spent - other_spent) // remaining - other_daily)
    return max(0, pace)


def fresh(db, lines, state, today):
    end = today - timedelta(days=1)
    if not state.crm_through or state.crm_through < end:
        return False
    start = min(today.replace(day=1), today - timedelta(days=state.lag_days + 28))
    return all(
        not line.pending_report
        and line.through
        and line.through >= end
        and len(set(db.scalars(reported_days(line, start, end)))) == (end - start).days + 1
        for line in lines
    )


def anomalies(db, line, day):
    recent = totals(db, line, day - timedelta(days=7), day - timedelta(days=1))
    prev = totals(db, line, day - timedelta(days=14), day - timedelta(days=8))
    flags = []
    if prev["conversions"] and recent["spend"] and not recent["conversions"]:
        flags.append("Platform conversions fell to zero. Check tracking.")
    if prev["spend"] and recent["spend"] > 1.5 * prev["spend"]:
        flags.append("Weekly cost rose by more than 50%.")
    # Website clicks measure how well the ads do. A platform that doesn't report them falls back to all clicks.
    label, now_rate, before = "Website click rate", website_click_rate(recent), website_click_rate(prev)
    if now_rate is None or before is None:
        label, now_rate, before = "Click-through rate", click_through_rate(recent), click_through_rate(prev)
    if now_rate is not None and before is not None and now_rate < 0.7 * before:
        flags.append(f"{label} fell by over 30%. Review replacement creative.")
    return flags


def tracking_flags(db, lines, today):
    """Compare completed daily provider observations within the same network."""
    ids = [line.id for line in lines]
    rows = db.execute(
        select(AdLine.network, AdDay.day, func.sum(AdDay.clicks), func.sum(AdDay.conversions))
        .join(AdDay, AdDay.line_id == AdLine.id)
        .where(AdLine.id.in_(ids), AdDay.day.between(today - timedelta(days=29), today - timedelta(days=1)))
        .group_by(AdLine.network, AdDay.day)
        .order_by(AdDay.day)
    ).all()
    groups = {}
    for network, day, clicks, conv in rows:
        groups.setdefault(network, []).append((day, clicks, conv))
    flags = {}
    for network, observations in groups.items():
        day, clicks, conv = observations[-1]
        if day != today - timedelta(days=1) or len(observations) < 8:
            continue
        prior = observations[-8:-1]
        if sum(n for _, _, n in prior) < 10:
            continue
        rates = [n / c for _, c, n in observations[:-1] if c]
        if (
            conv < 0.5 * mean(n for _, _, n in prior)
            and clicks
            and clicks >= 0.9 * mean(c for _, c, _ in prior)
        ):
            flags[network] = "Reported conversions dropped over 50% while clicks held steady."
        elif (
            clicks
            and len(rates) >= 7
            and pstdev(rates) > 0
            and abs(conv / clicks - mean(rates)) > 3 * pstdev(rates)
        ):
            flags[network] = "Reported conversion rate moved more than three standard deviations."
    return flags


def posterior(stats, week, target_cents):
    spend = sum(s["spend"] for s in stats.values())
    leads = sum(s["leads"] for s in stats.values())
    if not leads or not spend:
        return {
            k: {
                "win_share": 0,
                "posterior_cpa_median_cents": None,
                "cpa_80pct_interval_cents": None,
                "p_beats_target": None,
            }
            for k in stats
        }
    # A five-conversion prior at the mature account rate. Spend is measured in $100 units.
    alpha = 5
    exposure = alpha * spend / (10000 * leads)
    rng = random.Random(week.isoformat())
    samples = {key: [] for key in stats}
    wins = Counter()
    for _ in range(POSTERIOR_DRAWS):
        rates = {
            k: rng.gammavariate(alpha + s["leads"], 1 / (exposure + s["spend"] / 10000))
            for k, s in stats.items()
        }
        wins[max(rates, key=rates.get)] += 1
        for k, rate in rates.items():
            samples[k].append(rate)
    result = {}
    for k, rates in samples.items():
        rates.sort()

        def cpa(p):
            rate = rates[int(p * len(rates))]
            return round(10000 / rate, 2) if rate > 0 else None  # USD cents per qualified lead.

        result[k] = {
            "win_share": wins[k] / POSTERIOR_DRAWS,
            "posterior_cpa_median_cents": cpa(0.5),
            "cpa_80pct_interval_cents": [cpa(0.9), cpa(0.1)],
            "p_beats_target": sum(r * target_cents > 10000 for r in rates) / len(rates)
            if target_cents
            else None,
        }
    return result


def recently_edited(db):
    return set(
        db.scalars(
            select(AdDecision.line_id)
            .join(AdAudit, AdAudit.subject == AdDecision.id)
            .where(
                AdAudit.action == "readback",
                AdDecision.status == "applied",
                AdAudit.when >= now() - timedelta(hours=48),
            )
        )
    )


def marginal_cost(db, line, mature_end):
    edit = db.execute(
        select(AdAudit.when, AdDecision.before, AdDecision.after)
        .join(AdDecision, AdAudit.subject == AdDecision.id)
        .where(AdDecision.line_id == line.id, AdDecision.status == "applied", AdAudit.action == "readback")
        .order_by(AdAudit.when.desc())
        .limit(1)
    ).first()
    if not edit or edit.after <= edit.before:
        return None
    day = edit.when.date()
    if day + timedelta(days=7) > mature_end or day < mature_end - timedelta(days=21):
        return None
    start, end = day - timedelta(days=7), day + timedelta(days=7)
    count = db.scalar(
        select(func.count()).select_from(AdDay).where(AdDay.line_id == line.id, AdDay.day.between(start, end))
    )
    if count != 15:
        return None
    before = totals(db, line, start, day - timedelta(days=1))
    after = totals(db, line, day + timedelta(days=1), end)
    spend, leads = after["spend"] - before["spend"], after["leads"] - before["leads"]
    return {
        "edit_date": str(day),
        "spend_delta_cents": spend,
        "qualified_lead_delta": leads,
        "marginal_cpa_cents": round(spend / leads, 2) if spend > 0 and leads > 0 else None,
    }


def plan_week(db, today):
    state = locked_policy(db)
    target_cents = state.target_cpa_cents or None
    week = monday(today)
    existing = db.get(AdReport, week, populate_existing=True)
    if existing and existing.data.get("ready"):
        if "target_cpa_cents" not in existing.data or existing.data["target_cpa_cents"] != target_cents:
            estimates = posterior(existing.data["stats"], week, target_cents)
            for decision in db.scalars(
                select(AdDecision).where(AdDecision.week == week, AdDecision.status.in_(["pending", "hold"]))
            ):
                if decision.line_id in estimates:
                    decision.reason = decision.reason | estimates[decision.line_id]
            existing.data = existing.data | {
                "target_cpa_cents": target_cents,
                "reviewed_decisions": {},
                "allocation_review": None,
                "review_run_id": None,
            }
            existing.narrative = ""
        return existing
    lines = list(
        db.scalars(select(AdLine).where(AdLine.pool == "core", AdLine.active.is_(True)).order_by(AdLine.id))
    )
    cap = daily_pool(db, state, today)
    end = today - timedelta(days=state.lag_days + 1)
    stats = {line.id: totals(db, line, end - timedelta(days=27), end) for line in lines}
    all_leads = sum(row["leads"] for row in stats.values())
    ready = bool(lines and cap and fresh(db, lines, state, today))
    flags = {line.id: anomalies(db, line, today) for line in lines}
    frozen = tracking_flags(db, lines, today)
    report = {
        "ready": ready,
        "daily_pool_cents": cap,
        "stats": stats,
        "flags": flags,
        "frozen_networks": frozen,
        "target_cpa_cents": target_cents,
        "as_of": str(today),
        "spare_daily_cents": cap,
    }
    if ready:
        estimates = posterior(stats, week, target_cents)
        cooling = recently_edited(db)
        budgets, ceilings = {}, {}
        shares = Counter()
        for line in lines:
            current = line.daily_cents
            marginal = marginal_cost(db, line, end)
            estimates[line.id]["last_increase_comparison"] = marginal
            costs_too_much = bool(
                target_cents
                and marginal
                and marginal["marginal_cpa_cents"]
                and marginal["marginal_cpa_cents"] > 1.2 * target_cents
            )
            locked = (
                line.platform == "youtube"
                or stats[line.id]["spend"] < 25000
                or not all_leads
                or line.network in frozen
                or line.id in cooling
                or costs_too_much
            )
            floor = current if locked else max(state.daily_floor, (current * 80 + 99) // 100)
            ceilings[line.id] = current if locked else current * 120 // 100
            budgets[line.id] = floor
            shares[line.network] += floor
        platform_cap = cap * state.platform_percent // 100
        if (
            sum(budgets.values()) > cap
            or any(v > platform_cap for v in shares.values())
            or any(budgets[k] > ceilings[k] for k in budgets)
        ):
            report.update(
                ready=False,
                issue="Existing budgets and floors exceed the guarded allocation. Review platform limits.",
            )
        else:
            remaining = cap - sum(budgets.values())
            for line in sorted(lines, key=lambda x: -estimates[x.id]["win_share"]):
                target = min(ceilings[line.id], int(cap * estimates[line.id]["win_share"]))
                add = max(0, min(remaining, target - budgets[line.id], platform_cap - shares[line.network]))
                budgets[line.id] += add
                shares[line.network] += add
                remaining -= add
            for line in lines:
                reason = stats[line.id] | estimates[line.id] | {"through": str(end)}
                db.add(
                    AdDecision(
                        week=week,
                        line_id=line.id,
                        before=line.daily_cents,
                        after=budgets[line.id],
                        reason=reason,
                        status="hold" if budgets[line.id] == line.daily_cents else "pending",
                    )
                )
            report["spare_daily_cents"] = remaining
            state.started = state.started or today
    else:
        report["issue"] = "Waiting for a budget, registered lines, complete daily spend and CRM coverage."
    row = existing or AdReport(week=week)
    # Refresh incomplete metrics each day without discarding this week's creative-only review.
    previous_review = existing.data.get("allocation_review") if existing else None
    if (not report["ready"] and previous_review and previous_review.get("review_mode") == "agent"
            and previous_review.get("data_health", {}).get("status") == "frozen"):
        report["allocation_review"] = previous_review
    row.data = report
    db.add(row)
    db.flush()
    return row


def authorize(db, settings, decision, today, actor, *, human=False, claimed=False):
    state = locked_policy(db)
    db.refresh(decision)
    line = db.get(AdLine, decision.line_id, populate_existing=True)
    if decision.status not in (
        {"sending"} if claimed else {"pending", "approved"}
    ) or decision.week != monday(today):
        raise ValueError("This proposal is closed or belongs to an earlier week.")
    if (
        not settings.ads_enabled
        or not settings.ads_writes_enabled
        or state.killed
        or db.get(Control, 1).killed
        or db.get(Account, line.platform, populate_existing=True).paused
        or state.mode == "recommend"
        or not state.started
        or today < state.started + timedelta(days=14)
    ):
        raise ValueError("Ad writes are disabled or paused.")
    if line.platform == "youtube":
        raise ValueError("Manage Video campaign budgets and pauses in Google Ads.")
    before, after = decision.before, decision.after
    if line.id in recently_edited(db):
        raise ValueError("Wait 48 hours after a verified budget edit.")
    core = list(db.scalars(select(AdLine).where(AdLine.active.is_(True), AdLine.pool == "core")))
    if not fresh(db, core, state, today) or line.network in tracking_flags(db, core, today):
        raise ValueError(
            "Refresh reporting and CRM coverage and resolve tracking issues before changing spend."
        )
    if (
        not human
        and settings.ads_agent_enabled
        and (settings.ai_mode != "live" or not agent_selected(db, decision))
    ):
        raise ValueError("The current allocation review has not selected this change.")
    if after == 0 and not (human or decision.reviewer):
        raise ValueError("A human must approve pausing this line.")
    if line.pool != "core" or not line.active or line.daily_cents != before or after == before:
        raise ValueError("Line state has changed. Review the proposal.")
    if after and not max(state.daily_floor, (before * 80 + 99) // 100) <= after <= before * 120 // 100:
        raise ValueError("The proposed amount exceeds the current change limit.")
    if after > before:
        if state.mode != "managed":
            raise ValueError("This rollout phase permits only decreases.")
        if (after - before) * 7 > state.approval_cents and not (human or decision.reviewer):
            raise ValueError("A human must approve this weekly increase.")
        lines = list(db.scalars(select(AdLine).where(AdLine.active.is_(True), AdLine.pool == "core")))
        cap = daily_pool(db, state, today)
        if sum(item.daily_cents for item in lines if item.id != line.id) + after > cap or (
            sum(item.daily_cents for item in lines if item.network == line.network and item.id != line.id)
            + after
            > cap * state.platform_percent // 100
        ):
            raise ValueError("The current portfolio has insufficient headroom for this increase.")
        if db.scalar(
            select(AdDecision.id).join(AdLine).where(
                AdLine.deleted_at.is_(None), AdDecision.id != decision.id,
                AdDecision.status.in_(["sending", "uncertain"]),
            )
        ):
            raise ValueError("Reconcile outstanding provider writes first.")
    if human:
        decision.reviewer = actor
    return line


def decision_budget(provider, line, decision):
    # An amount change on a Reddit line targets its ad group. A group pause also works with shared funds.
    if line.platform == "reddit" and decision.after:
        return provider.budget(line, require_group_budget=True)
    return provider.budget(line)


def apply_budget(db, settings, decision, provider, today, actor, human=False):
    line = authorize(db, settings, decision, today, actor, human=human)
    remote = decision_budget(provider, line, decision)
    if remote != decision.before:
        raise ValueError("The provider budget differs from the proposal. Reconcile it first.")
    decision.status = "sending"
    audit(db, actor, "budget_claim", decision.id, {"before": remote, "after": decision.after})
    db.commit()  # An interrupted request is reconciled by readback, never blindly replayed.
    try:
        authorize(db, settings, decision, today, actor, human=human, claimed=True)
        provider.set_budget(line, decision.after)
        reconcile(db, decision, provider, actor)
    except Exception:
        db.rollback()
        locked_policy(db)
        db.refresh(decision)
        decision.status = "uncertain"
        audit(db, actor, "budget_unverified", decision.id)
        db.commit()
        raise ValueError("Budget write requires provider readback.") from None


def agent_selected(db, decision):
    report = db.get(AdReport, decision.week, populate_existing=True)
    reviewed = report.data.get("reviewed_decisions", {}) if report else {}
    return reviewed.get(decision.id) == [decision.before, decision.after]


def reconcile(db, decision, provider, actor):
    locked_policy(db)
    db.refresh(decision)
    if decision.status not in {"sending", "uncertain"}:
        raise ValueError("There is no outstanding write to reconcile.")
    line = db.get(AdLine, decision.line_id)
    require_registered(db, line)
    actual = decision_budget(provider, line, decision)
    verified = actual == decision.after
    decision.status = "applied" if verified else "uncertain"
    if verified:
        line.daily_cents, line.active = actual, bool(actual)
    audit(
        db,
        actor,
        "readback",
        decision.id,
        {
            "before": decision.before,
            "requested": decision.after,
            "observed": actual,
            "verified": verified,
            "approved_by": decision.reviewer,
        },
    )
    db.commit()
