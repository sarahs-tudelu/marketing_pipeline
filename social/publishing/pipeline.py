import hashlib
from datetime import timedelta

from sqlalchemy import select, update

from social.ads.platforms import AD_PLATFORMS, PAID_ONLY
from social.assets.provenance import fact_products, media_kind, real_drive_media_error, requires_ai_review
from social.studio.recovery import CAPTION_FAILED, caption_error

from ..config import PLATFORMS, REAL_MEDIA_ONLY, platform_profile, profiles
from ..db import now
from ..facts import Facts, active, caption_fact_ids, content_digest, render
from ..models import Account, Control, FactSheet, MediaJob, Post, RequestRecord, Transition
from ..monitoring import alert, event
from ..provider_errors import ProviderError
from ..providers import Providers
from ..reporting import usage
from ..storage import load_assets
from .gate import evaluate, run_gate
from .lifecycle import PostConflict, lock_post, transition


def bootstrap(db):
    if not db.get(Control, 1):
        db.add(Control(id=1))
    for platform in PLATFORMS:
        if not db.get(Account, platform):
            db.add(Account(platform=platform))
    db.commit()


def draft(db, platform, campaign, asset_ids, facts_id, product="company", kind="promotional", *, commit=True, human_review_required=True, ad_only=False):
    supported = AD_PLATFORMS if ad_only else PLATFORMS
    if platform not in supported or kind not in {"promotional", "non_promotional"}:
        raise ValueError("Invalid platform/content kind")
    assets = load_assets(db, asset_ids or [])
    if not assets or None in assets or not db.get(FactSheet, facts_id):
        raise ValueError("Select existing assets and facts version")
    if any(asset.media["mime"].startswith("audio/") for asset in assets):
        raise ValueError("Audio must be combined with a video in Media Studio before creating a post")
    if platform in REAL_MEDIA_ONLY and (error := real_drive_media_error(db, assets)):
        raise ValueError(error)
    if ad_only and platform in PAID_ONLY:
        from social.ads.data import locked_policy

        locked_policy(db)
        if not db.get(Account, platform):
            db.add(Account(platform=platform, live_enabled=False))
            db.flush()
    post = Post(
        platform=platform,
        campaign=campaign,
        asset_ids=asset_ids,
        facts_id=facts_id,
        product=product,
        kind=kind,
        ad_only=ad_only,
        style_tags={"origin": "studio", "studio_ad": True} if ad_only else None,
        human_review_required=human_review_required,
    )
    db.add(post)
    db.flush()
    db.add(
        Transition(post_id=post.id, from_status="", to_status="draft", reason="Draft created", actor="admin")
    )
    if commit:
        db.commit()
    return post


def media_record(asset):
    """What the caption writer may describe: the idea and scenes behind the media, not its production notes.

    Generation prompts, configurations and camera directions stay out; read as copy material they make
    captions sound like construction specifications.
    """
    tags = asset.tags or {}
    brief = tags.get("creative_brief") or {}
    video = asset.media.get("mime", "").startswith("video/")
    record = {"asset_id": asset.id, "type": "video" if video else "photo", "source": asset.source}
    if video and asset.media.get("duration"):
        record["seconds"] = round(float(asset.media["duration"]), 1)
    if brief.get("prompt"):
        record["idea"] = brief["prompt"]
    if brief.get("concept"):
        record["concept"] = brief["concept"]
    if product := tags.get("product_family") or tags.get("product"):
        record["product"] = product
    if brief.get("system"):
        record["system"] = brief["system"]
    scenes = []
    for segment in tags.get("video_sequence") or []:
        if not isinstance(segment, dict):
            continue
        shot = segment.get("shot") if isinstance(segment.get("shot"), dict) else {}
        scene = {key: shot[key] for key in ("setting", "system") if shot.get(key)}
        if segment.get("original_asset_id"):
            scene["footage"] = "original company " + ("photo" if segment.get("original_kind") == "photo" else "video")
        if scene:
            scenes.append({"seconds": segment.get("duration")} | scene)
    if scenes:
        record["scenes"] = scenes
    edited = (tags.get("standard_edit") or {}).get("items") or []
    if any(isinstance(i, dict) and float(i.get("speed") or 1) > 1 for i in edited):
        # Sped up so a movement shows whole: the video doesn't show how fast anything really moves.
        record["timing"] = "parts are sped up; never describe how fast something moves or how long it takes"
    if tags.get("end_card"):
        record["ends_with"] = "the Tudelu logo"
    return record


def fact_limits(facts):
    """Each claim's review limits, so the writer can reword a fact without overstating it."""
    return {
        fact_id: provenance["limits"]
        for product in facts.products
        if isinstance(product, dict)
        for fact_id, provenance in (product.get("claim_provenance") or {}).items()
        if isinstance(provenance, dict) and provenance.get("limits")
    }


def caption_proposal(db, settings, post, providers=None, *, revision_request="", previous_caption=""):
    """Compose caption parts using the post's original media, brief, facts and platform profile."""
    providers = providers or Providers(settings)
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    assets = load_assets(db, post.asset_ids)
    profile = platform_profile(settings, post.platform, paid=post.ad_only)
    variant = int(hashlib.sha256(post.id.encode()).hexdigest()[:8], 16)
    recent = db.scalars(
        select(Post)
        .where(
            Post.id != post.id, Post.platform == post.platform, Post.ad_only == post.ad_only,
            Post.caption != "", Post.status != "deleted",
        )
        .order_by(Post.created_at.desc())
        .limit(8)
    ).all()
    limits = fact_limits(facts)
    products = fact_products(post.product, assets)
    # Ads carry no hashtags: each one is a way out of the ad that the tracked link doesn't count.
    brand_tags = [] if post.ad_only else facts.hashtags.get(post.platform, [])[: profile.hashtag_limit]
    context = {
        "platform": post.platform,
        "content_kind": post.kind,
        "product": post.product,
        "profile": profile.model_dump(exclude={"ad_guidance"}),
        "campaign": post.campaign,
        "revision_request": revision_request,
        "previous_caption": previous_caption,
        "media": [media_record(a) for a in assets],
        "facts": [
            f.model_dump(mode="json") | ({"limits": limits[f.id]} if f.id in limits else {})
            for f in facts.facts
            if active(f, now()) and f.product in products
        ],
        "brand_voice": facts.brand_voice,
        "banned_phrases": facts.banned_phrases,
        "disclaimers": facts.required_disclaimers,
        "hashtag_rules": {
            "brand": brand_tags,
            "content_slots": 0 if post.ad_only else max(profile.hashtag_limit - len(brand_tags), 0),
        },
        "ai_disclosure": post.ai_disclosure,
        "media_kind": media_kind(assets, post.ai_disclosure),
        "style_brief": {
            "variant": variant,
            "tone": [
                "warm and conversational",
                "curious and lightly playful",
                "confident and direct",
                "thoughtful and inviting",
                "bright and enthusiastic without hype",
            ][(variant // 5) % 5],
            "angle": [
                "put the reader inside the scene, then let one approved detail explain why it works",
                "tell the moment the media captures, then reveal the detail that makes it possible",
                "show what one approved detail lets people do or feel in this setting",
                "raise a question about what's on screen and answer it with an approved fact",
                "contrast how the space feels with the simple approved detail behind it",
            ][(variant // 25) % 5],
            "opening": [
                "a vivid line about what the media shows",
                "a genuine question the scene raises",
                "a short, sensory statement",
                "a conversational invitation into the scene",
                "an unexpected but accurate angle on the moment shown",
            ][variant % 5],
            "rhythm": [
                "short and punchy",
                "a short opening followed by a flowing sentence",
                "two or three natural sentences with breathing room",
            ][variant % 3],
            "punctuation": [
                "use a question when natural",
                "a little enthusiasm; at most one exclamation mark",
                "calm confidence with periods and occasional dashes",
                "vary pauses and line breaks",
            ][variant % 4],
            # Different caption shapes and details, all in the same warm, descriptive voice.
            "structure": [
                "one flowing paragraph that walks through the scene",
                "a short hook line, a descriptive paragraph, then a one-line invitation",
                "a tiny story: a moment in the space, then the detail that makes it work",
                "two or three short lines that build like a slow pan across the scene",
                "the feeling first, then what you see, then why it works",
                "a question, a vivid answer, then a warm invitation",
            ][(variant // 125) % 6],
            "focus": [
                "the light and the time of day",
                "materials, textures and colours",
                "how people would use and enjoy the space",
                "the setting and the view around it",
                "the lines and shapes of the design",
            ][(variant // 750) % 5],
        },
        "recent_captions": [p.caption for p in recent],
    }
    if any(a.tags.get("series_edition") for a in assets):
        episode = db.scalar(select(MediaJob.brief).where(
            MediaJob.post_id == post.id, MediaJob.brief["series_episode"].as_string().is_not(None)
        ))
        if episode:
            if context["media_kind"] != "screen_recording":
                context["media_kind"] = "design_study"
            context["style_brief"]["series_direction"] = episode["series_direction"]
            context["media"][0]["idea"] = episode["prompt"]
            context["media"][0]["episode"] = episode["series_episode"]
    if post.ad_only:
        from social.ads.optimization.experiments import AD_VOICE, copy_style, writer_brief
        from social.ads.promotions.console import SEARCH

        from ..providers import PAID_DESTINATION

        # Ad copy follows its own brief: rotating styles, the approved playbook and any experiment's
        # direction, within the ad format's limits. It keeps the organic voice settings alongside them.
        context["content_destination"] = PAID_DESTINATION
        voice = {k: context["style_brief"][k] for k in AD_VOICE}
        context["style_brief"] = {"variant": variant, "voice": voice} | writer_brief(copy_style(db, post))
        context["ad_format"] = {
            "primary_text_limit": profile.ad_max_length or profile.max_length,
            "shown_before_more": profile.ad_preview_length,
            "headline_limit": profile.ad_headline_length,
            "button": "Learn more" if post.platform in {"facebook", "instagram", "youtube", "chatgpt"} else None,
            "platform_guidance": profile.ad_guidance,
        }
        if post.platform in SEARCH:
            context["ad_format"]["responsive_search"] = True
        tags = post.style_tags or {}
        if post.platform in PAID_ONLY and "source_caption" in tags:
            context["source_post"] = {"platform": tags["source_platform"], "caption": tags["source_caption"]}
    from social.assets.visual_context import current_summary, ensure_visual_summary

    # Uploaded AI media gets observed context too, regardless of generator vendor. Real-media-only
    # platforms describe what the photo or video shows, since no generation prompt exists. Other
    # company media is described when possible so the caption can speak to what's on screen.
    for asset in assets:
        if requires_ai_review(asset) or post.platform in REAL_MEDIA_ONLY:
            ensure_visual_summary(db, settings, asset)
        else:
            try:
                ensure_visual_summary(db, settings, asset)
            except Exception as exc:
                event("caption_visual_summary_skipped", post_id=post.id, asset_id=asset.id,
                      error_type=type(exc).__name__)
    context["visual_context"] = [
        {"asset_id": a.id, **summary}
        for a in assets if (summary := current_summary(a, settings))
    ]
    parts = providers.caption(context)
    caption = render(parts, profile, facts, post.platform, settings, paid=post.ad_only)
    return parts, caption


@usage.for_post
def generate(db, settings, post, providers=None, *, revision_request="", previous_caption=""):
    lock_post(db, post)
    if post.status != "draft":
        db.rollback()
        raise PostConflict(
            "This post has already moved beyond draft. Refresh its page to see the caption and status."
        )
    post.ai_disclosure = any(requires_ai_review(a) for a in load_assets(db, post.asset_ids))
    try:
        parts, caption = caption_proposal(db, settings, post, providers, revision_request=revision_request,
                                          previous_caption=previous_caption)
        post.parts, post.caption = parts, caption
        post.fact_ids = caption_fact_ids(parts)
        if settings.ads_enabled or post.ad_only:
            from social.ads.optimization.experiments import copy_style, style

            # Style tags let the ads optimizer compare results by style. Only ads follow the paid playbook.
            post.style_tags = style(db, post, load_assets(db, post.asset_ids)) | (
                copy_style(db, post) if post.ad_only else {}
            )
        transition(
            db,
            post,
            "generated",
            f"Caption provider: {'fixture' if settings.ai_mode == 'fixture' else settings.anthropic_model}",
        )
    except PostConflict:
        raise
    except Exception as exc:
        event(
            "caption_generation_failed",
            post_id=post.id,
            error_type=type(exc).__name__,
            **(
                {
                    "provider": exc.provider,
                    "category": exc.category,
                    "upstream_status": exc.upstream_status,
                    "request_id": exc.request_id,
                }
                if isinstance(exc, ProviderError)
                else {}
            ),
        )
        transition(db, post, "held", CAPTION_FAILED + caption_error(exc))
    db.commit()
    return post


def rewrite_caption(db, settings, post, actor, revision_request=""):
    """Write a fresh caption for a held post, keeping its media, then run the checks again."""
    lock_post(db, post)
    if post.status not in {"held", "awaiting_review"}:
        db.rollback()
        raise PostConflict("Stop scheduled delivery before changing a caption.")
    from .human_review import require_no_replacement

    require_no_replacement(db, post)
    revision_request = str(revision_request or "").strip()
    if len(revision_request) > 2000:
        raise ValueError("Keep caption change instructions under 2000 characters")
    previous_caption = post.caption
    post.human_review_required, post.human_approved_digest = True, ""
    post.approved_digest = ""
    transition(db, post, "draft", "New caption requested" + (": " + revision_request if revision_request else ""), actor)
    generate(db, settings, post, revision_request=revision_request, previous_caption=previous_caption)
    if post.status == "generated":
        run_gate(db, settings, post)
    return post


def delete_draft(db, post, actor):
    from .human_review import lock_delivery, require_no_replacement, require_unpublished

    lock_delivery(db)
    lock_post(db, post)
    require_unpublished(db, post)
    require_no_replacement(db, post)
    post.scheduled_at, post.next_attempt_at = None, None
    post.approved_digest, post.human_approved_digest = "", ""
    transition(db, post, "deleted", "Draft deleted", actor)
    db.commit()


def publish_due(db, settings, at=None, client=None):
    from social.adapters.base import Deferred, PublishError

    from ..adapters import adapter
    from ..connections import refresh_account
    from .delivery_privacy import reconcile_reservations, requires_simulation
    from .scheduler import delivery_history, permitted

    at = at or now()
    candidates = db.scalars(
        select(Post)
        .where(Post.ad_only.is_(False), Post.status.in_(["scheduled", "publishing"]), Post.scheduled_at <= at)
        .order_by(Post.scheduled_at)
    ).all()
    for candidate in candidates:
        if candidate.next_attempt_at and candidate.next_attempt_at > at:
            continue
        db.execute(update(Control).where(Control.id == 1).values(revision=Control.revision + 1))
        db.refresh(candidate)
        post = candidate
        if post.ad_only or post.status not in {"scheduled", "publishing"}:
            db.rollback()
            continue
        if not post.dry_run and requires_simulation(db, post):
            post.simulation_only = True
            db.flush()
            reconcile_reservations(db.connection(), post.id)
            db.commit()
            db.refresh(post)
            continue
        account = db.get(Account, post.platform)
        if db.get(Control, 1).killed or account.paused or (
            not post.dry_run and account.live_enabled is False
        ):
            db.rollback()
            continue
        already_delivered = db.scalar(
            select(RequestRecord.id).where(
                RequestRecord.post_id == post.id,
                RequestRecord.irreversible.is_(True),
                RequestRecord.state == "done",
            )
        )
        if not already_delivered:
            others = delivery_history(db, post)
            if not permitted(
                at, post, others, profiles(settings)[post.platform], settings, respect_target=False
            ):
                db.rollback()
                continue
        if post.status == "scheduled":
            transition(db, post, "publishing", "Worker claimed reservation")
        db.commit()
        try:
            selected = adapter(settings, db, post, client)
            connection_missing = selected.dry and not post.dry_run
            # A dry-run post remains a dry-run even after accounts are connected.
            selected.dry = post.dry_run
            result = getattr(selected, "recover_delivery", lambda: None)()
            if not result and connection_missing:
                raise PublishError("auth", "Live post lost required connection/configuration")
            if not result and not selected.dry:
                if post.account_id != account.external_id:
                    raise PublishError("validation", "Account changed since scheduling; create a new post")
                if account.expires_at and account.expires_at <= now() + timedelta(minutes=5):
                    if not refresh_account(db, settings, post.platform, client):
                        raise PublishError("auth", "Could not refresh credentials")
                    selected = adapter(settings, db, post, client)
            if not result:
                checks, assets = evaluate(db, settings, post, at=at, live=not selected.dry)
                failed = [c.name for c in checks if not c.passed]
                if content_digest(post, assets) != post.approved_digest:
                    failed.append("approval_digest_changed")
                if post.human_review_required and content_digest(post, assets) != post.human_approved_digest:
                    failed.append("human_approval_required")
                if failed:
                    transition(db, post, "held", "Pre-publish checks: " + ", ".join(failed))
                    db.commit()
                    if failed == ["vision_review"]:
                        from social.studio.editing.clip_replace import auto_regenerate

                        auto_regenerate(db, settings, post)
                    continue
                result = selected.publish(post, post.idempotency_key)
            post.remote_id, post.live_url = result.platform_post_id, result.url
            post.published_at = at  # For TikTok this is inbox delivery time, not public publication.
            post.next_attempt_at, post.error = None, ""
            account.failure_count = 0
            transition(
                db,
                post,
                result.status,
                "Simulated delivery" if selected.dry else "Platform delivery acknowledged",
            )
            if result.status == "awaiting_manual":
                alert(
                    db,
                    "tiktok_manual",
                    f"{settings.tiktok_manual_assignee}: {'SIMULATED inbox' if selected.dry else 'Open TikTok inbox'}; finish post {post.id}. "
                    f"Turn AI-generated label {'ON' if post.ai_disclosure else 'on only if further AI editing is added'}. Caption to paste:\n{post.caption}",
                    "manual:" + post.id,
                )
            db.commit()
            event(
                "post_delivered",
                post_id=post.id,
                platform=post.platform,
                dry_run=selected.dry,
                status=post.status,
            )
        except Deferred as exc:
            # A volatile poll updates the same record, preserving the first poll time across worker runs.
            first_poll = db.execute(
                select(RequestRecord.created_at).where(
                    RequestRecord.post_id == post.id, RequestRecord.step == exc.step
                )
            ).scalar_one()
            if at - first_poll > timedelta(minutes=30):
                post.next_attempt_at = None
                post.error = "Remote processing exceeded 30 minutes. Check the post on the platform."
                account.failure_count += 1
                if account.failure_count >= settings.failure_pause_threshold:
                    account.paused = True
                transition(db, post, "failed", post.error)
                alert(
                    db,
                    "publish_failure",
                    f"{post.platform}: media processing timed out for {post.id}",
                    "processing:" + post.id,
                )
            else:
                post.next_attempt_at = at + timedelta(seconds=exc.retry_after)
            db.commit()
        except PublishError as exc:
            post.attempts += 1
            post.error = f"{exc.kind}: {exc}"
            if exc.kind == "paused":
                db.commit()
                continue
            account.failure_count += 1
            if exc.kind == "auth":
                refresh_account(db, settings, post.platform, client, force=True)
            if exc.kind == "policy" or account.failure_count >= settings.failure_pause_threshold:
                account.paused = True
            retry = (
                exc.kind in {"transient", "auth"}
                and post.attempts < settings.retry_max_attempts
                and not account.paused
            )
            if retry:
                delay = max(exc.retry_after, settings.retry_base_seconds * 2 ** (post.attempts - 1))
                post.next_attempt_at = at + timedelta(seconds=delay)
            else:
                transition(db, post, "failed", post.error)
            alert(
                db,
                "policy_error" if exc.kind == "policy" else "publish_failure",
                f"{post.platform} post {post.id}: {post.error}",
                f"publish:{post.id}:{post.attempts}",
            )
            db.commit()
        except Exception as exc:
            # Unknown errors must never trigger a blind retry of a publishing operation.
            db.rollback()
            post = db.get(Post, candidate.id)
            if post.status == "publishing":
                account = db.get(Account, post.platform)
                account.failure_count += 1
                if account.failure_count >= settings.failure_pause_threshold:
                    account.paused = True
                post.error = (
                    "Unexpected failure; inspect request audit before reconciliation: " + type(exc).__name__
                )
                transition(db, post, "failed", post.error)
                alert(
                    db,
                    "publish_failure",
                    f"{post.platform}: {post.id}: {post.error}",
                    "unexpected:" + post.id,
                )
                db.commit()
