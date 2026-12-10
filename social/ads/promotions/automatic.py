"""Route published Studio posts to an explicitly authorized social advertising destination."""

import re
from contextlib import nullcontext
from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import aliased

from social.assets.video_provenance import matches_video_declaration
from social.config import PLATFORMS
from social.connections import X_ADS_RECONNECT
from social.db import now
from social.facts import Facts, content_digest
from social.models import Account, Control, FactSheet, Post, Transition
from social.monitoring import event
from social.prompts.ads.copy import promotion_caption
from social.publishing.gate import check_rights, run_gate
from social.publishing.lifecycle import transition
from social.publishing.pipeline import draft, generate
from social.storage import load_assets
from social.studio.recovery import paid_review_reasons, rights_reasons

from .. import crm
from ..audiences import AUDIENCES
from ..campaign_providers import CampaignRejected, RedditDestinationError, RedditRejected
from ..data import audit, locked_policy
from ..models import AdCreative, AdLine, PostPromotion, PromotionRule
from ..optimization.experiments import written_for
from ..platforms import AD_PLATFORMS, PAID_ONLY
from ..providers import AdsAPI
from ..reporting.ad_results import content_keys
from ..reporting.insights import credentials_ready
from . import console, creative, linkedin, meta_promotions, native_ads, trafficking
from .promotion_content import (
    DELETED_DRAFT,
    DuplicatePlacement,
    PlacementHistory,
    attempted,
    reserve_creative,
    withdraw_promotions,
)

ACTOR = "automatic promotion"
VARIANTS = {"original": ("original",), "optimize": ("optimized",), "compare": ("original", "optimized")}


class PromotionHeld(ValueError):
    """The operator can resolve this issue before requesting another review."""


def source_platforms(line):
    return ("facebook", "instagram") if line.network == "meta" else (line.platform,)


def destination_issue(db, settings, state, line, daily, platform):
    if line.deleted_at is not None:
        return "This advertising line was deleted from Studio."
    if line.platform not in AD_PLATFORMS or line.pool != "core" or not line.active:
        return "Choose an active core advertising line."
    if platform not in source_platforms(line):
        return "Choose a destination compatible with the post's platform."
    if daily <= 0 or line.daily_cents != daily:
        return "The destination budget changed. Save the rule with the current daily budget."
    if settings.auth_mode == "dev" or settings.ai_mode != "live":
        return "Automatic promotion needs authenticated Studio access and AI_MODE=live."
    if not (settings.post_promotions_enabled or meta_promotions.enabled(settings, line)):
        return "Enable POST_PROMOTIONS_ENABLED on the web and worker for this platform."
    if state.killed or db.get(Control, 1).killed or any(
        account and account.paused for account in
        (db.get(Account, key, populate_existing=True) for key in {line.platform, platform})
    ):
        return "Automatic promotion is paused by Studio, the Ads stop, or the platform account."
    if state.monthly_cents <= 0:
        return "Set a funded monthly core budget in Ads."
    if line.platform == "tiktok" and not settings.ads_tiktok_identity_id:
        return "Set ADS_TIKTOK_IDENTITY_ID to the authorized TikTok advertising identity."
    if not credentials_ready(db, settings, line.network, write=True):
        if line.network == "x":
            return X_ADS_RECONNECT
        return f"Connect the {line.network} advertiser account."
    return ""


def configure(db, settings, line, daily, selection, caption_mode, brief, actor, *, platform=None,
              source_platform="", group_id="", logo_id="", profile_id="", image_destination="", client=None):
    state = locked_policy(db)
    db.refresh(line)
    platform = platform or line.platform
    issue = destination_issue(db, settings, state, line, daily, platform)
    if issue:
        raise ValueError(issue)
    if selection not in {"published", "all", "candidates"} or caption_mode not in VARIANTS or len(brief) > 800:
        raise ValueError("Choose a listed post and caption option and limit the copy direction to 800 characters.")
    options = {}
    if platform in PAID_ONLY:
        if (source_platform and source_platform not in PLATFORMS) or caption_mode != "optimize":
            raise ValueError("Choose a Studio source and destination-specific ad copy.")
        if platform == "reddit":
            options = {"group_id": line.report_id, "profile_id": profile_id}
            with nullcontext(client) if client is not None else crm.client() as http:
                api = AdsAPI(db, settings, line, http)
                options["profile_id"] = native_ads.placement(db, api, options).target()
        else:
            pattern = r"[0-9]{1,20}" if platform != "chatgpt" else r"[a-zA-Z0-9_-]{1,100}"
            if not re.fullmatch(pattern, group_id):
                raise ValueError("Enter the existing ad group ID inside the selected campaign.")
            options = {"group_id": group_id}
        if platform == "youtube" or (platform == "google" and logo_id):
            if not re.fullmatch(r"[0-9]{1,20}", logo_id):
                raise ValueError("Enter the square brand logo asset ID from this Google Ads account.")
            options["logo_id"] = logo_id
        if client is not None and platform in {"google", "youtube"}:
            native_ads.placement(db, AdsAPI(db, settings, line, client), options).target()
        if not db.get(Account, platform):
            db.add(Account(platform=platform, live_enabled=False))
            db.flush()
    elif source_platform or group_id or logo_id or profile_id:
        raise ValueError("Select an ads-only destination for these placement settings.")
    if image_destination:
        image_id, image_daily = image_destination.split("/")
        image = db.get(AdLine, image_id)
        if (platform != "linkedin" or not image or image.id == line.id or image.account != line.account):
            raise ValueError("Choose two different LinkedIn ad sets in the same advertising account.")
        if issue := destination_issue(db, settings, state, image, int(image_daily), platform):
            raise ValueError(issue)
        if client is not None:
            linkedin.refresh(db, settings, client)
            for candidate, mime, expected in ((image, "image/jpeg", int(image_daily)), (line, "video/mp4", daily)):
                api = AdsAPI(db, settings, candidate, client)
                if api.budget(candidate, require_active=True, linkedin_media=[mime]) != expected:
                    raise ValueError(f"Reconcile the daily budget for LinkedIn campaign {candidate.budget_id}.")
        options.update(image_line_id=image.id, image_daily_cents=int(image_daily))
    rule = db.get(PromotionRule, platform, populate_existing=True)
    values = dict(line_id=line.id, daily_cents=daily, selection=selection, caption_mode=caption_mode,
                  copy_brief=brief.strip(), enabled=True, source_platform=source_platform, destination_options=options)
    if rule and all(getattr(rule, key) == value for key, value in values.items()):
        return rule
    if not rule:
        rule = PromotionRule(platform=platform, revision=0)
        db.add(rule)
    for key, value in values.items():
        setattr(rule, key, value)
    rule.revision += 1
    rule.since = now()
    audit(db, actor, "promotion_rule_saved", platform, values | {"revision": rule.revision})
    return rule


def disable(db, rule, actor):
    locked_policy(db)
    db.refresh(rule)
    if rule.enabled:
        rule.enabled = False
        rule.revision += 1
        audit(db, actor, "promotion_rule_disabled", rule.platform)


def manually_managed(line_ids, source_id):
    paid_post = aliased(Post)
    return select(AdCreative.id).join(paid_post, AdCreative.post_id == paid_post.id).where(
        AdCreative.line_id.in_(line_ids),
        AdCreative.evidence["automatic_promotion"].as_string().is_(None),
        or_(paid_post.id == source_id, paid_post.style_tags["source_post_id"].as_string() == source_id),
    ).correlate(Post).exists()


def sources(rule):
    if rule.platform in PAID_ONLY:
        return (rule.source_platform,) if rule.source_platform else PLATFORMS
    return (rule.platform,)


def selected_assets(platform, assets, options=None):
    """Prefer the complete source. Single-media formats take the first compatible attachment."""
    if platform == "google" and (options or {}).get("logo_id"):
        for asset in assets:
            if asset and (asset.media["mime"].startswith("video/") or native_ads.demand_gen_image_slot(asset)):
                return [asset]
        return []
    if not console.media_selection_issue(platform, assets):
        return assets
    return next(([asset] for asset in assets if not console.media_selection_issue(platform, [asset])), [])


def destination_for(rule, assets):
    options = rule.destination_options or {}
    if (rule.platform == "linkedin" and options.get("image_line_id") and assets
            and all(a and a.media["mime"].startswith("image/") for a in assets)):
        return options["image_line_id"], options["image_daily_cents"]
    return rule.line_id, rule.daily_cents


def authorize(db, settings, job, line):
    state = locked_policy(db)
    db.expire_all()
    rule = db.get(PromotionRule, job.platform, populate_existing=True)
    source = db.get(Post, job.source_id, populate_existing=True)
    assets = load_assets(db, source.asset_ids)
    target, daily = destination_for(rule, assets)
    if (job.status != "queued" or not rule.enabled or job.revision != rule.revision
            or line.id != job.line_id or target != line.id):
        raise ValueError("This promotion rule changed or was disabled.")
    issue = destination_issue(db, settings, state, line, daily, rule.platform)
    if issue:
        raise ValueError(issue)
    if issue := PlacementHistory(db, line).conflict(job):
        raise PromotionHeld(issue)
    if not creative.carries(db, line, source):
        raise PromotionHeld("The destination line no longer runs this post's Studio campaign.")
    if (source.platform not in sources(rule) or db.get(Account, source.platform).paused
            or not creative.eligible(db, source, now(), require_cta=False)
            or creative.paid_checks(db, source, line, assets) or content_digest(source, assets) != job.source_digest):
        raise PromotionHeld("The published source, availability, facts or media rights changed.")
    if job.variant == "optimized" and job.post_id:
        paid = db.get(Post, job.post_id)
        if paid.status == "deleted":
            raise PromotionHeld(DELETED_DRAFT)
        paid_assets = load_assets(db, paid.asset_ids)
        if job.platform in PAID_ONLY:
            selected = selected_assets(job.platform, assets, rule.destination_options)
            media_match = len(selected) == len(paid_assets) and all(
                copy and (
                    copy.id == original.id
                    or matches_video_declaration(db, settings, original, copy)
                    or (job.platform == "chatgpt"
                        and (copy.tags.get("rendition") or {}).get("original_asset_id") == original.id
                        and copy.tags.get("source_asset_ids") == [original.id])
                )
                for original, copy in zip(selected, paid_assets)
            )
        else:
            media_match = paid.asset_ids == source.asset_ids
        if (not paid.ad_only or (paid.style_tags or {}).get("automatic_promotion") != job.id or not media_match
                or paid.facts_id != source.facts_id or paid.platform != job.platform):
            raise PromotionHeld("The paid draft no longer matches the authorized source media, facts and destination.")
        if job.platform in PAID_ONLY:
            paid_issues = creative.paid_checks(db, paid, line, paid_assets)
            rights_ok, details = check_rights(db, paid_assets, now(), live=True)
            if paid_issues or not rights_ok:
                reasons = rights_reasons(details) + paid_review_reasons([], paid_issues)
                raise PromotionHeld(" ".join(reasons))
        row = db.get(AdCreative, job.creative_id) if job.creative_id else None
        if row and row.status == "sending" and (
                paid.status != "approved" or content_digest(paid, paid_assets) != row.evidence["digest"]):
            raise PromotionHeld("The paid caption changed during delivery. Review the draft again.")
    return rule


def content_candidates(db, query):
    for batch in db.scalars(query).partitions(50):
        keys, _ = content_keys(db, batch)
        for source in batch:
            yield source, keys[source.id]


def resume_demand_gen(db, rule, history, at):
    """Older workers held Demand Gen ads before creation. Retry only unsent, reviewed ads on the current rule."""
    holds = select(PostPromotion, AdCreative).join(AdCreative, AdCreative.id == PostPromotion.creative_id).where(
        PostPromotion.line_id == rule.line_id, PostPromotion.platform == "google",
        PostPromotion.revision == rule.revision, PostPromotion.status == "held",
        PostPromotion.detail.in_(("The advertiser could not confirm the selected object.",
                                  "Select a standard Search ad group for responsive search ads.")),
        AdCreative.status == "reviewed", AdCreative.remote_id == "",
    )
    for job, row in db.execute(holds):
        if not attempted(row) and not history.conflict(job):
            job.status, job.attempts, job.next_attempt, job.detail = "queued", 0, at, ""
            audit(db, ACTOR, "promotion_destination_recheck", job.id)


def discover(db, settings):
    state = locked_policy(db)
    withdraw_promotions(db)
    rules = db.scalars(select(PromotionRule).where(PromotionRule.enabled.is_(True))).all()
    if not rules:
        return
    at = now()
    measured = {c["post_id"] for c in creative.candidates(db, at)} if any(r.selection != "all" for r in rules) else set()
    for rule in rules:
        line = db.get(AdLine, rule.line_id)
        history = PlacementHistory(db, line)
        history.consolidate(db)
        available = Post.id.in_(measured)
        if rule.selection == "published":
            available = or_(available, Post.published_at.between(rule.since, at))
        elif rule.selection == "all":
            available = Post.published_at <= at
        routes = {line.id: rule.daily_cents}
        if image_id := (rule.destination_options or {}).get("image_line_id"):
            routes[image_id] = rule.destination_options["image_daily_cents"]
        available_lines = {}
        for key, daily in routes.items():
            target = db.get(AdLine, key)
            if target and not destination_issue(db, settings, state, target, daily, rule.platform):
                available_lines[key] = target
        if not available_lines:
            continue
        if rule.platform == "google" and (rule.destination_options or {}).get("logo_id"):
            resume_demand_gen(db, rule, history, at)
        jobs = select(PostPromotion.id).where(PostPromotion.source_id == Post.id, PostPromotion.platform == rule.platform)
        variants = VARIANTS[rule.caption_mode]
        missing_variant = or_(*(~jobs.where(PostPromotion.variant == variant).exists() for variant in variants))
        query = select(Post).where(
            Post.platform.in_(sources(rule)), Post.status == "published", Post.ad_only.is_(False),
            Post.dry_run.is_(False), Post.simulation_only.is_(False), available, missing_variant,
            ~jobs.where(PostPromotion.line_id.not_in(routes)).exists(),
            ~manually_managed(routes, Post.id),
        ).order_by(Post.published_at.desc(), Post.id).execution_options(yield_per=50)
        queued = 0
        for source, key in content_candidates(db, query):
            representative = history.sources.get(key)
            if key in history.manual or (representative and representative.source_id != source.id):
                continue
            available_variants = [v for v in variants if (key, v) not in history.owners
                                  and (key, v) not in history.deleted_variants]
            if not available_variants:
                continue
            assets = load_assets(db, source.asset_ids)
            target, _ = destination_for(rule, assets)
            line = available_lines.get(target)
            if line is None:
                continue
            if not creative.carries(db, line, source) or not creative.eligible(db, source, at, require_cta=False):
                continue
            if (db.get(Account, source.platform).paused or creative.paid_checks(db, source, line, assets)
                    or (rule.platform in PAID_ONLY and not selected_assets(rule.platform, assets, rule.destination_options))):
                continue
            digest = content_digest(source, assets)
            existing = set(db.scalars(select(PostPromotion.variant).where(PostPromotion.source_id == source.id,
                                                                           PostPromotion.platform == rule.platform)))
            for variant in available_variants:
                if variant in existing:
                    continue
                job = PostPromotion(source_id=source.id, source_digest=digest, platform=rule.platform,
                                    revision=rule.revision, line_id=line.id, variant=variant)
                db.add(job)
                history.sources.setdefault(key, job)
                history.owners[key, variant] = job
            queued += 1
            if queued == 24:
                break


def paid_copy(db, settings, source, rule, job):
    if job.variant == "original":
        job.post_id = source.id
        return source
    if job.platform not in PAID_ONLY and len(source.asset_ids) != 1:
        raise PromotionHeld("Paid caption rewrites support one image or video. Use the published caption for this post.")
    post = db.get(Post, job.post_id) if job.post_id else None
    if not post:
        reader = db.get(AdLine, job.line_id).audience
        asset_ids = list(source.asset_ids)
        if job.platform in PAID_ONLY:
            selected = selected_assets(job.platform, load_assets(db, asset_ids), rule.destination_options)
            asset_ids = [a.id for a in console.prepare_media(db, settings, job.platform, selected)]
        post = draft(db, job.platform, source.campaign, asset_ids, source.facts_id,
                     source.product, source.kind, commit=False, ad_only=True, human_review_required=False)
        post.style_tags = post.style_tags | {"source_post_id": source.id, "source_version": job.source_digest,
                                           "automatic_promotion": job.id, "copy_brief": rule.copy_brief}
        if reader != "general":
            post.style_tags = written_for(post.style_tags, reader)  # The ad speaks to the line's audience.
        post.prompted_by, post.prompted_by_label = source.prompted_by, source.prompted_by_label
        if job.platform in PAID_ONLY:
            post.style_tags = post.style_tags | {"source_caption": source.caption, "source_platform": source.platform}
        job.post_id = post.id
        db.commit()
    if post.status == "draft":
        reader = AUDIENCES.get(post.style_tags.get("audience"))
        generate(db, settings, post, previous_caption=source.caption, revision_request=promotion_caption(reader, rule.copy_brief))
    if post.status == "generated":
        run_gate(db, settings, post, live=True)
    if post.status != "approved":
        from social.studio.recovery import held_reason

        held = held_reason(db, post)
        detail = ""
        if held:
            detail = " ".join(p["title"] for p in held["problems"]) or held["reason"]
        elif post.status == "failed":
            detail = db.scalar(select(Transition.reason).where(
                Transition.post_id == post.id, Transition.to_status == "failed"
            ).order_by(Transition.id.desc()).limit(1)) or post.error
        raise PromotionHeld(f"The paid caption is {post.status.replace('_', ' ')}. "
                            + (detail or "Open its draft to review the checks."))
    if post.caption.strip().casefold() == source.caption.strip().casefold():
        message = "The paid caption matches the organic caption. Rewrite the ad draft before retrying."
        transition(db, post, "held", message, ACTOR)
        db.commit()
        raise PromotionHeld(message)
    return post


def result(db, job, status, detail):
    job.status, job.detail = status, detail[:500]
    audit(db, ACTOR, "post_promotion_" + status, job.id, {"detail": job.detail})
    db.commit()


def confirm_native(db, row, api):
    if not row.remote_id:
        raise PromotionHeld(f"Ad creation is unconfirmed. Check the advertiser account for tracking ID {row.id} before any new placement.")
    placement = native_ads.placement(db, api, row.evidence["destination_options"])
    active, status = placement.confirm(row.remote_id, "Tudelu " + row.id)
    row.evidence = row.evidence | {"delivery_state": status}
    row.status = "active" if active else "uncertain"
    db.commit()
    if not active:
        raise PromotionHeld(f"The advertiser reports {status}. Check ad {row.remote_id} in the advertiser account.")


def launch_native(db, settings, job, row, api):
    line, post = api.line, db.get(Post, job.post_id)
    rule = authorize(db, settings, job, line)
    if row.status != "reviewed" or row.remote_id or row.evidence.get("automatic_promotion") != job.id:
        raise PromotionHeld("This promotion needs a current paid review.")
    assets = load_assets(db, post.asset_ids)
    if (post.status != "approved" or row.evidence.get("review_mode") != "live" or
            row.evidence["digest"] != content_digest(post, assets)):
        raise PromotionHeld("Review the current destination ad before launching it.")
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    if errors := console.format_errors(post, facts, assets):
        raise PromotionHeld(" ".join(errors))
    url = trafficking.destination(db, post, line, row)
    placement = native_ads.placement(db, api, rule.destination_options)

    def check_target():
        if line.platform != "reddit" and api.budget(line) != rule.daily_cents:
            raise PromotionHeld("The active advertiser budget differs from the saved promotion rule. Reconcile it before launch.")
        placement.target()

    def stage(key, submit):
        authorize(db, settings, job, line)
        media = row.evidence.get("prepared_media", {})
        if key in media:
            return media[key]
        if row.evidence.get("media_in_progress"):
            raise PromotionHeld("A media upload has an unconfirmed response. Check the advertiser account before retrying.")
        def claim():
            row.evidence = row.evidence | {"media_in_progress": key}
            job.next_attempt = now() + timedelta(minutes=5)
            db.commit()
            try:
                authorize(db, settings, job, line)
            except Exception:
                row.evidence = row.evidence | {"media_in_progress": ""}
                db.commit()
                raise
        try:
            remote = submit(claim)
        except CampaignRejected:
            row.evidence = row.evidence | {"media_in_progress": ""}
            db.commit()
            raise
        row.evidence = row.evidence | {"prepared_media": media | {key: remote}, "media_in_progress": ""}
        db.commit()
        return remote

    check_target()
    reserve_creative(db, row, line, post, assets, options=rule.destination_options)
    payload = placement.prepare(settings, post, assets, console.fields(post, facts), url, "Tudelu " + row.id, stage)
    # Persist the claim before sending an active ad. A restart can only read back this attempt.
    authorize(db, settings, job, line)
    if row.status != "reviewed" or row.remote_id:
        raise ValueError("Another worker already claimed this ad.")
    creative.checked_content(db, settings, row, line, post)
    row.status = "sending"
    job.next_attempt = now() + timedelta(minutes=5)
    row.evidence = row.evidence | {"destination_options": rule.destination_options}
    audit(db, ACTOR, "creative_claim", row.id)
    db.commit()
    attempted = False
    try:
        authorize(db, settings, job, line)
        # Staging a video or images may span worker ticks. Check the live parent immediately before launch.
        check_target()
        attempted = True
        row.remote_id = placement.create(payload)
        db.commit()
    except Exception as exc:
        db.rollback()
        locked_policy(db)
        db.refresh(row)
        row.status = "uncertain" if attempted and not isinstance(exc, CampaignRejected) else "reviewed"
        db.commit()
        raise
    confirm_native(db, row, api)


def advance(db, settings, job, client):
    state = locked_policy(db)
    db.refresh(job)
    if job.status != "queued":
        return
    line = db.get(AdLine, job.line_id)
    row = db.get(AdCreative, job.creative_id) if job.creative_id else None
    if (line.platform in PAID_ONLY and row and job.next_attempt > now()
            and (row.evidence.get("media_in_progress") or (row.status == "sending" and not row.remote_id))):
        return  # Another worker has just reserved the external write.
    if row and row.status in {"sending", "uncertain"}:
        # Read-only recovery after a lost response or interrupted process.
        if line.network == "linkedin":
            linkedin.refresh(db, settings, client)
        api = AdsAPI(db, settings, line, client)
        if line.network == "linkedin" and not row.remote_id:
            remote = linkedin.find_creative(api, line, row.id)
            if not remote:
                raise PromotionHeld(
                    f"LinkedIn has no ad named {row.id} in ad set {line.budget_id}. Check that ad set "
                    "in Campaign Manager before moving this promotion to a compatible destination."
                )
            row.remote_id = remote
            db.flush()
        if line.platform in PAID_ONLY:
            confirm_native(db, row, api)
        elif line.network == "meta":
            ad = meta_promotions.read_ad(api, row, line)
            meta_promotions.record_status(db, row, ad, ACTOR)
        elif row.remote_id:
            active, delivery = trafficking.read_creative(api, line, row.remote_id, active=True)
            row.evidence = row.evidence | {"delivery_state": delivery}
            if active:
                row.status = "active"
            elif line.network == "linkedin":
                result(db, job, "held", f"LinkedIn has ad {row.remote_id}. Check its status in Campaign Manager ({delivery}).")
                return
        if row.status in {"sending", "uncertain"}:
            raise ValueError("Delivery is unconfirmed. Check the creative in the advertiser account.")
    if row and row.status not in {"pending", "held", "reviewed"}:
        result(db, job, "launched" if row.status == "active" else "held",
               str(row.evidence.get("delivery_state") or row.status))
        return
    rule = db.get(PromotionRule, job.platform, populate_existing=True)
    if not rule.enabled or rule.revision != job.revision:
        result(db, job, "cancelled", "The rule was changed or disabled before delivery.")
        return
    _, daily = destination_for(rule, load_assets(db, db.get(Post, job.source_id).asset_ids))
    issue = destination_issue(db, settings, state, line, daily, rule.platform)
    if issue:
        job.detail, job.next_attempt = issue, now() + timedelta(minutes=5)
        db.commit()
        return
    if line.network == "linkedin":
        linkedin.refresh(db, settings, client)
    authorize(db, settings, job, line)
    post = paid_copy(db, settings, db.get(Post, job.source_id), rule, job)
    authorize(db, settings, job, line)
    if job.variant == "optimized" and post.status != "approved":
        raise ValueError("The paid caption needs approval before promotion.")
    row = creative.propose(db, line, post, ACTOR, promotion=job)
    job.creative_id = row.id
    db.commit()
    if row.status != "reviewed":
        creative.review(db, settings, row, ACTOR)
    if row.status != "reviewed":
        raise PromotionHeld(creative.held_message(row))
    api = AdsAPI(db, settings, line, client)
    if line.platform in PAID_ONLY:
        try:
            launch_native(db, settings, job, row, api)
        except native_ads.MediaProcessing as exc:
            job.detail, job.next_attempt = str(exc), now() + timedelta(minutes=2)
            db.commit()
            return
        except native_ads.RedditPostFailed as exc:
            locked_policy(db)
            db.refresh(job)
            db.refresh(row)
            media = row.evidence.get("prepared_media", {})
            if job.status == "queued" and row.status == "reviewed" and media.get("reddit_post_job") == exc.job_id:
                # Reddit confirmed this preparation job ended without a post. An explicit recheck can start another.
                row.evidence = row.evidence | {"prepared_media": {k: v for k, v in media.items() if k != "reddit_post_job"}}
                result(db, job, "held", str(exc))
            return
    else:
        creative.deliver(db, settings, row, api, ACTOR, promotion=job)
    if row.status != "active":
        raise ValueError("The provider has not confirmed active status.")
    result(db, job, "launched", str(row.evidence.get("delivery_state") or row.status))


# Shown in the queue until the worker's next run (every five minutes) replaces it with what happened.
RECHECK = ("Recheck requested. The worker checks this ad again on its next run, usually within 5 minutes, "
           "and launches it if every check passes.")


def retry(db, job, actor):
    locked_policy(db)
    db.refresh(job)
    if job.status != "held":
        raise ValueError("Only a held promotion can be retried.")
    if job.variant == "optimized" and job.post_id and db.get(Post, job.post_id).status == "deleted":
        withdraw_promotions(db, source_id=job.post_id, actor=actor)
        return
    row = db.get(AdCreative, job.creative_id) if job.creative_id else None
    if not attempted(row):
        if issue := PlacementHistory(db, db.get(AdLine, job.line_id)).conflict(job):
            raise ValueError(issue)
    audit(db, actor, "post_promotion_retry", job.id, {"previous_detail": job.detail})
    # The hold's reason no longer applies once the ad is queued again: don't leave it under "Waiting to launch".
    job.status, job.attempts, job.next_attempt, job.detail = "queued", 0, now(), RECHECK


def move_reddit(db, settings, job, rule_revision, actor):
    locked_policy(db)
    db.refresh(job)
    rule = db.get(PromotionRule, "reddit", populate_existing=True)
    if (job.platform != "reddit" or job.status not in {"queued", "held", "cancelled"}
            or not rule or not rule.enabled or rule.revision != rule_revision or job.line_id == rule.line_id):
        raise ValueError("Save a Reddit rule for the corrected advertising line and refresh the promotion queue.")
    row = db.get(AdCreative, job.creative_id) if job.creative_id else None
    if attempted(row) or (row and (row.evidence.get("prepared_media") or row.status not in {"pending", "held", "reviewed"})):
        raise ValueError("Check the existing Reddit submission. Only an unsent promotion can move.")
    if job.post_id and db.get(Post, job.post_id).status in {"failed", "deleted"}:
        raise ValueError("This draft was retired. Open its post history to find its replacement.")
    move_unsent(db, settings, job, rule, db.get(AdLine, rule.line_id), row, actor)


def move_linkedin(db, settings, job, rule_revision, checked_absent, actor, client):
    """Move a stopped job only after reconciling any attempt on its original destination."""
    linkedin.refresh(db, settings, client)
    state = locked_policy(db)
    db.refresh(job)
    rule = db.get(PromotionRule, "linkedin", populate_existing=True)
    row = db.get(AdCreative, job.creative_id) if job.creative_id else None
    waiting_for_readback = job.status == "queued" and row and row.status == "uncertain"
    if (job.platform != "linkedin" or (job.status not in {"held", "cancelled"} and not waiting_for_readback)
            or not rule or not rule.enabled
            or rule.revision != rule_revision or job.variant not in VARIANTS[rule.caption_mode]):
        raise ValueError("Save a compatible LinkedIn rule with a different destination and refresh the promotion list.")
    target, daily = destination_for(rule, load_assets(db, db.get(Post, job.source_id).asset_ids))
    if target == job.line_id:
        raise ValueError("Choose a different LinkedIn destination compatible with this post's media.")
    line = db.get(AdLine, target)
    issue = destination_issue(db, settings, state, line, daily, job.platform)
    if issue:
        raise ValueError(issue)
    previous = db.get(AdLine, job.line_id)
    if row:
        if row.remote_id or row.status not in {"pending", "reviewed", "held", "sending", "uncertain"}:
            raise ValueError("This creative already has a delivery record. Check the original ad set in Campaign Manager.")
        if row.status in {"sending", "uncertain"}:
            if not checked_absent:
                raise ValueError("Confirm in Campaign Manager that the original ad set does not contain this ad.")
            remote = linkedin.find_creative(AdsAPI(db, settings, previous, client), previous, row.id)
            if remote:
                raise ValueError(f"LinkedIn already has ad {remote} in ad set {previous.budget_id}. Recheck the original promotion.")
    move_unsent(db, settings, job, rule, line, row, actor)


def move_unsent(db, settings, job, rule, line, row, actor):
    previous_id = job.line_id
    if job.variant == "optimized" and job.post_id and db.get(Post, job.post_id).status == "deleted":
        raise ValueError(DELETED_DRAFT)
    if row:
        row.status = "superseded"
    if job.variant == "optimized" and job.post_id:
        written = db.get(Post, job.post_id).style_tags
        # A new direction or a destination with another audience needs its own paid caption.
        if written.get("copy_brief") != rule.copy_brief or (written.get("audience") or "general") != line.audience:
            job.post_id = None
    job.line_id, job.revision, job.creative_id = line.id, rule.revision, None
    job.status, job.attempts, job.next_attempt, job.detail = "queued", 0, now(), ""
    db.flush()
    authorize(db, settings, job, line)
    audit(db, actor, "post_promotion_moved", job.id, {"from": previous_id, "to": line.id, "previous_creative": row.id if row else None})


def tick(factory, settings):
    if settings.ai_mode != "live" or settings.auth_mode == "dev":
        return
    with factory() as db:
        discover(db, settings)
        db.commit()
        ids = db.scalars(select(PostPromotion.id).where(
            PostPromotion.status == "queued", PostPromotion.next_attempt <= now(),
        ).order_by(PostPromotion.next_attempt, PostPromotion.id).limit(4)).all()
    with crm.client() as client:
        for key in ids:
            with factory() as db:
                job = db.get(PostPromotion, key)
                try:
                    advance(db, settings, job, client)
                except Exception as exc:
                    db.rollback()
                    locked_policy(db)
                    db.refresh(job)
                    if job.status != "queued":
                        continue
                    job.attempts += 1
                    event("post_promotion_failed", promotion_id=job.id, attempt=job.attempts, error_type=type(exc).__name__)
                    detail = (str(exc) if isinstance(exc, ValueError) else "") or (
                        f"An unexpected error stopped the promotion ({type(exc).__name__}). Recheck to try "
                        "again; if it stops again, the worker log has the details.")
                    correction = isinstance(exc, (PromotionHeld, DuplicatePlacement, RedditDestinationError,
                                                  linkedin.LinkedInPlacementError))
                    if correction or (isinstance(exc, RedditRejected) and exc.status != 429) or job.attempts >= 5:
                        result(db, job, "held", detail)
                    else:
                        job.detail = detail[:500]
                        job.next_attempt = now() + timedelta(minutes=5 * 2 ** (job.attempts - 1))
                        db.commit()
