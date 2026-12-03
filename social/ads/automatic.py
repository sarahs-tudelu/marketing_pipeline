"""Route published Studio posts to an explicitly authorized social advertising destination."""

from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import aliased

from ..config import PLATFORMS
from ..db import now
from ..facts import content_digest
from ..gate import run_gate
from ..lifecycle import transition
from ..models import Account, Control, Post
from ..monitoring import event
from ..pipeline import draft, generate
from ..storage import load_assets
from . import creative, crm, meta_promotions, trafficking
from .data import audit, locked_policy
from .insights import credentials_ready
from .models import AdCreative, AdLine, PostPromotion, PromotionRule
from .providers import AdsAPI

ACTOR = "automatic promotion"
VARIANTS = {"original": ("original",), "optimize": ("optimized",), "compare": ("original", "optimized")}


class PromotionHeld(ValueError):
    """The operator can resolve this issue before requesting another review."""


def source_platforms(line):
    return ("facebook", "instagram") if line.network == "meta" else (line.platform,)


def destination_issue(db, settings, state, line, daily, platform):
    if line.deleted_at is not None:
        return "This advertising line was deleted from Studio."
    if line.platform not in PLATFORMS or line.pool != "core" or not line.active:
        return "Choose an active core advertising line for a Studio social platform."
    if platform not in source_platforms(line):
        return "Choose a destination compatible with the post's platform."
    if daily <= 0 or line.daily_cents != daily:
        return "The destination budget changed. Save the rule with the current daily budget."
    if settings.auth_mode == "dev" or settings.ai_mode != "live":
        return "Automatic promotion needs authenticated Studio access and AI_MODE=live."
    if not (settings.post_promotions_enabled or meta_promotions.enabled(settings, line)):
        return "Enable POST_PROMOTIONS_ENABLED on the web and worker for this platform."
    if state.killed or db.get(Control, 1).killed or any(
        db.get(Account, key, populate_existing=True).paused for key in {line.platform, platform}
    ):
        return "Automatic promotion is paused by Studio, the Ads stop, or the platform account."
    if state.monthly_cents <= 0:
        return "Set a funded monthly core budget in Ads."
    if line.platform == "tiktok" and not settings.ads_tiktok_identity_id:
        return "Set ADS_TIKTOK_IDENTITY_ID to the authorized TikTok advertising identity."
    if not credentials_ready(db, settings, line.network):
        return f"Connect the {line.network} advertiser account."
    return ""


def configure(db, settings, line, daily, selection, caption_mode, brief, actor, *, platform=None):
    state = locked_policy(db)
    db.refresh(line)
    platform = platform or line.platform
    issue = destination_issue(db, settings, state, line, daily, platform)
    if issue:
        raise ValueError(issue)
    if selection not in {"published", "all", "candidates"} or caption_mode not in VARIANTS or len(brief) > 800:
        raise ValueError("Choose a listed post and caption option and limit the copy direction to 800 characters.")
    rule = db.get(PromotionRule, platform, populate_existing=True)
    values = dict(line_id=line.id, daily_cents=daily, selection=selection, caption_mode=caption_mode,
                  copy_brief=brief.strip(), enabled=True)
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


def manually_managed(line_id, source_id):
    paid_post = aliased(Post)
    return select(AdCreative.id).join(paid_post, AdCreative.post_id == paid_post.id).where(
        AdCreative.line_id == line_id,
        AdCreative.evidence["automatic_promotion"].as_string().is_(None),
        or_(paid_post.id == source_id, paid_post.style_tags["source_post_id"].as_string() == source_id),
    ).correlate(Post).exists()


def authorize(db, settings, job, line):
    state = locked_policy(db)
    db.expire_all()
    rule = db.get(PromotionRule, job.platform, populate_existing=True)
    if (job.status != "queued" or not rule.enabled or job.revision != rule.revision
            or line.id != job.line_id or rule.line_id != line.id):
        raise ValueError("This promotion rule changed or was disabled.")
    issue = destination_issue(db, settings, state, line, rule.daily_cents, rule.platform)
    if issue:
        raise ValueError(issue)
    if db.scalar(select(manually_managed(line.id, job.source_id))):
        raise PromotionHeld("This source already has a separately managed promotion on the destination.")
    source = db.get(Post, job.source_id, populate_existing=True)
    if not creative.carries(db, line, source):
        raise PromotionHeld("The destination line no longer runs this post's Studio campaign.")
    assets = load_assets(db, source.asset_ids)
    if (source.platform != job.platform or not creative.eligible(db, source, now(), require_cta=False)
            or creative.paid_checks(db, source, line, assets) or content_digest(source, assets) != job.source_digest):
        raise PromotionHeld("The published source, availability, facts or media rights changed.")
    if job.variant == "optimized" and job.post_id:
        paid = db.get(Post, job.post_id)
        if (not paid.ad_only or (paid.style_tags or {}).get("automatic_promotion") != job.id
                or paid.asset_ids != source.asset_ids or paid.facts_id != source.facts_id or paid.platform != source.platform):
            raise PromotionHeld("The paid draft no longer uses the original media, facts and platform.")
        row = db.get(AdCreative, job.creative_id) if job.creative_id else None
        if row and row.status == "sending" and (
                paid.status != "approved" or content_digest(paid, assets) != row.evidence["digest"]):
            raise PromotionHeld("The paid caption changed during delivery. Review the draft again.")
    return rule


def discover(db, settings):
    state = locked_policy(db)
    rules = db.scalars(select(PromotionRule).where(PromotionRule.enabled.is_(True))).all()
    if not rules:
        return
    at = now()
    measured = {c["post_id"] for c in creative.candidates(db, at)} if any(r.selection != "all" for r in rules) else set()
    for rule in rules:
        line = db.get(AdLine, rule.line_id)
        if destination_issue(db, settings, state, line, rule.daily_cents, rule.platform):
            continue
        available = Post.id.in_(measured)
        if rule.selection == "published":
            available = or_(available, Post.published_at.between(rule.since, at))
        elif rule.selection == "all":
            available = Post.published_at <= at
        jobs = select(PostPromotion.id).where(PostPromotion.source_id == Post.id)
        variants = VARIANTS[rule.caption_mode]
        missing_variant = or_(*(~jobs.where(PostPromotion.variant == variant).exists() for variant in variants))
        query = select(Post).where(
            Post.platform == rule.platform, Post.status == "published", Post.ad_only.is_(False),
            Post.dry_run.is_(False), Post.simulation_only.is_(False), available, missing_variant,
            ~manually_managed(line.id, Post.id),
            ~jobs.where(PostPromotion.line_id != line.id).exists(),
        ).order_by(Post.published_at.desc(), Post.id).execution_options(yield_per=50)
        queued = 0
        for source in db.scalars(query):
            if not creative.carries(db, line, source) or not creative.eligible(db, source, at, require_cta=False):
                continue
            assets = load_assets(db, source.asset_ids)
            if creative.paid_checks(db, source, line, assets):
                continue
            digest = content_digest(source, assets)
            existing = set(db.scalars(select(PostPromotion.variant).where(PostPromotion.source_id == source.id)))
            for variant in variants:
                if variant in existing:
                    continue
                db.add(PostPromotion(source_id=source.id, source_digest=digest, platform=rule.platform,
                                     revision=rule.revision, line_id=line.id, variant=variant))
            queued += 1
            if queued == 24:
                break


def paid_copy(db, settings, source, rule, job):
    if job.variant == "original":
        job.post_id = source.id
        return source
    if len(source.asset_ids) != 1:
        raise PromotionHeld("Paid caption rewrites support one image or video. Use the published caption for this post.")
    post = db.get(Post, job.post_id) if job.post_id else None
    if not post:
        post = draft(db, source.platform, source.campaign, list(source.asset_ids), source.facts_id,
                     source.product, commit=False, ad_only=True, human_review_required=False)
        post.style_tags = post.style_tags | {"source_post_id": source.id, "source_version": job.source_digest,
                                           "automatic_promotion": job.id, "copy_brief": rule.copy_brief}
        post.prompted_by, post.prompted_by_label = source.prompted_by, source.prompted_by_label
        job.post_id = post.id
        db.commit()
    if post.status == "draft":
        generate(db, settings, post, previous_caption=source.caption, revision_request=(
            "Write a distinct paid caption for someone new to the brand. Use the published caption as context. "
            "Keep the approved facts and disclosures, choose a specific benefit and a suitable call to action. "
            + rule.copy_brief
        ))
    if post.status == "generated":
        run_gate(db, settings, post, live=True)
    if post.status != "approved":
        raise PromotionHeld(f"The paid caption is {post.status.replace('_', ' ')}. Open its draft to review the checks.")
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


def advance(db, settings, job, client):
    state = locked_policy(db)
    db.refresh(job)
    if job.status != "queued":
        return
    line = db.get(AdLine, job.line_id)
    row = db.get(AdCreative, job.creative_id) if job.creative_id else None
    if row and row.status in {"sending", "uncertain"}:
        # Read-only recovery after a lost response or interrupted process.
        api = AdsAPI(db, settings, line, client)
        if line.network == "meta":
            ad = meta_promotions.read_ad(api, row, line)
            meta_promotions.record_status(db, row, ad, ACTOR)
        elif row.remote_id:
            active, delivery = trafficking.read_creative(api, line, row.remote_id, active=True)
            row.evidence = row.evidence | {"delivery_state": delivery}
            if active:
                row.status = "active"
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
    issue = destination_issue(db, settings, state, line, rule.daily_cents, rule.platform)
    if issue:
        job.detail, job.next_attempt = issue, now() + timedelta(minutes=5)
        db.commit()
        return
    if line.network == "linkedin":
        from .linkedin import refresh

        refresh(db, settings, client)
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
        raise PromotionHeld("Paid review held this creative: " + ", ".join(row.evidence.get("failed", [])))
    creative.deliver(db, settings, row, AdsAPI(db, settings, line, client), ACTOR, promotion=job)
    if row.status != "active":
        raise ValueError("The provider has not confirmed active status.")
    result(db, job, "launched", str(row.evidence.get("delivery_state") or row.status))


def retry(db, job, actor):
    locked_policy(db)
    db.refresh(job)
    if job.status != "held":
        raise ValueError("Only a held promotion can be retried.")
    job.status, job.attempts, job.next_attempt = "queued", 0, now()
    audit(db, actor, "post_promotion_retry", job.id)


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
                    detail = str(exc) if isinstance(exc, ValueError) else "Promotion could not complete. Check the worker log."
                    if job.attempts >= 5 or isinstance(exc, PromotionHeld):
                        result(db, job, "held", detail)
                    else:
                        job.detail = detail[:500]
                        job.next_attempt = now() + timedelta(minutes=5 * 2 ** (job.attempts - 1))
                        db.commit()
