"""Paid post selection, shared media review, and platform-specific promotion preparation."""

import re
from datetime import timedelta

from sqlalchemy import func, select

from ..analytics import engagement_rate, published_with_metrics
from ..db import now
from ..delivery_privacy import requires_simulation
from ..facts import Facts, active, content_digest
from ..gate import evaluate
from ..lifecycle import lock_post
from ..models import Account, CheckResult, Control, FactSheet, MediaCampaign, MediaJob, Post, PostAvailability
from ..monitoring import alert
from ..recovery import paid_review_reasons
from ..storage import load_assets
from . import linkedin, meta_promotions
from .audiences import AUDIENCES, listed, readers
from .data import audit, locked_policy, policy, require_registered
from .models import AdCreative, AdEvent, AdLine
from .platforms import PAID_ONLY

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
    from .ad_results import _studio_preview, _title, content_keys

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
    from ..pipeline import draft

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


def propose(db, line, p, actor, *, promotion=None):
    locked_policy(db)
    require_registered(db, line)
    require_available_source(db, p)
    if p.platform != (promotion.platform if promotion else line.platform):
        raise ValueError("Select a post for the line's platform.")
    if not p.ad_only and line.platform in PAID_ONLY:
        # A video posted to the YouTube channel isn't boosted in place: its ad is written and reviewed first.
        raise ValueError("Create an ad from this post first. This destination takes a reviewed ad draft.")
    studio_ad = p.ad_only and (p.style_tags or {}).get("studio_ad")
    if promotion:
        if promotion.post_id != p.id or promotion.line_id != line.id:
            raise ValueError("Automatic promotion destination changed.")
    elif not carries(db, line, p):
        raise ValueError(NOT_CARRIED)
    elif not audience_fits(line, p):
        raise ValueError(
            f"This ad is written for {readers(written_audience(p))}, and the line targets "
            f"{readers(line.audience)}. Choose a line with that audience, or create the ad again for this "
            "line's audience."
        )
    if p.ad_only:
        if requires_simulation(db, p):
            raise ValueError("This Studio post is marked for internal use.")
        if studio_ad and line.pool != "core":
            raise ValueError("Choose a core advertising line for this Studio ad.")
        if p.platform in PAID_ONLY and p.status != "approved":
            raise ValueError("Approve the console ad's copy and media in Studio first.")
        if (not studio_ad and line.pool not in {"test", "event"}) or p.status not in {"approved", "awaiting_review"}:
            raise ValueError("Complete the ad-only creative checks first.")
    elif promotion:
        if not eligible(db, p, now(), require_cta=False):
            raise ValueError("This published post is no longer eligible for promotion.")
    elif p.id not in {c["post_id"] for c in candidates(db)}:
        raise ValueError("Select an eligible measured post.")
    evidence = {
        "digest": content_digest(p, load_assets(db, p.asset_ids)),
        "origin": "dark" if p.ad_only else "organic",
        "attribution": "paid UTM or blended",
    }
    if promotion:
        evidence["automatic_promotion"] = promotion.id
    existing = db.scalar(select(AdCreative).where(AdCreative.post_id == p.id, AdCreative.line_id == line.id))
    if not promotion and not (existing and existing.evidence.get("automatic_promotion")):
        from .promotion_content import check_manual_placement

        check_manual_placement(db, line, p, existing)
    if existing:
        if promotion and existing.evidence.get("automatic_promotion") != promotion.id:
            raise ValueError("This post already has a separately managed promotion on the destination.")
        if existing.evidence.get("digest") != evidence["digest"]:
            if existing.status not in {"pending", "held", "reviewed"}:
                raise ValueError("This creative has a delivery record. Prepare a new Studio ad for changed content.")
            existing.evidence, existing.status = evidence, "pending"
            audit(db, actor, "creative_proposed", existing.id)
        return existing
    row = AdCreative(post_id=p.id, line_id=line.id, evidence=evidence)
    db.add(row)
    db.flush()
    audit(db, actor, "creative_proposed", row.id)
    return row


def review(db, settings, row, actor):
    locked_policy(db)
    db.refresh(row)
    require_registered(db, db.get(AdLine, row.line_id))
    p = db.get(Post, row.post_id)
    if row.status not in ("pending", "held", "reviewed"):
        raise ValueError("This creative already has a delivery attempt.")
    if not p.ad_only and not eligible(db, p, now(), require_cta=not row.evidence.get("automatic_promotion")):
        raise ValueError("Post rights, offer or availability changed.")
    live = settings.ai_mode == "live"
    assets = load_assets(db, p.asset_ids)
    checks = recent_checks(db, p, assets, live)
    reused = checks is not None
    if not reused:
        checks, assets = evaluate(db, settings, p, live=live)
    failed = [c.name for c in checks if not c.passed]
    paid = paid_checks(db, p, db.get(AdLine, row.line_id), assets)
    if content_digest(p, assets) != row.evidence["digest"]:
        paid.append("content_changed")
    failed.extend(paid)
    row.status = "held" if failed else "reviewed"
    row.evidence = row.evidence | {
        "reviewed_by": actor, "failed": failed, "reasons": paid_review_reasons(checks, paid),
        "review_mode": settings.ai_mode, "checks_reused": reused,
    }
    audit(db, actor, "creative_review", row.id, {"failed": failed, "checks_reused": reused})
    db.commit()
    return row


def hold_reasons(row):
    """Why the paid review held this ad, in words. Reviews before reasons were saved give each check's title."""
    from ..recovery import PAID_CHECKS, check_title

    return row.evidence.get("reasons") or [
        PAID_CHECKS.get(name) or check_title(name) for name in row.evidence.get("failed", [])]


def held_message(row):
    """The hold in one message, for the promotion queue and the experiment log."""
    return ("The paid-use review held this ad. " + " ".join(
        r if r.endswith((".", "?", "!", "…")) else r + "." for r in hold_reasons(row)))[:500]


def paid_holds(db, post):
    """This post's ads that the paid-use review is holding, with why, for the post page."""
    rows = db.scalars(select(AdCreative).where(AdCreative.post_id == post.id, AdCreative.status == "held")
                      .order_by(AdCreative.id)).all()
    return [{"line": db.get(AdLine, row.line_id), "reasons": hold_reasons(row),
             "promotion": bool(row.evidence.get("automatic_promotion"))} for row in rows]


# How long the checks Studio ran on an approved ad draft stand in for the paid review's own.
RECENT_CHECKS = timedelta(hours=1)


def recent_checks(db, p, assets, live):
    """The passing checks Studio has just run on this unchanged ad draft, or None.

    Studio checks a paid draft (caption review, visual and audio checks included) when it writes it, and
    the paid review runs straight after. Asking the AI reviewers the same question twice only adds a
    second chance of a different answer, so an ad held by the second run would pass on a recheck with
    nothing changed. The paid review's own checks and the content digest still run every time.
    """
    if not p.ad_only or p.status != "approved" or None in assets or p.approved_digest != content_digest(p, assets):
        return None
    run = db.scalar(select(CheckResult.run_id).where(CheckResult.post_id == p.id)
                    .order_by(CheckResult.id.desc()).limit(1))
    checks = db.scalars(select(CheckResult).where(CheckResult.post_id == p.id, CheckResult.run_id == run)).all()
    names = {c.name for c in checks}
    ready = next((c for c in checks if c.name == "live_readiness"), None)
    if (not ready or (ready.details or {}).get("live") is not live or not {"model_review", "vision_review"} <= names
            or not all(c.passed for c in checks) or min(c.created_at for c in checks) < now() - RECENT_CHECKS):
        return None
    return checks


def paid_checks(db, p, line, assets):
    failed = []
    source = p
    seen = set()
    while source and source.id not in seen:
        if requires_simulation(db, source):
            failed.append("simulation_only")
            break
        seen.add(source.id)
        source_id = (source.style_tags or {}).get("source_post_id")
        source = db.get(Post, source_id) if source_id else None
    if p.status == "deleted":
        failed.append("deleted_post")
    if p.platform in PAID_ONLY:
        from ..asset_edit import ancestry

        assets, missing = ancestry(db, assets)
        if missing:
            failed.append("missing_source_media")
    for asset in assets:
        if (
            asset.removed_at
            or asset.rights == "not_public"
            or (asset.rights_expire_at and asset.rights_expire_at <= now())
        ):
            failed.append("paid_media_rights")
        if asset.tags.get("commercial_music_restricted") or (
            asset.tags.get("music") and not asset.tags.get("business_audio_license")
        ):
            failed.append("business_audio_license")
    if line and line.event_id:
        event = db.get(AdEvent, line.event_id)
        if not p.ad_only or not event or event.status != "confirmed" or event.ends < now().date():
            failed.append("event_eligibility")
        else:
            if event.name.casefold() in p.caption.casefold() or re.search(
                r"\b(official (partner|sponsor)|sponsored by|in partnership with)\b", p.caption, re.I
            ):
                failed.append("event_affiliation")
            booth = re.search(r"\bbooth\s*(?:no\.?\s*)?#?([\w-]+)", p.caption, re.I)
            if booth:
                facts = Facts.model_validate(db.get(FactSheet, p.facts_id).document)
                supported = any(
                    f.id in p.fact_ids and active(f, now()) and booth.group().casefold() in f.text.casefold()
                    for f in facts.facts
                )
                if not event.details.get("exhibiting") or not supported:
                    failed.append("unverified_booth")
    return sorted(set(failed))


def existing_payload(db, api, p, line):
    ext = post_id(db, p)
    if not ext:
        raise ValueError("The post has no confirmed public platform ID.")
    if p.platform == "facebook":
        return {"object_story_id": ext}
    if p.platform == "instagram":
        eligibility = api.request("GET", "/" + ext, params={"fields": "boost_eligibility_info"})
        if eligibility.get("boost_eligibility_info", {}).get("eligible_for_boost") is not True:
            raise ValueError("Instagram has not confirmed boost eligibility.")
        return {
            "source_instagram_media_id": ext,
            "instagram_user_id": db.get(Account, "instagram").external_id,
            "object_id": db.get(Account, "facebook").external_id,
        }
    if p.platform == "linkedin":
        if not ext.startswith(("urn:li:ugcPost:", "urn:li:share:")):
            raise ValueError("Expected the published LinkedIn post URN.")
        return {"content": {"reference": ext}}
    if p.platform == "x":
        return {"tweet_ids": ext, "line_item_id": line.report_id}
    if p.platform == "pinterest":
        return {"pin_id": ext, "ad_group_id": line.report_id}
    return {"tiktok_item_id": ext, "identity_type": "TT_USER"}


def delivery_access(db, settings, line, state, *, promotion=None):
    require_registered(db, line)
    if line.platform in PAID_ONLY:
        raise ValueError("Open the reviewed ad content and place it in the advertiser's console.")
    if promotion:
        from .automatic import authorize

        authorize(db, settings, promotion, line)
    elif not meta_promotions.enabled(settings, line) and not (
        settings.ads_enabled and settings.ads_writes_enabled and state.mode == "managed"
        and state.started and now().date() >= state.started + timedelta(days=14)
    ):
        raise ValueError("Creative delivery needs approved live ad access and budget.")
    if (
        settings.ai_mode != "live" or state.killed or db.get(Control, 1).killed
        or db.get(Account, line.platform, populate_existing=True).paused
        or (not line.active and line.pool != "event")
        or not (state.event_cents if line.pool == "event" else state.monthly_cents)
    ):
        raise ValueError("Creative delivery needs approved live ad access and budget.")


def checked_content(db, settings, row, line, p):
    from . import trafficking

    require_available_source(db, p)
    if p.ad_only:
        if p.status not in {"approved", "awaiting_review"} or (
            row.evidence.get("automatic_promotion") and p.status != "approved"
        ):
            raise ValueError("The ad draft is no longer eligible for paid review.")
        trafficking.flight(db, p, line)
    if row.evidence.get("review_mode") != "live":
        raise ValueError("Approve the live ad checks first.")
    assets = load_assets(db, p.asset_ids)
    if (not p.ad_only and not eligible(db, p, now(), require_cta=not row.evidence.get("automatic_promotion"))
            or content_digest(p, assets) != row.evidence["digest"]):
        raise ValueError("The approved post or its eligibility changed.")
    if p.ad_only:
        if p.simulation_only or any(a.demo_only or a.removed_at for a in assets):
            raise ValueError("This creative contains simulation or removed media.")
        checks, _ = evaluate(db, settings, p, live=True)
        if any(not check.passed for check in checks):
            raise ValueError("Current live ad checks require correction.")
    if paid_checks(db, p, line, assets):
        raise ValueError("Current paid-media rights or event details require review.")
    return assets


def send_linkedin_media(db, settings, row, api, actor):
    """Give LinkedIn a paid-only ad's image or video when it holds no copy for the ad account.

    A step of its own, taken before delivery locks ad changes. It sends nothing for an ad that delivery
    is about to refuse: delivery then says why.
    """
    line, p = db.get(AdLine, row.line_id), db.get(Post, row.post_id)
    if (line.network != "linkedin" or not p.ad_only or row.status != "reviewed" or row.remote_id
            or row.evidence.get("automatic_promotion")):
        return
    assets = load_assets(db, p.asset_ids)
    if (len(assets) != 1 or assets[0] is None or assets[0].demo_only or assets[0].removed_at or p.simulation_only
            or row.evidence.get("review_mode") != "live" or content_digest(p, assets) != row.evidence.get("digest")):
        return
    from . import trafficking

    delivery_access(db, settings, line, policy(db))
    trafficking.flight(db, p, line)
    linkedin.check_sponsored_scope(db, settings)
    linkedin.link_media(db, settings, api, line, assets[0], actor)


def deliver(db, settings, row, api, actor, *, promotion=None):
    """Manual delivery stages a paused ad. A current automatic rule authorizes an active ad."""
    from . import trafficking
    from .promotion_content import check_manual_placement, reserve_creative

    if not promotion:
        send_linkedin_media(db, settings, row, api, actor)
    state = locked_policy(db)
    db.refresh(row)
    line, p = db.get(AdLine, row.line_id), db.get(Post, row.post_id)
    if not promotion and row.evidence.get("automatic_promotion"):
        raise ValueError("Use the automatic promotion queue to manage this delivery.")
    if not promotion:
        check_manual_placement(db, line, p, row)
    if promotion and (row.evidence.get("automatic_promotion") != promotion.id or promotion.creative_id != row.id):
        raise ValueError("The reviewed creative does not belong to this automatic promotion.")
    delivery_access(db, settings, line, state, promotion=promotion)
    if row.status != "reviewed" or row.remote_id:
        raise ValueError("Select a reviewed creative without a previous delivery attempt.")
    assets = checked_content(db, settings, row, line, p)
    reserve_creative(db, row, line, p, assets)
    if p.platform == "tiktok" and not settings.ads_tiktok_identity_id:
        raise ValueError("Select an authorized TikTok ads identity.")
    if p.platform == "x":
        trafficking.verify_x_parent(api, line, active=bool(promotion))
    payload = None if p.ad_only else existing_payload(db, api, p, line)
    budget_options = {"require_active": True} if promotion else {"include_paused": line.pool == "event"}
    if line.network == "linkedin":
        budget_options["linkedin_media"] = [a.media["mime"] for a in assets]
    budget = api.budget(line, **budget_options)
    if budget != line.daily_cents:
        raise ValueError(
            f"Reconcile the destination budget first. Studio has ${line.daily_cents / 100:.2f}/day "
            f"and the destination has ${budget / 100:.2f}/day available."
        )
    video = None
    media_id = None
    if line.network == "linkedin" and p.ad_only:
        linkedin.check_sponsored_scope(db, settings)
    if promotion and p.ad_only:
        if len(assets) != 1:
            raise ValueError("A rewritten paid caption needs a single image or video for this format.")
        trafficking.destination(db, p, line, row)
        if line.network not in {"meta", "pinterest"} or (
            line.network == "pinterest" and assets[0].media["mime"].startswith("video/")
        ):
            media_id = trafficking.promotion_media(db, settings, api, line, db.get(Post, promotion.source_id), assets[0])
    elif line.network == "linkedin" and p.ad_only and len(assets) == 1:
        media_id = linkedin.held_media(db, line, assets[0])  # Sent by the step above
    if line.network == "meta" and p.ad_only and len(assets) == 1 and assets[0].media["mime"].startswith("video/"):
        video = meta_promotions.video_data(db, settings, api, row, line, assets[0])
    row.status = "sending"
    audit(db, actor, "creative_claim", row.id)
    if line.network != "meta":
        db.commit()
    attempted = False
    try:
        # Meta checkpoints the creative immediately before creating the ad.
        state = locked_policy(db)
        db.refresh(line)
        delivery_access(db, settings, line, state, promotion=promotion)
        if p.ad_only:
            trafficking.flight(db, p, line)
            attempted = line.network in {"x", "pinterest"}  # These platforms create a paid-only post first.
            payload = trafficking.dark_payload(db, settings, api, row, line, p, meta_video=video, media_id=media_id)
        attempted = True
        remote = trafficking.create_promotion(db, settings, row, api, p, line, payload, promotion=promotion)
        row.remote_id = remote
        db.commit()  # An interrupted readback can be retried by provider ID.
        locked_policy(db)
        db.refresh(row)
        if row.status == "active":  # An admin already reconciled and launched this exact ad.
            return
        verified, delivery_state = trafficking.read_creative(api, line, remote, active=bool(promotion))
        row.evidence = row.evidence | {"delivery_state": delivery_state}
        row.status = ("active" if promotion else "created_paused") if verified else "uncertain"
        audit(db, actor, "creative_readback", row.id, {"remote": remote, "verified": verified})
        alert(
            db,
            "ad_comments",
            f"Monitor promoted post {p.id} for comments and questions.",
            "ad-comments:" + row.id,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        locked_policy(db)
        db.refresh(row)
        meta_refused = line.network == "meta" and (row.status == "reviewed" or row.evidence.get("meta_stage") in {"rejected", "prepared"})
        if (not attempted or meta_refused or isinstance(exc, linkedin.LinkedInPlacementError)) and not row.remote_id:
            row.status = "reviewed"
            audit(db, actor, "creative_prepare_failed", row.id)
            db.commit()
            raise
        if row.status in {"active", "created_paused"}:
            return
        row.status = "uncertain"
        audit(db, actor, "creative_unverified", row.id)
        db.commit()
        if line.network == "meta" and line.pool == "core":
            raise ValueError("Meta delivery is unconfirmed. Choose Refresh Meta status before retrying.") from None
        raise ValueError("Check the provider for this creative before another delivery attempt.") from None


def control_meta_ad(db, settings, row, api, actor, action, daily_cents=None):
    state = locked_policy(db)
    db.refresh(row)
    line = db.get(AdLine, row.line_id)
    require_registered(db, line)
    if line.network != "meta" or line.pool != "core" or row.status in {"pending", "reviewed", "held"}:
        raise ValueError("Prepare a paused core Meta ad first.")
    auto_pause = (action == "pause_meta" and row.evidence.get("automatic_promotion")
                  and settings.post_promotions_enabled and settings.auth_mode != "dev")
    if action != "refresh_meta" and not (meta_promotions.enabled(settings, line) or auto_pause):
        raise ValueError("Enable META_PROMOTIONS_ENABLED for signed-in Studio admins.")
    if action != "refresh_meta" and (not row.remote_id or row.status not in {"active", "created_paused"}):
        raise ValueError("Refresh Meta status to confirm this promotion first.")
    ad = meta_promotions.read_ad(api, row, line)
    if action == "refresh_meta":
        meta_promotions.record_status(db, row, ad, actor)
        return
    target = {"start_meta": "ACTIVE", "pause_meta": "PAUSED"}[action]
    if ad["status"] != target:
        if ad["status"] not in {"PAUSED", "ACTIVE"}:
            raise ValueError("Meta cannot change delivery for this ad in its current state.")
        if action == "start_meta":
            delivery_access(db, settings, line, state)
            checked_content(db, settings, row, line, db.get(Post, row.post_id))
            if line.daily_cents <= 0 or daily_cents != line.daily_cents or api.budget(line) != daily_cents:
                raise ValueError("The ad set budget changed or is paused. Check the line before starting the ad.")
        # Setting an absolute status on this verified ID is retryable even if the response is lost.
        row.remote_id = str(ad["id"])
        try:
            api.request("POST", "/" + row.remote_id, form={"status": target})
            ad = meta_promotions.read_ad(api, row, line)
            if ad["status"] != target:
                raise ValueError("Status change pending.")
        except (ValueError, KeyError, TypeError):
            row.status = "uncertain"
            row.evidence = row.evidence | {"delivery_state": "UNCONFIRMED"}
            audit(db, actor, "meta_status_unconfirmed", row.id, {"ad": row.remote_id, "requested": target})
            db.commit()
            raise ValueError("Meta has not confirmed the status change. Refresh Meta status in Studio.") from None
        audit(db, actor, action, row.id, {"ad": row.remote_id, "daily_cents": line.daily_cents})
    meta_promotions.record_status(db, row, ad, actor)


def start_test_ad(db, settings, row, api, actor):
    """Start an experiment arm's paused ad. Its line then spends its daily budget until the experiment ends."""
    from urllib.parse import quote

    from . import trafficking

    state = locked_policy(db)
    db.refresh(row)
    line, p = db.get(AdLine, row.line_id), db.get(Post, row.post_id)
    require_registered(db, line)
    if line.pool != "test" or line.network not in {"meta", "linkedin"}:
        raise ValueError("Studio starts experiment ads on Meta and LinkedIn. Start this ad in the ad platform.")
    if row.status != "created_paused" or not row.remote_id:
        raise ValueError("Place the ad on its line, paused, before starting it.")
    delivery_access(db, settings, line, state)
    checked_content(db, settings, row, line, p)
    if api.budget(line) != line.daily_cents:
        raise ValueError("The line's budget changed or the line is off. Check the line before starting its ad.")
    # Claimed like a delivery, so a second request can't start while this one is unanswered.
    row.status, row.evidence = "sending", row.evidence | {"start_asked": True}
    audit(db, actor, "ad_start_claim", row.id, {"ad": row.remote_id})
    db.commit()  # Recorded before the request, so an unanswered one is checked, never sent again blindly.
    try:
        state = locked_policy(db)
        db.refresh(row)
        delivery_access(db, settings, line, state)
        if line.network == "meta":
            api.request("POST", "/" + row.remote_id, form={"status": "ACTIVE"})
        else:
            api.request("POST", f"/adAccounts/{line.account}/creatives/" + quote(row.remote_id, safe=""),
                        headers={"X-RestLi-Method": "PARTIAL_UPDATE"},
                        body={"patch": {"$set": {"intendedStatus": "ACTIVE"}}})
        verified, delivery_state = trafficking.read_creative(api, line, row.remote_id, active=True)
        if not verified:
            raise ValueError("Status change pending.")
        row.status = "active"
        row.evidence = row.evidence | {"delivery_state": delivery_state}
        audit(db, actor, "ad_started", row.id, {"ad": row.remote_id, "daily_cents": line.daily_cents})
        db.commit()
    except Exception:
        db.rollback()
        locked_policy(db)
        db.refresh(row)
        row.status = "uncertain"
        audit(db, actor, "ad_start_unverified", row.id)
        db.commit()
        raise ValueError("The ad platform didn't confirm the ad started. Check it in the ad account.") from None


def event_draft(db, settings, line, source, actor):
    from ..gate import run_gate
    from ..pipeline import draft, generate
    from .events import event_flights

    locked_policy(db)
    require_registered(db, line)
    event = db.get(AdEvent, line.event_id) if line.event_id else None
    flight = next((f for f in event_flights(db, now().date()) if f["id"] == line.event_id), None)
    if not flight or not flight["budget_cents"] or line.network not in flight["targeting"]:
        raise ValueError("A confirmed, funded event flight with verified targeting is required.")
    if not carries(db, line, source):
        raise ValueError(NOT_CARRIED)
    p = draft(
        db,
        line.platform,
        source.campaign,
        source.asset_ids,
        source.facts_id,
        source.product,
        commit=False,
    )
    p.ad_only = True
    p.simulation_only = requires_simulation(db, source)
    p.style_tags = {"origin": "event", "event_id": event.id, "source_post_id": source.id} | (
        {"audience": line.audience} if line.audience != "general" else {}
    )
    db.commit()
    generate(
        db,
        settings,
        p,
        revision_request="Use location-aware wording for "
        + (event.details["city"] or line.location)
        + ". No event names, logos, affiliation claims or booth details without an approved fact.",
    )
    if p.status == "generated":
        run_gate(db, settings, p, live=settings.ai_mode == "live")
    audit(db, actor, "event_draft", p.id, {"event": event.id, "flight": flight})
    return p


def observe_delivery(db, row, api):
    from ..models import Engagement
    from .trafficking import read_creative

    locked_policy(db)
    line = db.get(AdLine, row.line_id, populate_existing=True)
    if line.deleted_at is not None:
        return
    if line.network == "meta" and line.pool == "core":
        db.refresh(row)
        ad = meta_promotions.read_ad(api, row, line)
        meta_promotions.record_status(db, row, ad, "worker")
        paused, provider_state = ad["status"] == "PAUSED", row.evidence["delivery_state"]
    else:
        paused, provider_state = read_creative(api, line, row.remote_id)
    state = str(provider_state).upper()
    if any(word in state for word in ("REJECT", "DISAPPROV", "DENIED")):
        alert(
            db,
            "ad_rejected",
            f"{line.platform} rejected creative {row.id}. Review post {row.post_id}.",
            "ad-rejected:" + row.id + ":" + state,
        )
    if row.status in {"sending", "uncertain"} and paused:
        row.status = "created_paused"
        audit(db, "worker", "creative_reconciled", row.id, {"remote": row.remote_id})
    elif row.status in {"sending", "uncertain"} and row.evidence.get("start_asked") and line.pool == "test":
        # A start whose answer never arrived. The platform's own status settles whether it took.
        if read_creative(api, line, row.remote_id, active=True)[0]:
            row.status = "active"
            audit(db, "worker", "ad_started", row.id, {"ad": row.remote_id, "reconciled": True})
    latest = db.scalar(
        select(Engagement)
        .where(Engagement.post_id == row.post_id, Engagement.simulated.is_(False))
        .order_by(Engagement.fetched_at.desc())
        .limit(1)
    )
    metrics = (latest.metrics or {}) if latest else {}
    comments = max(
        [
            int(metrics.get(k) or 0)
            for k in ("comments", "comments_count", "comment_count", "commentCount")
            if isinstance(metrics.get(k, 0), (int, float))
        ]
        or [0]
    )
    if comments > row.evidence.get("comments", 0):
        alert(
            db,
            "ad_comments",
            f"Review new comments on {line.platform} post {row.post_id}.",
            f"ad-comments:{row.id}:{comments}",
        )
    row.evidence = row.evidence | {"delivery_state": state, "comments": comments}
