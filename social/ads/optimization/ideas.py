"""Turn dated observations into an independent media job or one recurring campaign batch."""

from datetime import date, timedelta
from typing import Literal

from pydantic import Field
from sqlalchemy import select

from social.campaigns import approved_facts, lock_campaign
from social.models import Account, Control, MediaJob

from ..data import Input, audit, locked_policy
from ..events import signal_id
from ..models import AdSignal
from .allocation import monday


class Direction(Input):
    direction: str = Field(
        min_length=5, max_length=700, description="Describe the original scene and what it should show."
    )
    signal_ids: list[str] = Field(
        min_length=1, max_length=5, description="Recent IDs returned by get_trend_signals."
    )


class VisualIdea(Direction):
    format: Literal["image", "video"]


class IndependentIdea(VisualIdea):
    platform: str = Field(
        description="Choose Facebook, Instagram, TikTok, LinkedIn or X as a lowercase Studio platform ID. Use video for TikTok."
    )
    product: str = Field(default="company", min_length=1, max_length=200)


class CampaignDirection(Direction):
    campaign_id: str


def evidence(db, idea, today):
    ids = list(dict.fromkeys(idea.signal_ids))
    rows = {
        r.id: r
        for r in db.scalars(
            select(AdSignal).where(
                AdSignal.id.in_(ids),
                AdSignal.observed.between(today - timedelta(days=30), today),
            )
        )
    }
    if set(ids) != rows.keys() or not idea.direction.strip():
        raise ValueError("Provide visual direction and cite signals observed within the past 30 days.")
    return {
        "direction": idea.direction.strip(),
        "signals": [
            {
                "id": key,
                "source": rows[key].source,
                "observed": str(rows[key].observed),
                "signal": rows[key].signal,
            }
            for key in ids
        ],
    }


def queue_visual(db, settings, idea, today, *, platform, facts_id, product, title, batch, create_posts):
    from social.studio.media_studio import CreativeBrief, queue_jobs

    saved = evidence(db, idea, today)
    state = locked_policy(db)
    account = db.get(Account, platform)
    if not account or account.paused or db.get(Control, 1).killed or state.killed:
        raise ValueError("Resume the platform and Studio controls before generating experimental media.")
    if platform == "tiktok" and idea.format != "video":
        raise ValueError("Choose video for a TikTok generation.")
    brief = CreativeBrief(
        campaign=title,
        prompt=saved["direction"],
        operation=idea.format,
        platforms=[platform],
        product=product,
        facts_id=facts_id,
        rights="public",
        owner="Tudelu",
        duration=10,
        ad_only=True,
        create_posts=create_posts,
        workflow="immediate",
    )
    (job,) = queue_jobs(db, settings, brief)
    job.batch_key = batch + ":" + platform
    job.brief = job.brief | {"trend_idea": saved, "prompted_by_label": "Ads Optimizer"}
    return job


def independent_draft(db, settings, idea, today):
    locked_policy(db)
    # One draft for this platform, concept and week, including after a repeated tool call.
    batch = f"trend:{monday(today)}:" + signal_id(
        idea.product + "/" + idea.format, idea.direction.strip().casefold()
    )
    existing = db.scalar(select(MediaJob).where(MediaJob.batch_key == batch + ":" + idea.platform))
    if existing:
        return existing
    sheet = approved_facts(db)
    job = queue_visual(
        db,
        settings,
        idea,
        today,
        platform=idea.platform,
        facts_id=sheet.id,
        product=idea.product,
        title="Trend experiment – " + idea.direction.strip()[:150],
        batch=batch,
        create_posts=True,
    )
    audit(db, "weekly-agent", "trend_draft_queued", job.id, job.brief["trend_idea"])
    return job


def direct_campaign(db, spec, today):
    campaign = lock_campaign(db, spec.campaign_id)
    if not campaign or not campaign.enabled:
        raise ValueError("Select an enabled recurring campaign.")
    saved = evidence(db, spec, today) | {"week": str(monday(today))}
    previous = campaign.brief.get("last_trend_direction", {})
    pending = campaign.brief.get("next_trend_direction")
    for entry in (previous, pending):
        if entry and (entry["week"], entry["direction"]) == (saved["week"], saved["direction"]):
            if {s["id"] for s in entry["signals"]} == set(spec.signal_ids):
                return "already recorded"
    if pending and direction_current(pending, today):
        raise ValueError("This campaign already has direction waiting for its next batch.")
    campaign.brief = campaign.brief | {"next_trend_direction": saved}
    audit(db, "weekly-agent", "campaign_trend_direction", campaign.id, saved)
    return "queued for next batch"


def direction_current(saved, today):
    return all(date.fromisoformat(s["observed"]) >= today - timedelta(days=30) for s in saved["signals"])


def recent_jobs(db):
    return db.scalars(
        select(MediaJob)
        .where(MediaJob.brief["trend_idea"]["direction"].as_string().is_not(None))
        .order_by(MediaJob.created_at.desc())
        .limit(30)
    ).all()
