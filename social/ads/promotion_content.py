"""Choose one automatic promotion for each piece of Studio content going to an advertiser."""

from collections import defaultdict

from sqlalchemy import func, or_, select
from sqlalchemy.orm import aliased

from ..db import now
from ..facts import Facts, content_digest, headline
from ..models import FactSheet, Post
from ..security import digest
from ..storage import load_assets
from . import console
from .ad_results import _studio_preview, _title, content_keys
from .data import audit
from .models import AdCreative, AdLine, PlatformAd, PostPromotion, PromotionRule
from .platforms import PAID_ONLY


class DuplicatePlacement(ValueError):
    """An existing advertiser placement reserved this creative."""


def destination_lines(line):
    query = select(AdLine.id).where(AdLine.network == line.network, AdLine.account == line.account)
    # Google Search and YouTube are distinct destinations in the same advertiser account.
    if line.platform in {"google", "youtube"}:
        query = query.where(AdLine.platform == line.platform)
    return query


def attempted(row):
    return bool(
        row
        and (
            row.remote_id
            or row.status in {"sending", "uncertain", "active", "paused"}
            or row.evidence.get("media_in_progress")
            or row.evidence.get("meta_stage") == "creating_ad"
        )
    )


def creative_signature(db, post, assets):
    from .trafficking import landing_page

    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    if post.platform in PAID_ONLY:
        fields = console.fields(post, facts)
    else:
        fields = {"caption": [post.caption], "headline": [headline(post.parts or []) or ""]}
    text = {k: [" ".join(v.split()).casefold() for v in values] for k, values in fields.items()}
    media = []
    if post.platform in console.SEARCH:
        # Search serves interchangeable text assets. Reference files and text asset order are immaterial.
        text = {k: sorted(values) for k, values in text.items()}
    else:
        for a in assets:
            if not a:
                return None
            original = (a.media.get("embedded_provenance") or {}).get("derived_from", "")
            marked = (a.tags.get("rendition") or {}).get("purpose") == "embedded_video_disclosure"
            media.append(original.removeprefix("urn:sha256:") if marked and original else a.checksum)
    return digest([text, media, landing_page(facts, post.fact_ids, now())])


def reserve_creative(db, row, line, post, assets):
    """Reserve the actual ad content under the policy lock before uploading or submitting it."""
    if line.pool != "core":
        return
    signature = creative_signature(db, post, assets)
    if not signature:
        raise ValueError("The ad media is unavailable for content comparison.")
    if row.evidence.get("placement_signature") == signature:
        return
    others = db.execute(
        select(AdCreative, Post, PostPromotion.status)
        .join(Post, Post.id == AdCreative.post_id)
        .outerjoin(PostPromotion, PostPromotion.creative_id == AdCreative.id)
        .where(
            AdCreative.line_id.in_(destination_lines(line)),
            AdCreative.id != row.id,
            AdCreative.status != "superseded",
        )
    )
    for other, previous, job_status in others:
        existing = other.evidence.get("placement_signature")
        if not attempted(other) and (not existing or job_status == "cancelled"):
            continue
        if not existing:
            previous_assets = load_assets(db, previous.asset_ids)
            if any(a is None for a in previous_assets) or other.evidence.get("digest") != content_digest(
                previous, previous_assets
            ):
                continue
            existing = creative_signature(db, previous, previous_assets)
        if existing == signature:
            raise DuplicatePlacement(f"Creative {other.id} already uses this ad content on this advertiser.")
    row.evidence = row.evidence | {"placement_signature": signature}


class PlacementHistory:
    """Read under the existing advertising policy lock before reserving or sending a placement."""

    def __init__(self, db, line):
        lines = destination_lines(line)
        paid = aliased(Post)
        jobs = db.execute(
            select(PostPromotion, Post, AdCreative, paid.status, PromotionRule)
            .join(Post, Post.id == PostPromotion.source_id)
            .outerjoin(AdCreative, AdCreative.id == PostPromotion.creative_id)
            .outerjoin(paid, paid.id == PostPromotion.post_id)
            .join(PromotionRule, PromotionRule.platform == PostPromotion.platform)
            .where(PostPromotion.line_id.in_(lines))
            .order_by(PostPromotion.created_at, PostPromotion.id)
        ).all()
        manual = db.execute(
            select(AdCreative, Post)
            .join(Post, Post.id == AdCreative.post_id)
            .where(
                AdCreative.line_id.in_(lines),
                AdCreative.status != "superseded",
                AdCreative.evidence["automatic_promotion"].as_string().is_(None),
            )
            .order_by(AdCreative.id)
        ).all()
        imported = (
            select(Post)
            .join(PlatformAd, PlatformAd.post_id == Post.id)
            .where(
                PlatformAd.network == line.network,
                PlatformAd.account == line.account,
                PlatformAd.creative_id.is_(None),
            )
        )
        if line.platform in {"google", "youtube"}:
            imported = imported.where(
                or_(PlatformAd.line_id.in_(lines), PlatformAd.platform == line.platform)
            )
        reported = db.scalars(imported).all()
        posts = [p for _, p, *_ in jobs] + [p for _, p in manual] + reported
        self.keys, _ = content_keys(db, posts)
        self.manual = defaultdict(list)
        for post in reported:
            self.manual[self.keys[post.id]].append("advertiser account")
        for row, post in sorted(manual, key=lambda item: not attempted(item[0])):
            self.manual[self.keys[post.id]].append(row.id)
        self.owners = {}
        self.sources = {}
        self.started = set()
        self.duplicates = []

        def priority(item):
            job, _, row, status, rule = item
            return (
                not (attempted(row) or job.status == "launched"),
                not (rule.enabled and rule.line_id == job.line_id and rule.revision == job.revision),
                not (row and row.status == "reviewed"),
                status != "approved",
            )

        for item in sorted(jobs, key=priority):
            job, post, row, _, rule = item
            sent = attempted(row) or job.status == "launched"
            if not sent and (job.status == "cancelled" or not rule.enabled or rule.revision != job.revision):
                continue
            content = self.keys[post.id]
            if sent:
                self.started.add(content)
            representative = self.sources.setdefault(content, job)
            owner = (
                self.owners.setdefault((content, job.variant), job)
                if sent or representative.source_id == job.source_id
                else representative
            )
            if not sent and owner.id != job.id and job.status in {"held", "queued"}:
                self.duplicates.append((job, owner))

    def consolidate(self, db):
        for job, owner in self.duplicates:
            job.status = "cancelled"
            job.detail = f"Grouped with promotion {owner.id} for the same content on this advertiser."
            audit(db, "automatic promotion", "post_promotion_grouped", job.id, {"promotion": owner.id})

    def conflict(self, job):
        key = self.keys[job.source_id]
        if key in self.manual:
            return "This content already has a separately managed promotion on this advertiser."
        representative = self.sources.get(key)
        if representative and representative.source_id != job.source_id:
            return f"Promotion {representative.id} already represents this content on this advertiser."
        owner = self.owners.get((key, job.variant))
        if owner and owner.id != job.id:
            return f"Promotion {owner.id} already represents this content on this advertiser."
        return ""


def check_manual_placement(db, line, post, row):
    if line.pool != "core" or (post.ad_only and not (post.style_tags or {}).get("source_post_id")):
        return
    history = PlacementHistory(db, line)
    key = content_keys(db, [post])[0][post.id]
    manual = history.manual.get(key, [])
    if (
        (manual and (not row or manual[0] != row.id))
        or key in history.started
        or (not row and key in history.sources)
    ):
        raise ValueError(
            "This content already has a promotion on this advertiser. Open its existing placement."
        )


# A promotion still to launch, held for a correction, or whose line was deleted mid-delivery.
PENDING = ("queued", "held", "unconfirmed")


def promotion_queue(db):
    """How many automatic promotions are still pending, and how many of those need a correction or a check."""
    counts = dict(db.execute(select(PostPromotion.status, func.count()).where(PostPromotion.status.in_(PENDING))
                             .group_by(PostPromotion.status)).all())
    return {"pending": sum(counts.values()), "held": sum(n for status, n in counts.items() if status != "queued")}


def recent_groups(db, finished=30):
    """Automatic promotions grouped by content: every one still pending, and the latest that launched or stopped.

    Groups needing a correction come first, then those waiting to launch, then the most recent.
    """
    query = (
        select(PostPromotion, Post, AdCreative.remote_id, AdCreative.status)
        .join(Post, Post.id == PostPromotion.source_id)
        .outerjoin(AdCreative, AdCreative.id == PostPromotion.creative_id)
        .order_by(PostPromotion.created_at.desc(), PostPromotion.id)
    )
    rows = db.execute(query.where(PostPromotion.status.in_(PENDING))).all()
    rows += db.execute(query.where(PostPromotion.status.not_in(PENDING)).limit(finished)).all()
    if not rows:
        return []
    campaigns = {p.campaign for _, p, _, _ in rows}
    posts = db.scalars(
        select(Post)
        .where(Post.campaign.in_(campaigns), Post.ad_only.is_(False), Post.status == "published")
        .order_by(Post.platform, Post.id)
    ).all()
    keys, _ = content_keys(db, posts + [p for _, p, _, _ in rows])
    groups = {}
    for job, post, remote, status in rows:
        group = groups.setdefault(keys[post.id], {"key": keys[post.id], "post": post, "sources": {}, "placements": [],
                                                  "pending": [], "finished": [], "latest": job.created_at})
        group["sources"][post.id] = post
        group["placements"].append((job, remote, status))
        group["pending" if job.status in PENDING else "finished"].append((job, remote, status))
        group["latest"] = max(group["latest"], job.created_at)
    for post in posts:
        if keys[post.id] in groups:
            groups[keys[post.id]]["sources"][post.id] = post
    for group in groups.values():
        group["held"] = sum(job.status != "queued" for job, *_ in group["pending"])
        group["title"] = _title(group["post"])
        group["preview"] = _studio_preview(db, group["post"], *group["sources"].values())
    return sorted(groups.values(), key=lambda g: (-g["held"], -len(g["pending"]), -g["latest"].timestamp()))
