"""Shared campaign registration, reporting dates and first-party paid attribution."""

import re
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from sqlalchemy import select, update

from ..db import now
from ..models import Account, Control, MediaCampaign
from .audiences import label, listed, place
from .models import (
    AdAudit,
    AdCreative,
    AdDay,
    AdDecision,
    AdEvent,
    AdExperiment,
    AdLead,
    AdLine,
    AdPolicy,
    PostPromotion,
    PromotionRule,
)
from .platforms import AD_PLATFORMS, PAID_ONLY

Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")]
Money = Annotated[int, Field(ge=0, le=2_000_000_000)]
# Separators and invisible marks that can accompany a customer ID copied from a browser.
GOOGLE_ID_FORMATTING = re.compile(
    r"[-\s\u2010-\u2015\u2212"  # Hyphens, spaces and dash variants
    r"\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]"  # Zero-width and direction marks
)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PolicyInput(Input):
    monthly_cents: Money
    event_cents: Money = 0
    reserve_percent: int = Field(12, ge=10, le=15)
    platform_percent: int = Field(60, ge=1, le=100)
    daily_floor: Money = 100
    approval_cents: Money = 0
    lag_days: int = Field(7, ge=1, le=28)
    target_cpa_cents: Money = 0
    mode: Literal["recommend", "decreases", "managed"] = "recommend"


class LineInput(Input):
    # Studio campaigns whose ads the line runs; empty runs all of them.
    campaign_ids: list[str] = Field(default_factory=list, max_length=500)
    platform: str
    account: Identifier
    report_id: Identifier
    budget_id: Identifier
    daily_cents: Money
    currency: Literal["USD"]
    pool: Literal["core", "event", "test"] = "core"
    event_id: str | None = None
    location: str = Field("", max_length=200)
    # Who the line's targeting reaches. Ad copy written for the line speaks to them.
    audience: str = "general"

    @field_validator("audience")
    @classmethod
    def listed_audience(cls, value):
        return listed(value)

    @field_validator("account", mode="before")
    @classmethod
    def google_customer_id(cls, value, info: ValidationInfo):
        if info.data.get("platform") not in {"google", "youtube"}:
            return value
        message = "Enter the advertiser's 10-digit Google Ads customer ID in Ad account ID (for example, 123-456-7890)."
        if isinstance(value, str):
            digits = GOOGLE_ID_FORMATTING.sub("", value)
            if digits.isascii() and digits.isdigit():
                if len(digits) == 10:
                    return digits
                raise ValueError(f"{message} The field contains {len(digits)} digits.")
        raise ValueError(f"{message} Use digits 0–9, with optional spaces or dashes.")


class DayInput(Input):
    day: date
    spend: Money
    impressions: int = Field(ge=0)
    clicks: int = Field(ge=0)
    conversions: float = Field(ge=0)
    saves: int = Field(0, ge=0)
    shares: int = Field(0, ge=0)
    website_clicks: int | None = Field(None, ge=0)


class LeadInput(Input):
    id: Identifier
    day: date
    qualified: bool
    updated_at: datetime
    utm_source: str = ""
    utm_medium: str = ""
    utm_campaign: str = ""
    utm_content: str = ""


class LeadBatch(Input):
    through: date
    leads: list[LeadInput] = Field(max_length=100000)


def locked_policy(db):
    # Share an existing singleton lock with Studio's global stop. SQLite ignores FOR UPDATE.
    db.execute(update(Control).where(Control.id == 1).values(revision=Control.revision))
    db.get(Control, 1, populate_existing=True)
    return policy(db, refresh=True)


def policy(db, refresh=False):
    row = db.get(AdPolicy, 1, populate_existing=refresh)
    if row is None:
        row = AdPolicy(id=1)
        db.add(row)
        db.flush()
    return row


def audit(db, actor, action, subject, details=None):
    db.add(AdAudit(actor=actor, action=action, subject=subject, details=details or {}))


def set_policy(db, values, actor, today):
    row = locked_policy(db)
    if values.mode != "recommend" and (not row.started or today < row.started + timedelta(days=14)):
        raise ValueError("Collect at least two weeks of recommendations before advancing rollout.")
    for key, value in values.model_dump().items():
        setattr(row, key, value)
    audit(db, actor, "policy", "ads", values.model_dump())


def chosen_campaigns(db, ids):
    """Known Studio campaign IDs without repeats. An empty choice means every Studio campaign."""
    ids = list(dict.fromkeys(ids))
    if ids and len(db.scalars(select(MediaCampaign.id).where(MediaCampaign.id.in_(ids))).all()) != len(ids):
        raise ValueError("Select Studio campaigns from the list.")
    return ids


def campaign_names(db, ids):
    if not ids:
        return ["All Studio campaigns"]
    names = dict(db.execute(select(MediaCampaign.id, MediaCampaign.name).where(MediaCampaign.id.in_(ids))).all())
    return [names.get(key, "Unknown campaign") for key in ids]


def register(db, spec, actor):
    locked_policy(db)
    if spec.platform not in AD_PLATFORMS:
        raise ValueError("Select a platform.")
    spec = spec.model_copy(update={"campaign_ids": chosen_campaigns(db, spec.campaign_ids)})
    if (spec.pool == "event") != bool(spec.event_id):
        raise ValueError("An event line requires its event.")
    if spec.event_id and (not db.get(AdEvent, spec.event_id) or not spec.location):
        raise ValueError("Select an event and its location.")
    network = "meta" if spec.platform in ("facebook", "instagram") else spec.platform
    if spec.platform in {"google", "youtube"}:
        network = "google"
    if spec.platform in {"google", "youtube", "microsoft", "reddit"}:
        ids = [spec.report_id, spec.budget_id]
        if spec.platform == "microsoft":
            ids.append(spec.account)
        if any(not value.isascii() or not value.isdigit() or value.startswith("0") for value in ids):
            raise ValueError("Use the numeric provider IDs shown in the setup guide.")
    if spec.platform == "youtube" and spec.pool != "core":
        raise ValueError("YouTube Video campaigns support reporting in the core pool.")
    if network == "meta":
        spec = spec.model_copy(update={"account": spec.account.removeprefix("act_")})
        if spec.account in {spec.report_id.removeprefix("act_"), spec.budget_id.removeprefix("act_")}:
            raise ValueError("For Meta, enter the ad set ID in both ID fields, not the ad account ID.")
    if network != "x" and spec.report_id != spec.budget_id:
        raise ValueError("Budget and reporting IDs must identify the same line.")
    if db.scalar(
        select(AdLine.id).where(
            AdLine.deleted_at.is_(None),
            AdLine.network == network,
            AdLine.account == spec.account,
            (AdLine.budget_id == spec.budget_id) | (AdLine.report_id == spec.report_id),
        )
    ):
        raise ValueError("This provider budget or reporting object is already registered.")
    if spec.platform in PAID_ONLY and not db.get(Account, spec.platform):
        db.add(Account(platform=spec.platform, live_enabled=False))
        db.flush()
    row = AdLine(network=network, **spec.model_dump(exclude={"currency"}))
    db.add(row)
    db.flush()
    audit(db, actor, "register", row.id)
    return row


def set_line_campaigns(db, key, ids, actor):
    """Change which Studio campaigns a line runs. Ads already on the line keep running at the provider."""
    locked_policy(db)
    line = db.get(AdLine, key, populate_existing=True)
    if not line or line.deleted_at is not None:
        raise ValueError("Advertising line not found.")
    ids = chosen_campaigns(db, ids)
    if ids != line.campaign_ids:
        line.campaign_ids = ids
        audit(db, actor, "line_campaigns", key, {"campaigns": campaign_names(db, ids)})


def set_line_targeting(db, key, audience, location, actor):
    """Record who a line's ad set reaches and where. The targeting itself is set on the ad platform.

    Ads already written keep their wording. A paid caption still waiting to launch is written again
    for the new audience.
    """
    locked_policy(db)
    line = db.get(AdLine, key, populate_existing=True)
    if not line or line.deleted_at is not None:
        raise ValueError("Advertising line not found.")
    audience, location = listed(audience), " ".join(location.split())[:200]
    if line.event_id and not location:
        raise ValueError("An event line keeps its event's location.")
    if (line.audience, place(line.location)) == (audience, place(location)):
        line.location = location
        return
    if db.scalar(select(AdExperiment.id).where(
        AdExperiment.status == "running",
        (AdExperiment.arms["control_line"].as_string() == key) | (AdExperiment.arms["variant_line"].as_string() == key),
    )):
        raise ValueError("This line is an arm of a running experiment. Change its targeting after the experiment ends.")
    if line.audience != audience:
        from .promotions.promotion_content import attempted

        waiting = select(PostPromotion, AdCreative).outerjoin(AdCreative, AdCreative.id == PostPromotion.creative_id).where(
            PostPromotion.line_id == key, PostPromotion.variant == "optimized", PostPromotion.post_id.is_not(None),
            PostPromotion.status.in_(["queued", "held"]),
        )
        for job, creative in db.execute(waiting).all():
            if not attempted(creative):  # Nothing has gone to the advertiser, so the copy can still change.
                if creative:
                    creative.status = "superseded"
                job.post_id = job.creative_id = None
    audit(db, actor, "line_targeting", key, {"audience": label(audience), "location": location,
                                              "was": {"audience": label(line.audience), "location": line.location}})
    line.audience, line.location = audience, location


def require_registered(db, line):
    db.refresh(line)
    if line.deleted_at is not None:
        raise ValueError("This advertising line was deleted from Studio.")


def delete_line(db, key, actor):
    locked_policy(db)
    line = db.get(AdLine, key, populate_existing=True)
    if not line:
        raise ValueError("Advertising line not found.")
    if line.deleted_at is not None:
        return
    line.deleted_at, line.active, line.pending_report = now(), False, None
    db.execute(
        update(PromotionRule)
        .where(PromotionRule.line_id == key, PromotionRule.enabled.is_(True))
        .values(enabled=False, revision=PromotionRule.revision + 1)
    )
    for job, creative in db.execute(
        select(PostPromotion, AdCreative).outerjoin(AdCreative, AdCreative.id == PostPromotion.creative_id)
        .where(PostPromotion.line_id == key, PostPromotion.status.in_(["queued", "held"]))
    ):
        if creative and creative.status in {"sending", "uncertain"}:
            job.status, job.detail = "unconfirmed", "Line deleted during delivery. Check the advertiser account."
        elif creative and creative.status == "active":
            job.status, job.detail = "launched", str(creative.evidence.get("delivery_state") or "active")
        else:
            job.status, job.detail = "cancelled", "Advertising line deleted from Studio."
    today = line.deleted_at.date()
    db.execute(
        update(AdDecision).where(
            AdDecision.line_id == key,
            AdDecision.week >= today - timedelta(days=today.weekday()),
            AdDecision.status.in_(["pending", "approved", "hold"]),
        ).values(status="declined", reviewer=actor)
    )
    for experiment in db.scalars(select(AdExperiment).where(
        AdExperiment.status == "running",
        (AdExperiment.arms["control_line"].as_string() == key)
        | (AdExperiment.arms["variant_line"].as_string() == key),
    )):
        experiment.status = "interrupted"
    audit(db, actor, "delete_line", key, {"platform": line.platform, "account": line.account,
                                          "report_id": line.report_id, "budget_id": line.budget_id})


def reported_days(line, start, end):
    """A native reporting object can have history under earlier Studio registrations."""
    return select(AdDay.day).join(AdLine).where(
        AdLine.network == line.network, AdLine.account == line.account, AdLine.report_id == line.report_id,
        AdDay.day.between(start, end),
    )


def replace_days(db, line, start, end, rows):
    """Replace a complete provider window, including explicit zero-activity dates."""
    values = [DayInput.model_validate(row) for row in rows]
    dates = {row.day for row in values}
    if len(dates) != len(values) or any(not start <= day <= end for day in dates):
        raise ValueError("Incomplete or ambiguous provider reporting window.")
    by_day = {row.day: row for row in values}
    archived = set(db.scalars(reported_days(line, start, end).where(AdLine.deleted_at.is_not(None))))
    for i in range((end - start).days + 1):
        day = start + timedelta(days=i)
        if day in archived:
            continue
        value = by_day.get(day) or DayInput(day=day, spend=0, impressions=0, clicks=0, conversions=0)
        db.merge(AdDay(line_id=line.id, **value.model_dump()))
    line.through = max(line.through or end, end)


def tracking(line, url, creative=""):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("The destination must be an HTTPS URL.")
    params = [(k, v) for k, v in parse_qsl(parts.query) if not k.lower().startswith("utm_")]
    params.extend(
        dict(
            utm_medium="paid_social", utm_source=line.platform, utm_campaign=line.id, utm_content=creative
        ).items()
    )
    return urlunsplit(parts._replace(query=urlencode(params)))


def utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def import_leads(db, batch, actor, *, reclassify=False):
    state = locked_policy(db)
    if batch.through > now().date():
        raise ValueError("CRM coverage cannot be in the future.")
    count = 0
    for item in batch.leads:
        stamp = utc(item.updated_at)
        if item.day > stamp.date() or stamp > now() + timedelta(minutes=5):
            raise ValueError("Invalid CRM touch or update date.")
        current = db.get(AdLead, item.id)
        line = db.get(AdLine, item.utm_campaign) if item.utm_medium == "paid_social" else None
        line_id = line.id if line and item.utm_source == line.platform else None
        ad = db.get(AdCreative, item.utm_content) if line_id and item.utm_content else None
        creative_id = ad.id if ad and ad.line_id == line_id else None
        if current and current.updated_at > stamp:
            continue
        if current and current.updated_at == stamp:
            if (current.day, current.qualified, current.line_id) == (item.day, item.qualified, line_id):
                if current.creative_id is None and creative_id:
                    current.creative_id = creative_id  # Leads imported before ads were recorded.
                    count += 1
                continue
            if not reclassify:
                raise ValueError("Conflicting CRM records share a revision.")
        db.merge(AdLead(id=item.id, line_id=line_id, creative_id=creative_id, day=item.day,
                        qualified=item.qualified, updated_at=stamp))
        count += 1
    state.crm_through = max(state.crm_through or batch.through, batch.through)
    audit(db, actor, "crm_import", "ads", {"updated": count, "through": str(batch.through)})
    return count
