"""Select published posts and prepare campaign-specific ad drafts."""

import re
from datetime import timedelta

from sqlalchemy import func, select

from social.db import now
from social.facts import Facts, active, content_digest
from social.models import FactSheet, MediaCampaign, MediaJob, Post, PostAvailability
from social.publishing.delivery_privacy import requires_simulation
from social.publishing.lifecycle import lock_post
from social.reporting.analytics import engagement_rate, published_with_metrics
from social.storage import load_assets

from ..audiences import AUDIENCES, listed
from ..data import audit
from ..platforms import PAID_ONLY

NOT_CARRIED = ("This line doesn't run the post's Studio campaign. Add the campaign with Change campaigns "
               "on the Advertising lines tab, or choose another line.")


def post_id(db, p):
    available = db.get(PostAvailability, p.id)
    if available and available.state == "unavailable":
        return ""
    if p.platform == "tiktok":
        public = available.public_ids if available else []
        return str(public[0]) if len(public) == 1 and str(public[0]).isdigit() else ""
    return p.remote_id or ""


def eligible(db, p, at, *, require_cta=True):
    if p.ad_only or p.dry_run or p.simulation_only or p.status != "published" or not post_id(db, p):
        return False
    facts = Facts.model_validate(db.get(FactSheet, p.facts_id).document)
    selected = [f for f in facts.facts if f.id in p.fact_ids]
    if facts.demo_only or not selected or not all(active(f, at) for f in selected):
        return False
    if require_cta and not (
        re.search(
            r"https://|\b(contact|request|visit|learn more|book|explore|ask|discover)\b", p.caption, re.I
        )
    ):
        return False
    assets = load_assets(db, p.asset_ids)
    return bool(
        assets
        and all(
            a
            and a.rights
            and not a.removed_at
            and not a.demo_only
            and (not a.rights_expire_at or a.rights_expire_at > at)
            and (
                p.platform != "facebook"
                or not a.media["mime"].startswith("image/")
                or 0 < a.media.get("bytes", 0) < 8 * 1024 * 1024
            )
            for a in assets
        )
    )


def require_available_source(db, p):
    key = (p.style_tags or {}).get("source_post_id") if p.ad_only else p.id
    if key:
        from .promotion_content import withdrawn_sources

        if db.scalar(withdrawn_sources().where(Post.id == key)):
            raise ValueError("The original Studio post was deleted or is unavailable on its platform.")


def candidates(db, at=None):
    at = at or now()
    query = published_with_metrics().where(
        Post.published_at.between(at - timedelta(days=7), at - timedelta(days=3)), Post.dry_run.is_(False)
    )
    rows = []
    for p, m in db.execute(query):
        if not m or m.simulated or m.metrics.get("unavailable") or not eligible(db, p, at):
            continue
        rate = engagement_rate(m.metrics)
        if rate is not None:
            rows.append(
                dict(post_id=p.id, platform=p.platform, campaign=p.campaign, rate=rate, metrics=m.metrics)
            )
    return sorted(rows, key=lambda r: (-r["rate"], r["platform"], r["post_id"]))


def candidate_groups(db):
    from ..reporting.ad_results import _studio_preview, _title, content_keys

    measured = candidates(db)
    posts = {p.id: p for p in db.scalars(select(Post).where(Post.id.in_([c["post_id"] for c in measured])))}
    keys, _ = content_keys(db, posts.values())
    groups = {}
    for candidate in measured:
        post = posts[candidate["post_id"]]
        key = keys[post.id]
        if key not in groups:
            groups[key] = {"post": post, "title": _title(post), "rate": candidate["rate"],
                           "preview": _studio_preview(db, post), "sources": []}
        groups[key]["sources"].append(candidate)
    return list(groups.values())


def promotion_source(db, choice, line, *, match_platform):
    if not choice.startswith("content/"):
        source = db.get(Post, choice)
        if source is None:
            raise ValueError("Choose an existing Studio source post.")
        return source
    member = choice.removeprefix("content/")
    for group in candidate_groups(db):
        if any(c["post_id"] == member for c in group["sources"]):
            for c in group["sources"]:
                post = db.get(Post, c["post_id"])
                if (not match_platform or post.platform == line.platform) and carries(db, line, post):
                    return post
            raise ValueError("This content has no eligible source for the selected advertising line.")
    raise ValueError("This recommendation has expired. Refresh the promotion candidates.")


def written_audience(p):
    """The audience an ad's copy speaks to. Posts and ads for everyone are general."""
    return ((p.style_tags or {}).get("audience") or "general") if p.ad_only else "general"


def audience_fits(line, p):
    """An ad written for one audience doesn't go to a line that targets another."""
    wrote = written_audience(p)
    return wrote == line.audience or "general" in (wrote, line.audience) or wrote not in AUDIENCES


def from_studio_post(db, source, actor, destination=None, *, asset_id=None, settings=None, audience="general"):
    from social.publishing.pipeline import draft

    lock_post(db, source)
    db.refresh(source)
    if source.ad_only or source.status == "deleted":
        raise ValueError("Choose a current social post to create an ad draft.")
    audience = listed(audience or "general")
    destination = destination or source.platform
    if destination != source.platform and destination not in PAID_ONLY:
        raise ValueError("Choose this post's platform or a listed ad destination.")
    assets = load_assets(db, source.asset_ids)
    if not assets or any(asset is None or asset.removed_at for asset in assets):
        raise ValueError("The source post needs its original Studio media.")
    if asset_id and asset_id not in source.asset_ids:
        raise ValueError("Select media attached to this Studio post.")
    source_version = content_digest(source, assets)
    # Each audience gets its own ad of the post. An ad for everyone is any that names no listed audience.
    wrote = func.coalesce(Post.style_tags["audience"].as_string(), "general")
    specific = [a for a in AUDIENCES if a != "general"]
    existing = db.scalar(
        select(Post).where(
            Post.ad_only.is_(True), Post.status != "deleted",
            Post.platform == destination,
            Post.style_tags["studio_ad"].as_boolean().is_(True),
            Post.style_tags["automatic_promotion"].as_string().is_(None),
            Post.style_tags["source_post_id"].as_string() == source.id,
            Post.style_tags["source_version"].as_string() == source_version,
            Post.style_tags["source_asset_id"].as_string() == (asset_id or None),
            wrote.not_in(specific) if audience == "general" else wrote == audience,
        )
    )
    if existing:
        return existing
    if asset_id:
        assets = [a for a in assets if a.id == asset_id]
    if destination in PAID_ONLY:
        from .console import prepare_media

        assets = prepare_media(db, settings, destination, assets)
    post = draft(db, destination, source.campaign, [a.id for a in assets], source.facts_id,
                 source.product, source.kind, commit=False, ad_only=True)
    post.style_tags = post.style_tags | {"source_post_id": source.id, "source_version": source_version}
    if destination in PAID_ONLY:
        post.style_tags = post.style_tags | {"source_caption": source.caption, "source_platform": source.platform}
    if asset_id:
        post.style_tags = post.style_tags | {"source_asset_id": asset_id}
    if audience != "general":
        post.style_tags = post.style_tags | {"audience": audience}
    post.simulation_only = requires_simulation(db, source)
    post.prompted_by, post.prompted_by_label = source.prompted_by, source.prompted_by_label
    # The draft keeps the source's media and facts but gets its own ad copy: the worker writes it
    # for people who don't follow Tudelu, then runs the checks.
    audit(db, actor, "studio_ad_draft", post.id, {"source_post_id": source.id, "audience": audience})
    db.commit()
    return post


def campaign_membership(db, posts):
    """An ad made from a social post inherits the campaign that generated the post."""
    post_sources = {}
    for post in posts:
        source = (post.style_tags or {}).get("source_post_id") if post.ad_only else None
        post_sources[post.id] = source or post.id
    owners = {}
    for post_id, campaign_id in db.execute(
        select(MediaJob.post_id, MediaJob.campaign_id).where(
            MediaJob.post_id.in_(post_sources.keys() | set(post_sources.values())), MediaJob.campaign_id.is_not(None)
        )
    ):
        owners.setdefault(post_id, set()).add(campaign_id)
    return {key: owners.get(key, set()) | owners.get(source, set()) for key, source in post_sources.items()}


def carries(db, line, post, campaigns=None):
    """Whether the line runs ads from the post's Studio campaign.

    `campaigns` is the post's entry from campaign_membership, when the caller already has it.
    """
    if not line.campaign_ids:
        return True
    campaigns = campaign_membership(db, [post])[post.id] if campaigns is None else campaigns
    if campaigns:
        return bool(campaigns & set(line.campaign_ids))
    if post.ad_only and (post.style_tags or {}).get("studio_ad") and not (
        post.platform in PAID_ONLY and post.style_tags.get("source_post_id")
    ):
        return True  # An ad written straight from an idea belongs to no campaign.
    # Older posts carry only the campaign's name. A name shared by two campaigns can't be placed.
    named = db.scalars(select(MediaCampaign.id).where(MediaCampaign.name == post.campaign)).all()
    return len(named) == 1 and named[0] in line.campaign_ids
