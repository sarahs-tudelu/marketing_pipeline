"""Build allocation reviews from Studio records shared by the worker and operator."""

from calendar import monthrange
from collections import defaultdict
from datetime import datetime, time, timedelta
from typing import Annotated, Literal

from pydantic import Field, field_validator
from sqlalchemy import func, select

from social.db import now
from social.events import convention_sources, conventions
from social.models import ConventionFlight, MediaCampaign

from ..data import Input, audit, locked_policy, policy
from ..models import AdDay, AdDecision, AdExperiment, AdLine, AdReport
from ..platforms import AD_PLATFORMS
from ..review_view import line_label
from .allocation import fresh, monday, recently_edited, tracking_flags

Note = Annotated[str, Field(min_length=1, max_length=600)]


class WatchItem(Input):
    entity_id: Note
    reason: Note


class CreativeBrief(Input):
    ad_set_id: Note
    brief: Note
    based_on: Note


class ConventionPriority(Input):
    event_id: Note
    rationale: Note


class Recommendation(Input):
    """One thing the review recommends someone do, kept apart from the summary so it can be acted on."""

    kind: Literal["budget", "experiment", "targeting", "creative", "convention", "tracking", "other"]
    action: Annotated[str, Field(min_length=1, max_length=200)]
    why: Note
    entity_id: str = Field(default="", max_length=100)


class ReviewInput(Input):
    text: str = Field(min_length=1, max_length=2400)
    recommendations: list[Recommendation] = Field(default_factory=list, max_length=20)
    selected_decision_ids: list[str] = Field(default_factory=list, max_length=250)
    assumptions: list[Note] = Field(default_factory=list, max_length=30)
    watchlist: list[WatchItem] = Field(default_factory=list, max_length=50)
    creative_briefs: list[CreativeBrief] = Field(default_factory=list, max_length=30)
    convention_priorities: list[ConventionPriority] = Field(default_factory=list, max_length=30)

    @field_validator("text")
    @classmethod
    def short_summary(cls, value):
        if not 1 <= len(value.split()) <= 150:
            raise ValueError("Write a summary of 1 to 150 words.")
        return value.strip()


def convention_calendar(db, today):
    events, sources = conventions.listings(db)
    end = today + timedelta(days=13)
    statuses = {}
    for source in convention_sources.SOURCES:
        row = sources.get(source.key)
        status = "unscanned"
        if row and row.error:
            status = "error"
        elif row and row.checked_at:
            status = "fresh" if row.checked_at >= now() - timedelta(hours=36) else "stale"
        statuses[source.key] = {
            "name": source.label,
            "source_type": "directory" if source.parser == "directory" else "organizer",
            "status": status,
            "checked_at": row.checked_at.isoformat() if row and row.checked_at else None,
        }
    flights = {row.event_id: row for row in db.scalars(select(ConventionFlight))}
    upcoming = []
    for event in events.values():
        if event.get("withdrawn") or statuses[event["source"]]["status"] != "fresh":
            continue
        flight = flights.get(event["id"])
        if flight and flight.event != event:
            flight = None
        in_window = event["starts"] <= end.isoformat() and event["ends"] >= today.isoformat()
        plan = None
        if flight:
            plan = {
                key: flight.plan[key]
                for key in (
                    "start",
                    "end",
                    "budget_cents",
                    "zone",
                    "venue",
                    "latitude",
                    "longitude",
                    "radius",
                )
            }
            plan["state"] = flight.state
            starts, ends = datetime.fromisoformat(plan["start"]), datetime.fromisoformat(plan["end"])
            in_window |= starts.date() <= end and ends > datetime.combine(today, time.min, tzinfo=ends.tzinfo)
        if in_window:
            directory_only = statuses[event["source"]]["source_type"] == "directory" and not plan
            upcoming.append(
                event
                | {"flight": plan, "venue_needs_verification": directory_only or not (plan or event["venue"])}
            )
    return {
        "from": str(today),
        "through": str(end),
        "sources": statuses,
        "events": sorted(upcoming, key=lambda e: (e["starts"], e["name"])),
    }


def allocation_plan(db, today):
    state = policy(db)
    row = db.get(AdReport, monday(today))
    lines = list(db.scalars(select(AdLine).where(AdLine.active.is_(True), AdLine.pool == "core")))
    health = list(tracking_flags(db, lines, today).items())
    ready = bool(lines and row and row.data["ready"] and fresh(db, lines, state, today))
    issues = [{"platform": network, "issue": issue, "action": "hold"} for network, issue in health]
    if not ready:
        issues.append(
            {
                "platform": "account",
                "issue": (row.data.get("issue") if row else None)
                or "Complete spend and CRM coverage through yesterday is required.",
                "action": "hold",
            }
        )
    frozen = dict(health)
    cooling = recently_edited(db)
    status = (
        "frozen"
        if not ready or all(line.network in frozen for line in lines)
        else "degraded"
        if issues
        else "ok"
    )
    limits = {
        key: getattr(state, key)
        for key in (
            "monthly_cents",
            "event_cents",
            "reserve_percent",
            "platform_percent",
            "daily_floor",
            "approval_cents",
            "lag_days",
            "mode",
            "killed",
        )
    }
    limits["target_cpa_cents"] = row.data.get("target_cpa_cents") if row else None
    actions, by_network = [], defaultdict(lambda: defaultdict(int))
    campaign_names = {c.id: c.name for c in db.scalars(select(MediaCampaign))}
    for decision, line in db.execute(
        select(AdDecision, AdLine)
        .join(AdLine)
        .where(AdDecision.week == monday(today), AdLine.deleted_at.is_(None))
        .order_by(AdDecision.line_id)
    ):
        reason = decision.reason
        before, after = decision.before, decision.after
        bucket = by_network[line.network]
        for key in ("spend", "leads", "conversions"):
            bucket[key] += reason.get(key, 0)
        bucket["before"] += before
        bucket["after"] += after
        actions.append(
            {
                "decision_id": decision.id,
                "entity_id": line.id,
                # How people know the line in Studio. The review names lines this way, not by ID.
                "line": line_label(line, campaign_names),
                "campaign_ids": line.campaign_ids,
                "platform": line.platform,
                "network": line.network,
                "audience": line.audience,
                "location": line.location,
                "type": "pause" if not after else "budget_change" if before != after else "hold",
                "status": decision.status,
                "from": before,
                "to": after,
                "current_daily_cents": line.daily_cents if line.active else 0,
                "revert_to": before,
                "weekly_delta_cents": 7 * (after - before),
                "observed_qualified_cpa_cents": reason["spend"] / reason["leads"]
                if reason.get("leads")
                else None,
                "change_pct": round(100 * (after - before) / before, 2) if before else None,
                "requires_approval": after == 0 or (after - before) * 7 > state.approval_cents,
                "eligible_for_review": ready
                and line.network not in frozen
                and decision.status == "pending"
                and line.active
                and line.daily_cents == before
                and line.id not in cooling,
                "evidence": reason,
            }
        )
    totals = {k: sum(v[k] for v in by_network.values()) for k in ("spend", "before", "after", "leads")}
    summary = [
        {
            "network": network,
            **{
                label: v[k] / totals[k] if totals[k] else None
                for label, k in (
                    ("spend_share", "spend"),
                    ("budget_share_before", "before"),
                    ("proposed_budget_share", "after"),
                    ("qualified_lead_share", "leads"),
                )
            },
            "crm_to_reported_ratio": v["leads"] / v["conversions"] if v["conversions"] else None,
        }
        for network, v in sorted(by_network.items())
    ]
    yesterday = today - timedelta(days=1)
    spent = (
        db.scalar(
            select(func.sum(AdDay.spend))
            .join(AdLine)
            .where(AdLine.pool.in_(["core", "test"]), AdDay.day.between(today.replace(day=1), yesterday))
        )
        or 0
    )
    expected = state.monthly_cents * (today.day - 1) / monthrange(today.year, today.month)[1]
    pacing = spent / expected if expected else None
    over = [
        line_id
        for (line_id,) in db.execute(
            select(AdLine.id)
            .join(AdDay)
            .where(
                AdDay.day == yesterday,
                AdLine.active.is_(True),
                AdLine.daily_cents > 0,
                AdDay.spend > 2 * AdLine.daily_cents,
            )
        )
    ]
    return {
        "cycle_id": monday(today).isoformat(),
        "policy": limits,
        "platforms": list(AD_PLATFORMS),
        "observed_pacing": {
            "month_to_date_core_test_spend_cents": spent,
            "fraction_of_planned_spend": pacing,
            "outside_15_percent": abs(pacing - 1) > 0.15 if pacing is not None else None,
            "lines_above_twice_current_daily_budget": over,
        },
        "allocation_as_of": row.data.get("as_of") if row else None,
        "daily_core_pool_cents": row.data["daily_pool_cents"] if row else 0,
        "data_health": {
            "status": status,
            "issues": issues,
            "crm_through": str(state.crm_through) if state.crm_through else None,
        },
        "actions": actions,
        "allocation_summary": summary,
        "flags": row.data.get("flags", {}) if row else {},
    }


def save_review(db, today, review, calendar, offered, *, live, run_id):
    locked_policy(db)
    report = db.get(AdReport, monday(today), populate_existing=True)
    if report.data.get("review_run_id") != run_id:
        raise ValueError("A newer allocation review has started.")
    plan = allocation_plan(db, today)
    selected = set(review.selected_decision_ids)
    accepted = {
        a["decision_id"]: [a["from"], a["to"]]
        for a in plan["actions"]
        if a["eligible_for_review"]
        and a["decision_id"] in selected
        and offered.get(a["decision_id"]) == [a["from"], a["to"]]
    }
    if selected != accepted.keys() or (selected and not live):
        raise ValueError("Choose only eligible decision IDs from the current allocation plan.")
    if review.convention_priorities:
        offered_events = {e["id"]: e for e in calendar["events"]}
        current_events = {e["id"]: e for e in convention_calendar(db, today)["events"]}
        if plan["data_health"]["status"] == "frozen" or any(
            item.event_id not in offered_events
            or offered_events[item.event_id] != current_events.get(item.event_id)
            for item in review.convention_priorities
        ):
            raise ValueError("Choose a current organizer listing with unchanged dates and flight details.")
    reviewed_budgets = defaultdict(int)
    for action in plan["actions"]:
        action["selected"] = action["decision_id"] in accepted
        reviewed_budgets[action["network"]] += (
            action["to"] if action["selected"] else action["current_daily_cents"]
        )
    total = sum(reviewed_budgets.values())
    for network in plan["allocation_summary"]:
        network["reviewed_budget_share"] = reviewed_budgets[network["network"]] / total if total else None
    tests = [
        {
            "id": e.id,
            "hypothesis": e.hypothesis,
            "budget_cents": e.cap_cents,
            "duration_days": 14,
            "status": e.status,
            "result": e.result,
        }
        for e in db.scalars(select(AdExperiment).order_by(AdExperiment.starts.desc()).limit(100))
    ]
    output = (
        plan
        | review.model_dump(exclude={"selected_decision_ids", "text"})
        | {
            "seasonality_calendar": calendar,
            "tests": tests,
            "review_mode": "agent" if live else "deterministic",
        }
    )
    report.narrative = review.text
    report.data = report.data | {"allocation_review": output, "reviewed_decisions": accepted}
    audit(
        db,
        "weekly-agent" if live else "planner",
        "allocation_review",
        plan["cycle_id"],
        {"selected": sorted(accepted), "health": plan["data_health"]["status"]},
    )
    return report
