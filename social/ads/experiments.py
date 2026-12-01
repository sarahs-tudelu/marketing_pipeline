"""Matched paid splits and versioned, human-approved changes to generation guidance."""

import random
from datetime import timedelta

from pydantic import Field
from sqlalchemy import func, select

from ..db import now
from ..models import Post
from ..storage import load_assets
from .allocation import daily_pool, monday, reserved_tests, totals
from .data import Input, audit, locked_policy
from .models import AdDay, AdExperiment, AdLine, AdPlaybook

STYLE_FIELDS = {"format", "hook", "visual", "tone", "length", "cta"}


def playbook(db, platform):
    rows = db.scalars(
        select(AdPlaybook)
        .where(AdPlaybook.platform == platform, AdPlaybook.status == "approved")
        .order_by(AdPlaybook.approved_at, AdPlaybook.id)
    )
    tags = {}
    for row in rows:
        tags.update(row.tags)
    return tags


def style(db, p, assets=None):
    assets = load_assets(db, p.asset_ids) if assets is None else assets
    video = any(a and a.media["mime"].startswith("video/") for a in assets)
    fmt = (
        "short video"
        if video
        else "carousel"
        if len(assets) > 1
        else "single image"
        if assets
        else "text only"
    )
    return {
        "format": fmt,
        "visual": "AI illustration" if p.ai_disclosure else "company media",
        "hook": "question" if "?" in (p.caption or "").split("\n")[0] else "statement",
        "tone": "plain",
        "length": "short" if len(p.caption or "") < 280 else "long",
        "cta": "invitation" if p.kind == "promotional" else "none",
        "origin": "organic",
        "experiment_id": "",
    } | (p.style_tags or {})


class ExperimentInput(Input):
    source_id: str
    hypothesis: str = Field(min_length=5, max_length=600)
    tag: str
    value: str = Field(min_length=1, max_length=100)
    cap_cents: int = Field(gt=1, le=100000000)
    origin: str = Field("internal", max_length=150)
    variant_asset_ids: list[str] = Field(default_factory=list, max_length=10)


def propose_experiment(db, spec, today, actor):
    policy = locked_policy(db)
    source = db.get(Post, spec.source_id)
    if not source or spec.tag not in STYLE_FIELDS or spec.cap_cents % 2:
        raise ValueError("Select a source, a single style tag, and an evenly divisible split budget.")
    if bool(spec.variant_asset_ids) != (spec.tag in {"format", "visual"}):
        raise ValueError("Visual or format tests require the variant's Studio assets.")
    if spec.variant_asset_ids and (
        not all(load_assets(db, spec.variant_asset_ids)) or spec.variant_asset_ids == source.asset_ids
    ):
        raise ValueError("Choose existing alternative assets for the visual variant.")
    control = {
        k: v for k, v in (style(db, source) | playbook(db, source.platform)).items() if k in STYLE_FIELDS
    }
    if control[spec.tag] == spec.value:
        raise ValueError("The variant must change one tag.")
    retired = db.scalars(
        select(AdExperiment).where(
            AdExperiment.platform == source.platform,
            AdExperiment.status == "retired",
            AdExperiment.starts > today - timedelta(days=90),
        )
    )
    if any(
        old.variant.get(spec.tag) == spec.value and old.control.get(spec.tag) != spec.value for old in retired
    ):
        raise ValueError("This style is retired until its 90-day retest window.")
    week = monday(today)
    if (
        db.scalar(
            select(func.count())
            .select_from(AdExperiment)
            .where(AdExperiment.starts.between(week, week + timedelta(days=6)))
        )
        >= 3
    ):
        raise ValueError("Three experiments already use this week's testing reserve.")
    # Count every reservation overlapping either calendar month of the two-week flight.
    end = today + timedelta(days=13)
    end_month = (end.replace(day=28) + timedelta(days=4)).replace(day=1)
    reserved = reserved_tests(db, today.replace(day=1), end_month)
    from .models import AdReport

    report = db.get(AdReport, week)
    extra = 0
    if report and report.data["ready"] and end.month == today.month:
        committed = (
            db.scalar(
                select(func.sum(AdLine.daily_cents)).where(AdLine.active.is_(True), AdLine.pool == "core")
            )
            or 0
        )
        spare = min(report.data["spare_daily_cents"], max(0, daily_pool(db, policy, today) - committed))
        extra = spare * (7 - today.weekday())
    if reserved + spec.cap_cents > policy.monthly_cents * policy.reserve_percent // 100 + extra:
        raise ValueError("Insufficient unreserved testing budget.")
    row = AdExperiment(
        platform=source.platform,
        source_id=source.id,
        starts=today,
        control=control,
        variant=control | {spec.tag: spec.value},
        hypothesis=spec.hypothesis,
        cap_cents=spec.cap_cents,
        arms={"origin": spec.origin, "variant_asset_ids": spec.variant_asset_ids},
    )
    db.add(row)
    db.flush()
    audit(db, actor, "experiment_proposed", row.id, {"cap_cents": spec.cap_cents})
    return row


def request_variants(db, settings, row):
    from ..delivery_privacy import requires_simulation
    from ..gate import run_gate
    from ..pipeline import draft, generate

    locked_policy(db)
    db.refresh(row)
    source = db.get(Post, row.source_id)
    if row.status not in {"proposed", "drafted"}:
        raise ValueError("Experiment is no longer in draft.")
    for arm, tags in (("control", row.control), ("variant", row.variant)):
        if arm not in row.arms:
            media = (row.arms.get("variant_asset_ids") if arm == "variant" else None) or source.asset_ids
            p = draft(
                db,
                row.platform,
                source.campaign,
                media,
                source.facts_id,
                source.product,
                source.kind,
                commit=False,
            )
            p.ad_only = True
            p.simulation_only = requires_simulation(db, source)
            p.style_tags = tags | {"experiment_id": row.id, "origin": row.arms["origin"], "source_post_id": source.id}
            row.arms = row.arms | {arm: p.id}
    row.status = "drafted"
    db.commit()
    for arm in ("control", "variant"):
        p = db.get(Post, row.arms[arm])
        if p.status == "draft":
            generate(
                db,
                settings,
                p,
                revision_request="Use this experiment's style tags. Retain the control message "
                "and cited facts from this source caption: " + source.caption,
                previous_caption=source.caption,
            )
        if p.status == "generated":
            run_gate(db, settings, p, live=settings.ai_mode == "live")
    return row


def bind(db, row, control_id, variant_id, audience, actor):
    locked_policy(db)
    db.refresh(row)
    if row.status != "drafted" or control_id == variant_id or not audience.strip():
        raise ValueError("Assign two distinct testing lines and a shared audience.")
    from ..models import MediaCampaign

    for arm, key in (("control", control_id), ("variant", variant_id)):
        line, p = db.get(AdLine, key), db.get(Post, row.arms[arm])
        if (
            not line
            or line.pool != "test"
            or line.platform != row.platform
            or not line.active
            or db.get(MediaCampaign, line.campaign_id).name != p.campaign
            or p.status not in {"approved", "awaiting_review"}
        ):
            raise ValueError("Use reviewed creatives and dedicated test lines for the same Studio campaign.")
        if set(p.fact_ids) != set(db.get(Post, row.source_id).fact_ids):
            raise ValueError("Both arms must use the same approved facts and message.")
    a, b = db.get(AdLine, control_id), db.get(AdLine, variant_id)
    if (
        a.daily_cents != b.daily_cents
        or not 0 < a.daily_cents * 14 <= row.cap_cents // 2
        or a.location != b.location
    ):
        raise ValueError("The arms need equal budgets, location, and audience.")
    occupied = db.scalars(
        select(AdExperiment).where(AdExperiment.id != row.id, AdExperiment.status == "running")
    )
    if any(
        {control_id, variant_id}.intersection({e.arms["control_line"], e.arms["variant_line"]})
        for e in occupied
    ):
        raise ValueError("A testing line is in another experiment.")
    row.arms = row.arms | {"control_line": control_id, "variant_line": variant_id, "audience": audience}
    row.status = "running"
    audit(db, actor, "split_bound", row.id, {"per_arm_cap": row.cap_cents // 2})


def conclude(db, row, today):
    policy = locked_policy(db)
    db.refresh(row)
    if row.status != "running":
        raise ValueError("A running matched split is required.")
    lines = [db.get(AdLine, row.arms[a + "_line"]) for a in ("control", "variant")]
    end = min(today - timedelta(days=1), row.starts + timedelta(days=13))
    if end < row.starts or any(not item.through or item.through < end for item in lines):
        raise ValueError("Wait for complete paid reporting.")
    for line in lines:
        n = db.scalar(
            select(func.count())
            .select_from(AdDay)
            .where(AdDay.line_id == line.id, AdDay.day.between(row.starts, end))
        )
        if n != (end - row.starts).days + 1:
            raise ValueError("Missing experiment reporting dates.")
    stats = [totals(db, item, row.starts, end) for item in lines]
    mature = policy.crm_through and policy.crm_through >= end + timedelta(days=policy.lag_days)
    leads = bool(mature and all(s["spend"] for s in stats) and sum(s["leads"] for s in stats) >= 4)
    rng = random.Random(row.id + str(end))

    def draw(s):
        if leads:
            return rng.gammavariate(0.5 + s["leads"], 1 / (5 + s["spend"] / 10000))
        return rng.betavariate(1 + s["clicks"], 1 + max(0, s["impressions"] - s["clicks"]))

    measured = all(s["impressions"] >= 100 for s in stats) if not leads else True
    probability = sum(draw(stats[1]) > draw(stats[0]) for _ in range(4000)) / 4000 if measured else 0.5
    # Grossly mismatched delivery cannot establish a winning style.
    balanced = min(s["spend"] for s in stats) >= 0.8 * max(1, max(s["spend"] for s in stats))
    ended = end >= row.starts + timedelta(days=13) or any(s["spend"] >= row.cap_cents // 2 for s in stats)
    outcome = (
        "winner" if balanced and probability >= 0.9 else "retired" if balanced and probability <= 0.1 else ""
    )
    if not outcome and not ended:
        raise ValueError("The confidence, time and spend stop rules have not been reached.")
    row.status = outcome or "no_difference"
    row.result = {
        "probability": probability,
        "metric": "qualified leads per dollar" if leads else "CTR (early indicator)",
        "arms": stats,
        "through": str(end),
        "balanced": balanced,
    }
    return row


def propose_playbook(db, row):
    if row.status != "winner":
        raise ValueError("A completed winning experiment is required.")
    existing = db.scalar(select(AdPlaybook).where(AdPlaybook.experiment_id == row.id))
    if existing:
        return existing
    change = AdPlaybook(
        experiment_id=row.id,
        platform=row.platform,
        tags={k: v for k, v in row.variant.items() if row.control[k] != v},
    )
    db.add(change)
    db.flush()
    return change


def approve_playbook(db, change, actor):
    locked_policy(db)
    db.refresh(change)
    if change.status != "pending":
        raise ValueError("This playbook change has already been reviewed.")
    change.status, change.actor, change.approved_at = "approved", actor, now()
    audit(db, actor, "playbook_approved", str(change.id), change.tags)
