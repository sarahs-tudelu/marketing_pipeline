from datetime import date, datetime

from sqlalchemy import JSON, Date, ForeignKey, Index, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, now, uid


class AdAuthorization(Base):
    __tablename__ = "ad_authorizations"
    platform: Mapped[str] = mapped_column(String(20), primary_key=True)
    credentials: Mapped[str] = mapped_column(Text, default="")
    expires_at: Mapped[datetime | None]
    refresh_expires_at: Mapped[datetime | None]
    auth_error: Mapped[str] = mapped_column(Text, default="")


class AdPolicy(Base):
    __tablename__ = "ad_policy"
    id: Mapped[int] = mapped_column(primary_key=True)
    monthly_cents: Mapped[int] = mapped_column(default=0)
    event_cents: Mapped[int] = mapped_column(default=0)
    reserve_percent: Mapped[int] = mapped_column(default=12)
    platform_percent: Mapped[int] = mapped_column(default=60)
    daily_floor: Mapped[int] = mapped_column(default=100)
    approval_cents: Mapped[int] = mapped_column(default=0)  # Weekly change.
    lag_days: Mapped[int] = mapped_column(default=7)
    target_cpa_cents: Mapped[int] = mapped_column(default=0)  # Per qualified lead; 0 means no target.
    mode: Mapped[str] = mapped_column(String(20), default="recommend")
    killed: Mapped[bool] = mapped_column(default=False)
    started: Mapped[date | None] = mapped_column(Date)
    crm_through: Mapped[date | None] = mapped_column(Date)
    # What administrators let Studio do without a person, by switch. A switch not listed keeps its default.
    automation: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class AdEvent(Base):
    __tablename__ = "ad_events"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(250))
    starts: Mapped[date]
    ends: Mapped[date]
    details: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="tentative")
    verified_at: Mapped[datetime] = mapped_column(default=now)


class AdLine(Base):
    __tablename__ = "ad_lines"
    __table_args__ = (
        Index("uq_ad_lines_current_budget", "network", "account", "budget_id", unique=True,
              sqlite_where=text("deleted_at IS NULL"), postgresql_where=text("deleted_at IS NULL")),
        Index("uq_ad_lines_current_report", "network", "account", "report_id", unique=True,
              sqlite_where=text("deleted_at IS NULL"), postgresql_where=text("deleted_at IS NULL")),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    # Studio campaigns whose ads the line runs. An empty list runs every Studio campaign, new ones included.
    campaign_ids: Mapped[list] = mapped_column(JSON, default=list)
    platform: Mapped[str] = mapped_column(ForeignKey("accounts.platform"))
    network: Mapped[str] = mapped_column(String(20))
    account: Mapped[str] = mapped_column(String(100))
    report_id: Mapped[str] = mapped_column(String(100))
    budget_id: Mapped[str] = mapped_column(String(100))
    daily_cents: Mapped[int]
    active: Mapped[bool] = mapped_column(default=True)
    deleted_at: Mapped[datetime | None]
    pool: Mapped[str] = mapped_column(String(20), default="core")
    event_id: Mapped[str | None] = mapped_column(ForeignKey("ad_events.id"))
    location: Mapped[str] = mapped_column(String(200), default="")
    # Who the line's targeting reaches, from ads.audiences. Ad copy written for the line speaks to them.
    audience: Mapped[str] = mapped_column(String(40), default="general", server_default="general")
    # What the ad platform says the line targets, as last read: a summary, its places and the platform's own spec.
    targeting: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    through: Mapped[date | None] = mapped_column(Date)
    pending_report: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    report_started_at: Mapped[datetime | None]


class AdDay(Base):
    __tablename__ = "ad_days"
    line_id: Mapped[str] = mapped_column(ForeignKey("ad_lines.id"), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)
    spend: Mapped[int]
    impressions: Mapped[int]
    clicks: Mapped[int]
    conversions: Mapped[float]
    saves: Mapped[int] = mapped_column(default=0)
    shares: Mapped[int] = mapped_column(default=0)
    # Clicks that opened the website, as the platform counts them. None where it isn't reported.
    website_clicks: Mapped[int | None]


class AdLead(Base):
    __tablename__ = "ad_leads"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    line_id: Mapped[str | None] = mapped_column(ForeignKey("ad_lines.id"))
    day: Mapped[date]  # Paid touch date for attribution and maturity.
    qualified: Mapped[bool]
    updated_at: Mapped[datetime]
    # The Studio ad named in the touch's utm_content, when it is an ad on the same line.
    creative_id: Mapped[str | None] = mapped_column(String(36))


class WebsiteOutcome(Base):
    """A consented visit and a single receipt from tudelu.com, independent of platform totals."""

    __tablename__ = "website_outcomes"
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    receipt: Mapped[str] = mapped_column(String(64), primary_key=True)
    click_id: Mapped[str] = mapped_column(String(36), index=True)
    clicked_at: Mapped[datetime]
    completed_at: Mapped[datetime] = mapped_column(index=True)
    post_id: Mapped[str] = mapped_column(ForeignKey("posts.id"))
    creative_id: Mapped[str | None] = mapped_column(ForeignKey("ad_creatives.id"))
    amount_cents: Mapped[int | None]


class AdDecision(Base):
    __tablename__ = "ad_decisions"
    __table_args__ = (UniqueConstraint("week", "line_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    week: Mapped[date]
    line_id: Mapped[str] = mapped_column(ForeignKey("ad_lines.id"))
    before: Mapped[int]
    after: Mapped[int]
    reason: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(24), default="pending")
    reviewer: Mapped[str] = mapped_column(String(200), default="")


class AdAudit(Base):
    __tablename__ = "ad_audit"
    id: Mapped[int] = mapped_column(primary_key=True)
    when: Mapped[datetime] = mapped_column(default=now)
    actor: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(70))
    subject: Mapped[str] = mapped_column(String(150))
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class AdExperiment(Base):
    __tablename__ = "ad_experiments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    platform: Mapped[str] = mapped_column(ForeignKey("accounts.platform"))
    source_id: Mapped[str] = mapped_column(ForeignKey("posts.id"))
    starts: Mapped[date]
    cap_cents: Mapped[int]  # Both arms together.
    control: Mapped[dict] = mapped_column(JSON)
    variant: Mapped[dict] = mapped_column(JSON)
    hypothesis: Mapped[str] = mapped_column(Text)
    arms: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(24), default="proposed")


class AdPlaybook(Base):
    __tablename__ = "ad_playbook"
    id: Mapped[int] = mapped_column(primary_key=True)
    experiment_id: Mapped[str] = mapped_column(ForeignKey("ad_experiments.id"), unique=True)
    platform: Mapped[str] = mapped_column(ForeignKey("accounts.platform"))
    tags: Mapped[dict] = mapped_column(JSON)
    # The audience the style was tested on and guides. Empty guides ads for every audience.
    audience: Mapped[str] = mapped_column(String(40), default="", server_default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")
    approved_at: Mapped[datetime | None]
    actor: Mapped[str] = mapped_column(String(200), default="")


class AdReport(Base):
    __tablename__ = "ad_reports"
    week: Mapped[date] = mapped_column(primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)
    narrative: Mapped[str] = mapped_column(Text, default="")


class AdSignal(Base):
    __tablename__ = "ad_signals"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    source: Mapped[str] = mapped_column(String(200))
    signal: Mapped[str] = mapped_column(Text)
    observed: Mapped[date]


class AdCreative(Base):
    __tablename__ = "ad_creatives"
    __table_args__ = (UniqueConstraint("post_id", "line_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    post_id: Mapped[str] = mapped_column(ForeignKey("posts.id"))
    line_id: Mapped[str] = mapped_column(ForeignKey("ad_lines.id"))
    status: Mapped[str] = mapped_column(String(30), default="pending")
    evidence: Mapped[dict] = mapped_column(JSON)
    remote_id: Mapped[str] = mapped_column(String(200), default="")


class PromotionRule(Base):
    __tablename__ = "ad_promotion_rules"
    platform: Mapped[str] = mapped_column(ForeignKey("accounts.platform"), primary_key=True)
    source_platform: Mapped[str] = mapped_column(String(20), default="", server_default="")
    destination_options: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    line_id: Mapped[str] = mapped_column(ForeignKey("ad_lines.id"))
    daily_cents: Mapped[int]
    selection: Mapped[str] = mapped_column(String(20))
    caption_mode: Mapped[str] = mapped_column(String(20))
    copy_brief: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool]
    revision: Mapped[int]
    since: Mapped[datetime]


class PostPromotion(Base):
    __tablename__ = "ad_post_promotions"
    __table_args__ = (
        UniqueConstraint("source_id", "platform", "variant", name="uq_promotion_source_platform_variant"),
        Index("ix_ad_post_promotions_due", "status", "next_attempt"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    source_id: Mapped[str] = mapped_column(ForeignKey("posts.id"))
    source_digest: Mapped[str] = mapped_column(String(64))
    variant: Mapped[str] = mapped_column(String(16))
    platform: Mapped[str] = mapped_column(ForeignKey("ad_promotion_rules.platform"))
    revision: Mapped[int]
    line_id: Mapped[str] = mapped_column(ForeignKey("ad_lines.id"))
    post_id: Mapped[str | None] = mapped_column(ForeignKey("posts.id"))
    creative_id: Mapped[str | None] = mapped_column(ForeignKey("ad_creatives.id"))
    status: Mapped[str] = mapped_column(String(20), default="queued")
    detail: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt: Mapped[datetime] = mapped_column(default=now)
    created_at: Mapped[datetime] = mapped_column(default=now)


class PlatformAd(Base):
    """One ad in a connected ad account, whoever made it: what it shows, where it runs and its latest status."""

    __tablename__ = "platform_ads"
    __table_args__ = (UniqueConstraint("network", "account", "remote_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    network: Mapped[str] = mapped_column(String(20))
    account: Mapped[str] = mapped_column(String(100))
    remote_id: Mapped[str] = mapped_column(String(200))
    # The registered line holding the ad. Ads in other ad sets or campaigns of the account have none.
    line_id: Mapped[str | None] = mapped_column(ForeignKey("ad_lines.id"))
    platform: Mapped[str] = mapped_column(String(20), default="")
    group_id: Mapped[str] = mapped_column(String(200), default="")  # Ad set, ad group, line item or campaign
    group_name: Mapped[str] = mapped_column(String(300), default="")
    name: Mapped[str] = mapped_column(String(300), default="")
    status: Mapped[str] = mapped_column(String(60), default="")  # The platform's own words
    state: Mapped[str] = mapped_column(String(20), default="")  # active, review, paused, rejected, ended or other
    text: Mapped[str] = mapped_column(Text, default="")
    preview_url: Mapped[str] = mapped_column(Text, default="")
    post_ref: Mapped[str] = mapped_column(String(300), default="")  # The platform post the ad promotes
    post_url: Mapped[str] = mapped_column(Text, default="")
    # The Studio ad it delivers, and the Studio post it promotes even when the ad was made in an ads manager.
    creative_id: Mapped[str | None] = mapped_column(ForeignKey("ad_creatives.id"))
    post_id: Mapped[str | None] = mapped_column(ForeignKey("posts.id"))
    seen_at: Mapped[datetime | None]  # Last listed among the account's current ads


class PlatformAdDay(Base):
    """One ad's delivery on one day. Interaction counts are None where the platform doesn't report them."""

    __tablename__ = "platform_ad_days"
    ad_id: Mapped[str] = mapped_column(ForeignKey("platform_ads.id"), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)
    spend: Mapped[int]
    impressions: Mapped[int]
    clicks: Mapped[int]
    conversions: Mapped[float]
    website_clicks: Mapped[int | None]
    engagements: Mapped[int | None]
    reactions: Mapped[int | None]
    comments: Mapped[int | None]
    shares: Mapped[int | None]
    saves: Mapped[int | None]
    video_views: Mapped[int | None]


class AdAccountSync(Base):
    """How far each ad account's per-ad results reach, and why the last read failed."""

    __tablename__ = "ad_account_syncs"
    network: Mapped[str] = mapped_column(String(20), primary_key=True)
    account: Mapped[str] = mapped_column(String(100), primary_key=True)
    through: Mapped[date | None] = mapped_column(Date)
    attempted_at: Mapped[datetime | None]
    error: Mapped[str] = mapped_column(Text, default="")
    listed_at: Mapped[datetime | None]  # Last complete list of the account's current ads
    list_error: Mapped[str] = mapped_column(Text, default="")
    audiences_at: Mapped[datetime | None]  # Last read of the account's audiences and its lines' targeting
    audiences_error: Mapped[str] = mapped_column(Text, default="", server_default="")  # What that read couldn't get


class AdTarget(Base):
    """Something an ad set can target, as the ad platform describes it.

    Either an audience saved in an ad account (`saved`, with its whole targeting, or `custom`: a customer
    list, website visitors or a lookalike), or one option from the platform's own catalogue of places,
    industries, job titles and interests. Studio only sends a platform an option it has read from it.
    """

    __tablename__ = "ad_targets"
    __table_args__ = (UniqueConstraint("network", "account", "kind", "remote_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    network: Mapped[str] = mapped_column(String(20))
    account: Mapped[str] = mapped_column(String(100), default="")  # Empty for catalogue options
    kind: Mapped[str] = mapped_column(String(30))
    remote_id: Mapped[str] = mapped_column(String(200))
    name: Mapped[str] = mapped_column(String(300), default="")
    detail: Mapped[str] = mapped_column(String(300), default="")  # Its type, or where it sits in the catalogue
    size: Mapped[int | None]  # People it reaches, where the platform estimates it
    spec: Mapped[dict] = mapped_column(JSON, default=dict)  # A saved audience's targeting; a place's type
    usable: Mapped[bool] = mapped_column(default=True)  # False while the platform can't deliver to it
    seen_at: Mapped[datetime] = mapped_column(default=now)


class AdLineRequest(Base):
    """A test line Studio was asked to create on an ad platform, recorded before anything is sent."""

    __tablename__ = "ad_line_requests"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    key: Mapped[str] = mapped_column(String(64), unique=True)  # The same request in one week is made once
    platform: Mapped[str] = mapped_column(ForeignKey("accounts.platform"))
    network: Mapped[str] = mapped_column(String(20))
    account: Mapped[str] = mapped_column(String(100))
    spec: Mapped[dict] = mapped_column(JSON)  # What was asked for
    plan: Mapped[dict] = mapped_column(JSON, default=dict)  # Its name, what it targets and why
    state: Mapped[str] = mapped_column(String(20), default="sending")  # sending, created, refused or uncertain
    remote_id: Mapped[str] = mapped_column(String(100), default="")
    line_id: Mapped[str | None] = mapped_column(ForeignKey("ad_lines.id"))
    detail: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(default=now)


class AdMedia(Base):
    """A Studio asset's copy on an ad platform, sent once and shown by every ad that uses the asset.

    Kept here and not in the asset's tags: a tag is part of what a reviewer approves, so writing one
    would undo the approval of every post that shows the asset.
    """

    __tablename__ = "ad_media"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    network: Mapped[str] = mapped_column(String(20))
    account: Mapped[str] = mapped_column(String(100))
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), index=True)
    checksum: Mapped[str] = mapped_column(String(64))  # The exact file sent
    remote_id: Mapped[str] = mapped_column(String(200))
    ready: Mapped[bool] = mapped_column(default=False)  # False while the platform is still preparing it
    created_at: Mapped[datetime] = mapped_column(default=now)


class TargetingAdvice(Base):
    """Targeting the weekly review wants tried that Studio can't set up itself.

    Either an audience to create in the ad account (a customer or company list, website visitors, a
    lookalike), or a test line to create on a platform where Studio can't create one. An administrator
    sets it up on the ad platform and says so in Studio. The next review finds it ready to test.
    """

    __tablename__ = "ad_targeting_advice"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    platform: Mapped[str] = mapped_column(ForeignKey("accounts.platform"))
    kind: Mapped[str] = mapped_column(String(20))  # audience or line
    name: Mapped[str] = mapped_column(String(150))  # What to call it on the platform
    audience: Mapped[str] = mapped_column(String(40), default="general")
    location: Mapped[str] = mapped_column(String(200), default="")
    spec: Mapped[dict] = mapped_column(JSON, default=dict)  # Who, where, who to leave out, and what to build it from
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="open")  # open, added or dismissed
    line_id: Mapped[str | None] = mapped_column(ForeignKey("ad_lines.id"))  # The test line an administrator registered for it
    actor: Mapped[str] = mapped_column(String(200), default="")
    reviewer: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(default=now)
    closed_at: Mapped[datetime | None]
