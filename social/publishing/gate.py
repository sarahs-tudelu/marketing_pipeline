import hashlib
import math
import re
from datetime import timedelta
from urllib.parse import unquote_plus, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from sqlalchemy import func, select

from social.assets.image_provenance import verify_asset_metadata
from social.assets.provenance import (
    asset_source_error,
    asset_type,
    fact_products,
    media_kind,
    real_drive_media_error,
    requires_ai_review,
)
from social.studio.editing.motion import middle_second, still_clips, still_reason
from social.studio.generation.product_rules import PRODUCT_CONSTRAINTS_VERSION, current_constraints
from social.studio.generation.video_rules import video_rule_errors

from ..audio_review import review_audio
from ..config import REAL_MEDIA_ONLY, platform_profile
from ..db import now, uid
from ..facts import (
    Facts,
    active,
    caption_fact_ids,
    composed,
    content_digest,
    content_hashtags,
    headline,
    part_fact_ids,
    render,
    title_problems,
)
from ..models import CheckResult, FactSheet, Post
from ..provider_errors import ProviderError
from ..providers import PAID_DESTINATION, Providers
from ..reporting import usage
from ..security import public_url
from ..storage import load_assets, storage
from . import editorial
from .lifecycle import PostConflict, lock_post, transition
from .testimonials import possible_testimonial

URL_RE = re.compile(r"https?://[^\s<>]+")


def post_link(post, url):
    """Decorate the reviewed website URL only. Paid tags on a boosted post take precedence."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if parts.scheme != "https" or parts.netloc.lower() not in {"tudelu.com", "www.tudelu.com"}:
        return url
    # Keep the original encoding of unrelated parameters, including signed page filters.
    params = [v for v in parts.query.split("&") if v and unquote_plus(v.partition("=")[0]) != "td_post"]
    params.append(urlencode({"td_post": f"{post.platform}.{post.id}"}))
    return urlunsplit(parts._replace(query="&".join(params)))


def delivery_caption(post, caption):
    if post.ad_only or not post.id or post.platform == "tiktok":
        return caption
    return URL_RE.sub(lambda match: post_link(post, match.group()), caption)


def weighted_length(text, platform):
    if platform != "x":
        return len(text)
    # Conservative upper bound for non-Latin characters/emoji; URLs use t.co's 23 characters.
    clean = URL_RE.sub("x" * 23, text)
    return sum(
        1
        if ord(c) <= 0x10FF
        or 0x2000 <= ord(c) <= 0x200D
        or 0x2010 <= ord(c) <= 0x201F
        or 0x2032 <= ord(c) <= 0x2037
        else 2
        for c in clean
    )


def check_urls(caption, allowed, client=None):
    urls = URL_RE.findall(caption)
    if any(url not in allowed for url in urls):
        return False, {"reason": "URL not in canonical facts", "urls": urls}
    client = client or httpx.Client(timeout=15, follow_redirects=False)
    for url in urls:
        current = url
        for _ in range(6):
            public_url(current)
            with client.stream("GET", current) as response:
                if response.is_redirect:
                    current = urljoin(current, response.headers["location"])
                    continue
                if not 200 <= response.status_code < 300:
                    return False, {"url": url, "http_status": response.status_code}
                break
        else:
            return False, {"reason": "Too many redirects"}
    return True, {"urls": urls}


def media_errors(assets, profile, platform):
    errors = []
    if not assets or len(assets) > profile.max_assets:
        errors.append("Invalid asset count")
    videos = [a for a in assets if a.media["mime"].startswith("video/")]
    if videos and len(assets) != 1:
        # Instagram supports mixed carousels; conservative implementation supports image carousels.
        errors.append("Use one video or an image-only carousel")
    if platform == "tiktok" and len(videos) != 1:
        errors.append("TikTok inbox adapter requires one video")
    if platform == "youtube" and len(videos) != 1:
        errors.append("YouTube posts are one video")
    for a in assets:
        m = a.media
        video = m["mime"].startswith("video/")
        ratio = m["width"] / max(m["height"], 1)
        low, high = (
            (profile.video_min_ratio, profile.video_max_ratio)
            if video
            else (profile.image_min_ratio, profile.image_max_ratio)
        )
        if not profile.min_width <= m["width"] <= profile.max_width or m["height"] < profile.min_height:
            errors.append(f"{a.id}: dimensions")
        if not low <= ratio <= high:
            errors.append(f"{a.id}: aspect ratio")
        if m["bytes"] > (profile.video_max_bytes if video else profile.image_max_bytes):
            errors.append(f"{a.id}: file size")
        if video:
            if m["mime"] != "video/mp4" or m.get("codec") != "h264" or m.get("pixel_format") != "yuv420p":
                errors.append(f"{a.id}: requires MP4 H.264 yuv420p")
            if not profile.min_duration <= m["duration"] <= profile.max_duration:
                errors.append(f"{a.id}: duration")
            if not 23 <= m.get("fps", 0) <= 60 or any(c != "aac" for c in m.get("audio_codecs", [])):
                errors.append(f"{a.id}: frame rate/audio codec")
            # Reels minimum is 540x960 (either orientation).
            if platform == "facebook" and (
                min(m["width"], m["height"]) < 540 or max(m["width"], m["height"]) < 960
            ):
                errors.append(f"{a.id}: Reels need at least 540x960")
            if m.get("bit_rate", 0) > 25_000_000:
                errors.append(f"{a.id}: bitrate")
        elif (
            m["mime"] not in profile.image_formats
            or m.get("frames", 1) != 1
            or m.get("mode") not in {"RGB", "RGBA"}
        ):
            errors.append(f"{a.id}: image format/color/animation")
    return errors


def check_disclosure(post, assets, live=False, *, settings=None):
    needed = any(requires_ai_review(a) for a in assets)
    reasons = [f"{a.id}: {error}" for a in assets if (error := asset_source_error(a))]
    if post.ai_disclosure != needed:
        reasons.append("Incorrect AI disclosure flag for asset provenance")
    # Facebook videos publish as Reels, whose finish call carries is_ai_generated.
    # Facebook photos have no API label field; Meta labels them from embedded metadata.
    facebook_video = post.platform == "facebook" and any(a.media["mime"].startswith("video/") for a in assets)
    # YouTube's altered-content setting is sent with the upload.
    method = {"instagram": "is_ai_generated", "x": "made_with_ai", "tiktok": "manual_label",
              "youtube": "contains_synthetic_media"}.get(
        post.platform, "is_ai_generated" if facebook_video else "preserved_metadata"
    )
    evidence = [verify_asset_metadata(a, settings) for a in assets if requires_ai_review(a)] if method == "preserved_metadata" else []
    if live:
        reasons.extend(f"{e['asset_id']}: {e['reason']}" for e in evidence if not e["byte_verified"])
    return not reasons, {
        "required": needed,
        "method": method,
        "caption_disclosure": False,
        "reasons": reasons,
        "embedded_evidence": evidence,
        "metadata_verified": bool(evidence) and all(e["byte_verified"] for e in evidence),
        "metadata_required_for_live": needed and method == "preserved_metadata",
        "limitations": "Platform detection of embedded metadata is not guaranteed."
        if needed and method == "preserved_metadata"
        else "",
    }


def check_rights(db, assets, at, live):
    from social.assets.asset_edit import ancestry

    sources, missing = ancestry(db, assets)
    # Not public media supports dry runs only; legacy unclassified text keeps its prior behavior.
    private = [a.id for a in sources if a.rights == "not_public"] if live else []
    expired = [a.id for a in sources if a.rights_expire_at and at >= a.rights_expire_at]
    unspecified = [a.id for a in sources if not a.rights]
    unpermitted = [a.id for a in sources if a.tags.get("real_customer_content") and not (a.customer_permission and a.permission_reference)] if live else []
    details = {}
    if private:
        details["not_public_for_live"] = private
    if missing:
        details["missing_source_assets"] = missing
    if unpermitted:
        details["missing_customer_permission"] = unpermitted
    if expired:
        details["expired_usage_rights"] = expired
    if unspecified:
        details["missing_usage_rights"] = unspecified
    return not details, details


def evaluate(db, settings, post, at=None, providers=None, url_client=None, live=False, *, caption_only=False,
             preparation_issue=""):
    at = at or now()
    providers = providers or Providers(settings)
    from social.ads.platforms import PAID_ONLY
    from social.ads.promotions import console

    profile = platform_profile(settings, post.platform, paid=post.ad_only)
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    assets = load_assets(db, post.asset_ids)
    needed = any(requires_ai_review(a) for a in assets)
    kind = media_kind(assets, needed)
    allowed_products = fact_products(post.product, assets)
    run_id = uid()
    results = []

    def check(name, fn):
        if caption_only and name in {"media_urls", "drive_media", "media", "video_finish", "provenance_integrity"}:
            return
        try:
            passed, details = fn()
        except Exception as exc:
            # Provider errors are written to be shown; anything else stays a type name.
            reason = str(exc) if isinstance(exc, ProviderError) else "Check could not complete"
            passed, details = False, {"error_type": type(exc).__name__, "reason": reason}
        result = CheckResult(post_id=post.id, run_id=run_id, name=name, passed=bool(passed), details=details)
        db.add(result)
        results.append(result)

    def grounding():
        expected = render(post.parts, profile, facts, post.platform, settings, paid=post.ad_only)
        ids = caption_fact_ids(post.parts)
        relevant = all(f.product in allowed_products for f in facts.facts if f.id in ids)
        return expected == post.caption and ids == post.fact_ids and relevant, {
            "fact_ids": ids,
            "render_matches": expected == post.caption,
            "semantic_review_required": composed(post.parts),
        }

    check("grounding", grounding)
    selected = [f for f in facts.facts if f.id in post.fact_ids]
    check(
        "prices_offers_validity",
        lambda: (
            all(active(f, at) for f in selected),
            {
                "expired_or_future": [f.id for f in selected if not active(f, at)],
                "checked_at": at.isoformat(),
            },
        ),
    )
    check("urls", lambda: check_urls(post.caption, set(facts.canonical_urls), url_client))

    def media_urls():
        if not live:
            return True, {"reason": "Dry run uses local media"}
        pulled = (
            post.platform == "instagram"
            or (post.platform == "facebook" and assets[0].media["mime"].startswith("image/"))
            or (post.platform == "tiktok" and settings.tiktok_transfer == "url")
        )
        urls = [storage(settings).url(a.storage_key) for a in assets] if pulled else []
        return check_urls("\n".join(urls), set(urls), url_client)

    check("media_urls", media_urls)

    def length():
        size = weighted_length(delivery_caption(post, post.caption), post.platform)
        if not post.ad_only:
            return size <= profile.max_length, {"length": size, "limit": profile.max_length}
        # Ad text has its own limits where the ad format is shorter, and a headline only where the
        # ad has a headline field.
        limit, title = profile.ad_max_length or profile.max_length, headline(post.parts)
        return size <= limit and len(title) <= profile.ad_headline_length, {
            "length": size, "limit": limit,
            "headline_length": len(title), "headline_limit": profile.ad_headline_length,
        }

    check("length", length)
    if profile.title_length and not post.ad_only:
        # The video's title is the caption's first paragraph.
        check("title", lambda: (not (reasons := title_problems(delivery_caption(post, post.caption), profile.title_length)),
                                {"reasons": reasons, "limit": profile.title_length}))
    if post.ad_only and post.platform in PAID_ONLY:
        check("console_ad_format", lambda: (not (errors := console.format_errors(post, facts, assets)), {"errors": errors}))
        from social.ads.promotions.creative import paid_checks

        check("paid_media", lambda: (not (errors := paid_checks(db, post, None, assets)), {"errors": errors}))
    hashtags = re.findall(r"#\w+", post.caption)

    def hashtag_rules():
        # Brand hashtags are approved per platform; topical ones come from the post's hashtags part, which
        # the caption review checks like any other copy.
        topical = content_hashtags(post.parts)
        allowed = set(facts.hashtags.get(post.platform, [])) | set(topical)
        squashed = [re.sub(r"[\W_]+", "", p.casefold()) for p in facts.banned_phrases]
        banned = [t for t in hashtags if any(p and p in t.casefold() for p in squashed)]
        return len(hashtags) <= profile.hashtag_limit and all(
            t.lstrip("#") in allowed for t in hashtags
        ) and not banned, {"hashtags": hashtags, "topical": topical, "matches": banned}

    check("hashtags", hashtag_rules)
    check(
        "mentions_links",
        lambda: (
            (profile.allow_mentions or not re.search(r"@\w+", post.caption))
            and (profile.allow_links or not URL_RE.search(post.caption))
            and (post.platform != "x" or settings.x_include_links or not URL_RE.search(post.caption))
            # An ad's tracked link is attached outside its copy; a link in the copy goes uncounted.
            and not (post.ad_only and URL_RE.search(post.caption)),
            {},
        ),
    )
    banned = [p for p in facts.banned_phrases if p.casefold() in post.caption.casefold()]
    check("banned_phrases", lambda: (not banned, {"matches": banned}))
    check(
        "testimonials",
        lambda: (
            not (possible_testimonial(post.caption, software="design_studio" in allowed_products)
                 or any(f.kind == "testimonial" for f in selected))
            or any(
                a.tags.get("real_customer_content") and a.customer_permission and a.permission_reference
                for a in assets
            ),
            {},
        ),
    )
    check("disclosure", lambda: check_disclosure(post, assets, live, settings=settings))

    check("rights", lambda: check_rights(db, assets, at, live))
    if post.platform in REAL_MEDIA_ONLY:
        check("drive_media", lambda: (not (error := real_drive_media_error(db, assets)), {"reason": error}))
    check("media", lambda: (not (errors := media_errors(assets, profile, post.platform)), {"errors": errors}))
    # Every video has sound and ends with a cut to the Tudelu logo.
    def video_finish():
        errors = video_rule_errors(assets)
        if preparation_issue:
            errors.append(preparation_issue)
        return not errors, {"reasons": errors}

    check("video_finish", video_finish)
    check(
        "provenance_integrity",
        lambda: (
            all(
                hashlib.sha256(storage(settings).read(a.storage_key)).hexdigest() == a.checksum
                for a in assets
            ),
            {"byte_preservation": True},
        ),
    )

    def duplicates():
        from social.ads.optimization.experiments import companion_arms

        from .reposts import exclusions

        excluded, source_checks = exclusions(db, settings, post)
        companions = companion_arms(db, post)
        vector, model = providers.embedding(post.caption)
        post.embedding, post.embedding_model = vector, model
        candidates = db.scalars(
            select(Post).where(
                Post.id != post.id,
                Post.id.not_in(excluded | companions),
                Post.ad_only == post.ad_only,
                Post.platform == post.platform,
                func.coalesce(Post.published_at, Post.scheduled_at, Post.created_at)
                >= at - timedelta(days=settings.duplicate_days),
                Post.status.in_(["approved", "scheduled", "publishing", "published", "awaiting_manual"]),
            )
        ).all()
        similarities = []
        for previous in candidates:
            other = previous.embedding
            if previous.embedding_model != model or not other:
                other, _ = providers.embedding(previous.caption)
            cosine = sum(a * b for a, b in zip(vector, other)) / max(
                math.sqrt(sum(a * a for a in vector) * sum(b * b for b in other)), 1e-12
            )
            similarities.append({"post_id": previous.id, "similarity": cosine})
        maximum = max([s["similarity"] for s in similarities], default=0)
        cross = db.scalar(
            select(Post.id).where(
                Post.id != post.id,
                Post.platform != post.platform,
                Post.ad_only == post.ad_only,
                Post.caption == post.caption,
                Post.status != "deleted",
            )
        )
        sources_missing = all(c["state"] == "unavailable" for c in source_checks)
        return maximum < settings.duplicate_threshold and not cross and sources_missing, {
            "maximum": maximum,
            "embedding_model": model,
            "cross_platform_identical": bool(cross),
            "repost_sources": source_checks,
            "excluded_unavailable_originals": sorted(excluded),
            "experiment_companions": sorted(companions),
        }

    check("duplicates", duplicates)
    context = {
        "caption": post.caption,
        "caption_parts": post.parts,
        "fact_ids": post.fact_ids,
        "facts": facts.model_dump(mode="json"),
        "product_constraints": current_constraints(),
        "campaign": post.campaign,
        "platform": post.platform,
        "product": post.product,
        "content_kind": post.kind,
        "media_kind": kind,
        "execution_mode": "live" if live else "dry_run",
        "public_publication": live,
        "at": at.isoformat(),
        **({"content_destination": PAID_DESTINATION} if post.ad_only else {}),
        "renderer_context": {
            "lead_in": "" if composed(post.parts) else profile.lead_in,
            "required_disclaimers": facts.required_disclaimers,
            "hashtags": [] if post.ad_only else facts.hashtags.get(post.platform, [])[: profile.hashtag_limit],
            "automatic_caption_disclosure": False,
            "disclosure_check": next(c.details | {"passed": c.passed} for c in results if c.name == "disclosure"),
        },
        "assets": [
            {
                "asset_id": a.id,
                "source": a.source,
                "asset_type": asset_type(a),
                "media": a.media,
                "product_family": a.tags.get("product_family") or a.tags.get("product"),
                "tags": a.tags,
                "rights": a.rights,
                "owner": a.owner,
                "rights_status": a.tags.get("rights_status") or a.rights,
                "rights_expire_at": a.rights_expire_at,
                "source_or_creation_record": {
                    "generator": a.generator,
                    "prompt": a.prompt,
                    "checksum": a.checksum,
                },
                "demo_only": a.demo_only,
            }
            for a in assets
        ],
    }

    def model_review():
        review = providers.review(context)
        coverage = not composed(post.parts) or (
            [c.part_index for c in review.part_checks] == list(range(len(post.parts)))
            and all(
                c.supported and c.fact_ids == part_fact_ids(post.parts[c.part_index]) and c.reasons
                for c in review.part_checks
            )
        )
        return (
            review.score >= settings.review_min_score and not review.unsupported_claims and coverage,
            review.model_dump() | {"complete_citation_review": bool(coverage)},
        )

    def vision_review():
        if kind != "screen_recording" and not needed and not any(a.tags.get("repair_routes") for a in assets):
            return True, {"reason": "Company media; AI vision check not required"}
        # Measured from the pixels, not judged from the sampled frames the visual check sees.
        frozen = still_clips(db, settings, assets)
        from social.studio.editing.video_repair import library_records

        library = library_records(db, settings, assets)
        result = providers.vision(assets, context | {"repair_library": library})
        approved = {text for f in selected for text in [f.text, *f.variants]}
        product_reviewed = not result.product_mismatches and (
            not facts.visual_guidance or result.product_rules_version == facts.visual_guidance.version
        ) and result.product_constraints_version == PRODUCT_CONSTRAINTS_VERSION
        details = result.model_dump() | {
            "product_rules_checked": bool(product_reviewed), "review_scope": "media_only",
            "product_constraints": current_constraints(),
            "repair_library_ids": [r["asset_id"] for r in library],
        }
        if result.request_conflict.strip():
            # Shown on the held post; automatic replacement stops because the shot itself must change.
            details["reasons"] = list(dict.fromkeys([
                *result.reasons, "The approved shot asks for something Tudelu doesn't make: "
                + result.request_conflict.strip()]))
        if not product_reviewed:
            details["reasons"] = list(details.get("reasons", result.reasons)) + result.product_mismatches
            if facts.visual_guidance and result.product_rules_version != facts.visual_guidance.version:
                details["reasons"].append("Visual review did not confirm the selected Builder product rules.")
            if result.product_constraints_version != PRODUCT_CONSTRAINTS_VERSION:
                details["reasons"].append("Visual review did not confirm the current owner product corrections.")
        if frozen:
            # The middle second of each frozen clip marks it for automatic replacement (clip_replace.flagged).
            details["still_clips"] = frozen
            for clip in frozen:
                details["video_defects"].append({
                    "second": middle_second(clip), "kind": "motion", "component": "camera",
                    "correction": "Use one gentle continuous camera push with natural movement in the scene.",
                    "needs_operation": False, "clean_start": 0, "clean_end": 0,
                })
            # First, so the post page's short list of reasons always shows it.
            details["reasons"] = [*map(still_reason, frozen), *details["reasons"]]
            details["problem_seconds"] = sorted({*details["problem_seconds"], *map(middle_second, frozen)})
        return not frozen and not result.video_defects and result.passed and product_reviewed and not (
            result.garbled_text or result.misused_logos or result.unexpected_people
            or result.request_conflict.strip()
        ) and all(c in approved for c in result.visible_claims), details

    if caption_only:
        context["review_scope"] = "published_caption"
        # The media is already public. Its original checks can substantiate the new wording.
        for name, key in (("vision_review", "visual_review"), ("audio_review", "audio_review")):
            prior = db.scalar(select(CheckResult).where(
                CheckResult.post_id == post.id, CheckResult.name == name
            ).order_by(CheckResult.id.desc()).limit(1))
            if prior:
                context[key] = {"passed": prior.passed, "details": prior.details}
    else:
        check("audio_review", lambda: review_audio(db, settings, assets, context, facts, at, providers))
        audio_check = results[-1]
        context["audio_review"] = {"passed": audio_check.passed, "details": audio_check.details}
        for record, asset in zip(context["assets"], assets):
            record["media"] = asset.media
        check("vision_review", vision_review)
        visual_check = results[-1]
        context["visual_review"] = {"passed": visual_check.passed, "details": visual_check.details}
    check("model_review", model_review)
    check(
        "live_readiness",
        lambda: (
            not live
            or (
                settings.ai_mode == "live"
                and settings.embedding_provider == "openai"
                and not facts.demo_only
                and not any(a.demo_only for a in assets)
            ),
            {"live": live, "demo_facts": facts.demo_only, "ai_mode": settings.ai_mode},
        ),
    )
    if not caption_only:
        editorial.apply_at_delivery(db, post, assets, results, live)
    db.flush()
    return results, assets


@usage.for_post
def run_gate(db, settings, post, *, human_actor=None, editorial_note=None, **kwargs):
    from social.ads.switches import ACTOR

    lock_post(db, post)
    if post.status != "generated":
        db.rollback()
        raise PostConflict("This post has already changed status. Refresh its page before running checks.")
    from social.assets.video_provenance import prepare_video_declarations
    from social.studio.editing.platform_media import prepare_for_review

    prepared, issue = prepare_for_review(db, settings, post)
    declared = prepare_video_declarations(db, settings, post)
    if (prepared or declared) and human_actor:
        # The approval was for the old file. Show the checked delivery copy for a fresh approval.
        human_actor = None
        post.human_review_required = True
    if post.ad_only and "live" not in kwargs and settings.ai_mode == "live":
        from social.ads.platforms import PAID_ONLY

        from .delivery_privacy import requires_simulation

        if post.platform in PAID_ONLY:
            kwargs["live"] = not requires_simulation(db, post)
    results, assets = evaluate(db, settings, post, preparation_issue=issue, **kwargs)
    transition(db, post, "checked", "Automated checks completed")
    accept = bool(human_actor) and human_actor != ACTOR and editorial_note is not None
    failures = [c.name for c in results if not c.passed and not (accept and editorial.can_accept(c))]
    if failures:
        post.human_approved_digest = ""
        transition(db, post, "held", ", ".join(failures))
    else:
        post.approved_digest = content_digest(post, assets)
        if human_actor:
            post.human_approved_digest = post.approved_digest
        if post.human_review_required and post.human_approved_digest != post.approved_digest:
            transition(db, post, "awaiting_review", "All checks passed; waiting for human review")
        else:
            reason = "All checks passed"
            if accept:
                warnings = ", ".join(c.name.replace("_", " ") for c in results if not c.passed)
                reason = "Approve anyway · " + (warnings or "No editorial findings on recheck")
                if editorial_note:
                    reason += " · " + editorial_note
            elif human_actor:
                reason = ("Approved without a person, as administrators allow; all checks passed"
                          if human_actor == ACTOR else "Human approved this media and caption; all checks passed")
            transition(db, post, "approved", reason, human_actor or "pipeline")
            if accept:
                editorial.record(db, post, results, human_actor, editorial_note, kwargs.get("live", False))
    from social.studio.editing.clip_replace import source_job

    repair_job = source_job(db, post)
    if repair_job and repair_job.brief.get("repair_routes"):
        vision = next((c for c in results if c.name == "vision_review"), None)
        if vision:
            repair_job.brief = repair_job.brief | {"repair_verdict": vision.passed}
    db.commit()
    if "vision_review" in failures:
        from social.studio.editing.clip_replace import auto_regenerate

        # Generated media the visual check rejected is made again without waiting for a person.
        auto_regenerate(db, settings, post)
    return results
