"""Compose posts and apply Studio actions from forms or the JSON API."""

from social.ads.platforms import PAID_ONLY
from social.assets.provenance import real_drive_media_error, requires_ai_review
from social.studio.editing.clip_replace import needs_runway_music, replace_part
from social.studio.editing.platform_media import finish_video, platform_copy

from ..config import PLATFORMS, REAL_MEDIA_ONLY, platform_profile
from ..facts import Facts, caption_fact_ids, render
from ..models import FactSheet
from ..storage import load_assets
from .gate import run_gate
from .lifecycle import lock_post, transition
from .pipeline import delete_draft, draft, generate, rewrite_caption
from .retries import retry_post
from .scheduler import schedule


def apply_action(
    db,
    settings,
    post,
    action,
    actor,
    parts=None,
    revision_request="",
    reviewed_digest="",
    confirmed_removed=False,
    ad_platform=None,
    source_asset_id=None,
    ad_audience=None,
    note="",
):
    if action in {"check", "approve", "reject", "edit", "tiktok_status"}:
        lock_post(db, post)
    if action in {"check", "approve"} and not post.caption:
        db.rollback()
        raise ValueError("This post has no caption yet. Write a new caption first.")
    if action == "generate":
        generate(db, settings, post)
    elif action == "create-ad":
        from social.ads.promotions.creative_sources import from_studio_post

        post = from_studio_post(
            db,
            post,
            actor,
            ad_platform,
            asset_id=source_asset_id,
            settings=settings,
            audience=ad_audience or "general",
        )
    elif action == "rewrite":
        rewrite_caption(db, settings, post, actor, revision_request)
    elif action == "retry":
        post = retry_post(db, settings, post, actor)
    elif action == "availability":
        from .availability import check_post

        check_post(db, settings, post, actor)
    elif action == "repost":
        from .reposts import create

        post = create(db, settings, post, actor, confirmed_removed)
    elif action in {"delete", "restart"}:
        delete_draft(db, post, actor)
    elif action in {"approve", "approve_anyway"}:
        from .human_review import approve

        approve(db, settings, post, actor, reviewed_digest, anyway=action == "approve_anyway", note=note)
        if post.status == "approved" and not post.ad_only:
            schedule(db, settings, post)
    elif action == "stop":
        from .human_review import stop

        stop(db, post, actor)
    elif action == "check":
        if post.status in {"held", "awaiting_review"}:
            transition(db, post, "generated", "Requested automated recheck", actor)
        run_gate(db, settings, post)
    elif action == "schedule":
        schedule(db, settings, post)
    elif action == "reject":
        transition(db, post, "failed", "Rejected by internal user", actor)
        db.commit()
    elif action == "edit":
        if post.status not in {"held", "draft", "awaiting_review"}:
            raise ValueError("Only held/draft posts are editable")
        from .human_review import require_no_replacement

        require_no_replacement(db, post)
        if post.status != "draft":
            transition(db, post, "draft", "Edited; approval invalidated", actor)
        facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
        post.parts = parts
        post.fact_ids = caption_fact_ids(parts)
        post.ai_disclosure = any(requires_ai_review(a) for a in load_assets(db, post.asset_ids))
        post.caption = render(
            parts,
            platform_profile(settings, post.platform, paid=post.ad_only),
            facts,
            post.platform,
            settings,
            paid=post.ad_only,
        )
        post.approved_digest = ""
        post.human_review_required, post.human_approved_digest = True, ""
        transition(db, post, "generated", "Edited caption and fact citations", actor)
        db.commit()
        run_gate(db, settings, post)
    elif action == "finish_video":
        # Posts made before every video had sound and the logo ending: the app adds them itself.
        if post.status not in {"held", "awaiting_review"} or not post.caption:
            raise ValueError(
                "Only a held or unapproved post with a caption can get the logo ending and sound"
            )
        from .human_review import require_no_replacement

        require_no_replacement(db, post)
        if needs_runway_music(db, post):
            # A generated video gets its ambient music from Runway, and the logo ending when it is
            # assembled again; the new post replaces this one.
            replace_part(db, post, "music", "", actor)
            return {"id": post.id, "status": post.status}
        assets = load_assets(db, post.asset_ids)
        if None in assets:
            raise ValueError("Media this post uses is missing from the asset library")
        finished = [finish_video(db, settings, a, post.platform) for a in assets]
        if [a.id for a in finished] == post.asset_ids:
            raise ValueError("This post's video already has sound and ends with the Tudelu logo")
        transition(db, post, "draft", "Added the logo ending and sound; approval invalidated", actor)
        post.asset_ids = [a.id for a in finished]
        post.ai_disclosure = any(requires_ai_review(a) for a in finished)
        post.approved_digest = ""
        post.human_review_required, post.human_approved_digest = True, ""
        transition(db, post, "generated", "Video now has sound and ends with the Tudelu logo", actor)
        db.commit()
        run_gate(db, settings, post)
    elif action == "tiktok_status":
        if post.platform != "tiktok" or post.status != "awaiting_manual":
            raise ValueError("Only TikTok inbox posts may be reconciled here")
        if post.dry_run:
            raise ValueError("Simulated inbox delivery cannot be confirmed as public")
        from ..adapters import adapter

        selected = adapter(settings, db, post)
        result = selected.get_status(post.remote_id)["data"]
        if result["status"] == "PUBLISH_COMPLETE":
            ids = result.get("publicaly_available_post_id", [])
            if ids:
                from ..models import PostAvailability

                availability = db.get(PostAvailability, post.id)
                if availability is None:
                    availability = PostAvailability(post_id=post.id)
                    db.add(availability)
                availability.public_ids = [str(i) for i in ids]
            # The status endpoint does not return a canonical profile/share URL.
            # Use a platform-returned URL when the optional Display API scope exists.
            if ids and "video.list" in selected.credentials.get("scope", ""):
                try:
                    videos = selected.direct(
                        "POST",
                        f"{selected.base}/video/query/",
                        params={"fields": "id,share_url"},
                        json={"filters": {"video_ids": [str(ids[0])]}},
                    )["data"]["videos"]
                    post.live_url = videos[0].get("share_url", "") if videos else ""
                except Exception:
                    pass  # Publication is confirmed even when its share URL is unavailable.
            transition(db, post, "published", "TikTok API confirmed manual publication", actor)
            db.commit()
        elif result["status"] == "FAILED":
            transition(db, post, "failed", "TikTok API reports failed delivery", actor)
            db.commit()
    else:
        raise ValueError("Unknown action")
    return {"id": post.id, "status": post.status}


def compose_post(db, settings, values):
    asset_ids = values["asset_ids"]
    assets = load_assets(db, asset_ids)
    if not assets or any(asset is None or asset.removed_at is not None for asset in assets):
        raise ValueError("Choose a photo or video from the asset library")
    if values["platform"] in REAL_MEDIA_ONLY:
        # Real Drive media only; a resized copy is made when the original doesn't fit the platform.
        if error := real_drive_media_error(db, assets):
            raise ValueError(error)
        asset_ids = [platform_copy(db, settings, a, values["platform"]).id for a in assets]
    elif values["platform"] in PLATFORMS and not (values.get("ad_only") and values["platform"] in PAID_ONLY):
        # Every video has sound and ends with the logo; a copy gets them when the original lacks them.
        # A YouTube ad placed through Google Ads keeps its media as it is, like the other console ads.
        asset_ids = [finish_video(db, settings, a, values["platform"]).id for a in assets]
    return draft(
        db,
        values["platform"],
        values["campaign"],
        asset_ids,
        values["facts_id"],
        values["product"],
        values["kind"],
        ad_only=values.get("ad_only", False),
    )
