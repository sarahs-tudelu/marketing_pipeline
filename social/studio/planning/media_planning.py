"""Select references, plan a shared render and queue jobs for each destination."""

import hashlib
import math
from datetime import timedelta

from pydantic import ValidationError
from sqlalchemy import func, select

from social.assets.media_search import campaign_references, campaign_scores, campaign_visuals, library_media
from social.config import REAL_MEDIA_ONLY, VIDEO_ONLY, platform_name, profiles
from social.db import now, uid
from social.models import Account, Asset, MediaJob, Post
from social.studio.editing.edit_schema import RealEditPlan
from social.studio.planning.idea_signals import (
    END_CARD_SECONDS,
    MIN_CLIP_SECONDS,
    campaign_video_signals,
)
from social.website_context import website_snapshot

from ..editing.real_sources import no_real_media, real_choice
from ..generation.prompting import utf16_trim
from ..generation.runway import video_clip_limit
from ..generation.video_rules import AMBIENT_STYLES, music_tracks, next_ambient_style
from ..generation.video_segments import plan_segments
from ..generation.video_shape import requested_shapes
from ..shared_media import bind_destinations, render_platform
from .creative_brief import REFERENCE_TYPES, CreativeBrief, ending_logo, validate_sources

CONCEPTS = (
    ("detail", "Close-up of the system's materials, joints and finish in soft side light."),
    ("space", "Wide view of the installed system in its setting at human scale, natural light."),
    (
        "process",
        "The system in use: a MUTE partition retracting overhead, or light and shade moving across a fixed system.",
    ),
    ("daylight", "Light and shadow moving across the installed system through the day, warm editorial mood."),
    ("geometry", "Graphic composition of the system's lines and rhythm, restrained colors, clean lines."),
    ("seasonal", "The installed system in an inviting seasonal setting with subtle environmental movement."),
    ("focus", "One defining feature of the system with generous negative space and a slow push-in."),
    ("inspiration", "An unexpected viewpoint of the installed system, refined textures, calm atmosphere."),
)
# AI campaign posts are inspiration: each suggests a different place the products are used, so a campaign
# shows their range. The prompt writer fits a Tudelu system to it, or keeps the setting the idea names.
USE_CASES = (
    "a family home's backyard or patio",
    "a restaurant or cafe's outdoor seating",
    "a hotel, resort or poolside lounge",
    "an office building's entrance or courtyard",
    "a school, campus or hospital walkway",
    "a shopping center or storefront",
    "a rooftop terrace or apartment amenity deck",
    "a drive-through lane, parking area or carport",
    "an event venue, winery or garden terrace",
    "an indoor space divided or opened up for different uses",
)


def queue_jobs(db, settings, brief, *, campaign=None, sequence=0, snapshot=None):
    brief = CreativeBrief.model_validate(brief)
    live = any(settings.wants_live(p, db.get(Account, p)) for p in brief.platforms)
    sources = validate_sources(db, brief, live=live)
    batch = f"{campaign.id}:{sequence}" if campaign else uid()
    if brief.as_uploaded:
        return _queue_uploaded(db, settings, brief, snapshot, campaign, batch, live=live)
    platform_profiles = profiles(settings)
    video = (brief.operation in {"video", "video_edit"} or brief.real_format == "video"
             or bool(VIDEO_ONLY & set(brief.platforms)))
    platform = render_platform(brief.platforms, platform_profiles, video=video, shapes=requested_shapes(brief.prompt))
    values = _media_brief(db, settings, brief, sources, live, batch, platform, campaign, sequence, snapshot)
    jobs = []
    for destination in brief.platforms:
        profile = platform_profiles[destination]
        if (values["operation"] in {"video", "video_edit"} or values.get("real_format") == "video") and values["duration"] > profile.max_duration:
            raise ValueError(f"{destination}: choose a duration of at most {profile.max_duration:g} seconds")
        kind = values["kind"]
        if brief.kind == "mixed" and destination != platform:
            kind = _content_kind(db, destination, profile, _recent_choices(db, destination))
        jobs.append(_add_job(db, brief, campaign, batch, destination, values | {"kind": kind, "platforms": [destination]}))
    bind_destinations(db, next(j for j in jobs if j.platform == platform), jobs)
    return jobs


def _recent_choices(db, platform):
    return db.execute(
        select(
            MediaJob.post_id,
            MediaJob.brief["kind"].as_string().label("kind"),
            MediaJob.brief["concept"].as_string().label("concept"),
            MediaJob.brief["use_case"].as_string().label("use_case"),
        )
        .where(MediaJob.platform == platform)
        .order_by(MediaJob.created_at.desc(), MediaJob.id)
        .limit(16)
    ).all()


def _content_kind(db, platform, profile, recent):
    total, promotions = db.execute(
        select(func.count(), func.count().filter(Post.kind == "promotional")).where(
            Post.platform == platform, Post.status != "deleted", Post.created_at >= now() - timedelta(days=7)
        )
    ).one()
    pending = [job.kind for job in recent if not job.post_id]
    allowance = math.ceil((total + len(pending) + 1) * profile.promotional_ratio)
    return "promotional" if promotions + pending.count("promotional") + 1 <= allowance else "non_promotional"


def _media_brief(db, settings, brief, sources, live, batch, platform, campaign=None, sequence=0, snapshot=None):
    # Real project edits never call Runway; every other format may.
    generated = brief.operation != "real"
    if generated and settings.ai_mode == "live" and not settings.runway_api_key.get_secret_value():
        raise ValueError("RUNWAY_API_KEY is missing. Fill in .env and restart web/worker.")
    if (
        brief.operation != "audio"
        and settings.image_provider != "runway"
        and brief.operation in {"image", "mixed"}
    ):
        raise ValueError("Media Studio images require IMAGE_PROVIDER=runway")
    if brief.operation in {"video", "video_edit", "mixed"} and settings.video_provider != "runway":
        raise ValueError("Media Studio videos require VIDEO_PROVIDER=runway")
    if not campaign and (brief.operation == "mixed" or brief.kind == "mixed"):
        raise ValueError("Mixed format/content is for recurring campaigns; select a specific one-off format")
    snapshot = snapshot if snapshot is not None else (
        website_snapshot(settings) if brief.website and generated else {}
    )
    # One ambient style per batch, so each platform's version of the post sounds the same.
    style = next_ambient_style(db)
    campaign_media, scores = [], {}
    discover = (campaign and brief.operation in {"mixed", "real", "image", "video"}) or (
        brief.operation == "real" and not brief.reference_ids
    )
    if discover:
        campaign_media = (
            [a for a in sources if a.id in brief.reference_ids] if brief.reference_ids else
            library_media(db, product=brief.product, public=brief.rights != "not_public",
                          live=live or settings.ai_mode == "live", limit=None)
        )
        scores = campaign_scores(settings, f"{brief.product} {brief.prompt} {brief.trend_direction}".strip(), campaign_media)
    footage = brief.duration - END_CARD_SECONDS
    best_score = max(scores.values(), default=0)
    edit_sources = [a for a in campaign_media if a.media["mime"].startswith("video/")
                    and a.media["duration"] >= footage and scores[a.id] == best_score]
    signals = campaign_video_signals(brief.prompt) if brief.operation == "mixed" else {}
    video_requested = signals.get("video") or (
        bool(VIDEO_ONLY & set(brief.platforms)) and brief.operation in {"mixed", "real"})
    platform_profiles = profiles(settings)
    profile = platform_profiles[platform]
    recent = _recent_choices(db, platform)
    # Real project posts have no creative direction, so only AI posts count towards the rotation.
    used = [j.concept for j in recent if j.concept][: len(CONCEPTS) - 1]
    concept, direction = next(
        (c for c in CONCEPTS if c[0] not in used), CONCEPTS[sequence % len(CONCEPTS)]
    )
    # The renderer uses this profile for the master. Destination bindings retain the full audience.
    values = brief.model_dump() | {"platforms": [platform]}
    operation = brief.operation
    repeat = sequence  # Earlier batches of this campaign with the same format, for reference rotation.
    real = None
    # Pinterest takes only real media imported from Google Drive, so it gets a real project every batch.
    drive_only = platform in REAL_MEDIA_ONLY
    if operation in {"real", "mixed"}:
        # A mixed campaign alternates real projects with AI inspiration, so each kind has its own turn.
        turn = sequence // 2 if operation == "mixed" and not drive_only else sequence
        real = real_choice(
            db, brief.model_copy(update={"real_format": "video"}) if video_requested else brief,
            sources, profile, platform, turn, live=live, drive_only=drive_only, keep_order=not campaign,
            library=campaign_media if discover else None, scores=scores,
        )
        if (operation == "real" or drive_only) and not real:
            if not campaign and len(brief.platforms) == 1:
                raise ValueError(no_real_media(platform))
            # The worker can search again after Drive imports, using this occurrence's source policy.
            real = ("video" if video_requested or not profile.image_formats else brief.real_format or "photo", [], [])
    if operation == "mixed":
        options = ["image", "video"]
        if edit_sources and (not video_requested or signals["edit"]):
            # A Runway re-render of an uploaded video is AI media too.
            options.append("video_edit")
        if platform in VIDEO_ONLY or video_requested:
            options = [v for v in options if v != "image"]
        if real and (drive_only or sequence % 2 == 0):
            operation = "real"
        else:
            turn = sequence // 2 if real else sequence
            operation = options[turn % len(options)]
            repeat = turn // len(options)
    content_kind = brief.kind
    if content_kind == "mixed":
        content_kind = _content_kind(db, platform, profile, recent)
    if operation == "real":
        values = _real_values(db, settings, brief, values, real, platform, profile, batch, style, live=live)
        values["kind"] = content_kind
        values["real_library_scope"] = list(brief.reference_ids)
        values["allow_generated_fallback"] = brief.operation == "mixed" and not drive_only
        if values["allow_generated_fallback"]:
            values["website_snapshot"] = snapshot
            values["fallback_audio"] = {"audio_prompt": brief.audio_prompt, "audio_reference_ids": brief.audio_reference_ids}
        return values
    mime = REFERENCE_TYPES[operation]
    refs = [a.id for a in sources if a.id in brief.reference_ids and a.media["mime"].startswith(mime)]
    if discover:
        if operation in {"video", "video_edit"}:
            # Preserve the campaign's actual library scope for a later repair. Its generation
            # shortlist can be mostly stills even when matching recorded footage exists.
            values["repair_library_scope"] = list(brief.reference_ids)
        if operation == "video_edit":
            refs = [a.id for a in campaign_references(edit_sources, scores, repeat)]
        else:
            refs, originals = campaign_visuals(campaign_media, scores, repeat)
            if refs:
                values["campaign_reference_ids"] = refs
            if operation == "video" and not brief.shots:
                values["original_candidates"] = originals
    elif campaign and refs:
        offset = repeat % len(refs)
        refs = refs[offset:] + refs[:offset]
    refs = refs[: 3 if operation in {"image", "audio"} else 1]
    intent = (
        "Invite exploration of the system."
        if content_kind == "promotional"
        else "Editorial design inspiration rather than a sales pitch."
    )
    use_case = ""
    if campaign:
        shown = [j.use_case for j in recent if j.use_case][: len(USE_CASES) - 1]
        use_case = next((u for u in USE_CASES if u not in shown), USE_CASES[sequence % len(USE_CASES)])
    values.update(
        operation=operation,
        kind=content_kind,
        reference_ids=refs,
        concept=concept,
        use_case=use_case,
        direction=f"{direction} {intent}"
        + (f" Suggested use case, unless the campaign idea names a setting: {use_case}." if use_case else ""),
        # Visual prompts are written by the worker just before submission (social/studio/generation/prompting.py).
        generation_prompt=utf16_trim(brief.prompt) if operation == "audio" else "",
        website_snapshot=snapshot,
        seed=int(hashlib.sha256((batch + platform).encode()).hexdigest()[:8], 16),
        execution_mode=settings.ai_mode,
        runway_image_model=settings.runway_image_model,
        runway_video_model=settings.runway_video_model,
        runway_music_model=settings.runway_music_model,
        runway_audio_model=settings.runway_audio_model,
    )
    if operation in {"video", "video_edit"}:
        if brief.duration > profile.max_duration:
            raise ValueError(f"{platform}: choose a duration of at most {profile.max_duration:g} seconds")
        if brief.duration < END_CARD_SECONDS + MIN_CLIP_SECONDS:
            raise ValueError(
                f"Every video ends with the {END_CARD_SECONDS}-second Tudelu logo, so choose a length of at "
                f"least {END_CARD_SECONDS + MIN_CLIP_SECONDS} seconds"
            )
        # Every video ends with a cut to the logo, and every video has sound: calm ambient music
        # unless the brief describes other music or reworks uploaded audio.
        logo = ending_logo(db, brief, live=live)
        end_card = {"asset_id": logo.id, "seconds": END_CARD_SECONDS}
        values["end_card_asset_id"] = logo.id
        if not brief.audio_prompt.strip() and not brief.audio_reference_ids:
            values.update(audio_prompt=AMBIENT_STYLES[style][1], ambient_style=style)
        # Generated or edited footage; the logo end card is rendered locally after it.
        footage = brief.duration - (END_CARD_SECONDS if end_card else 0)
        maximum = 30 if operation == "video_edit" else video_clip_limit(settings.runway_video_model)
        shots = brief.shots if operation == "video" else []
        edit_source = db.get(Asset, refs[0]) if operation == "video_edit" and refs else None
        if edit_source and footage > 10 and edit_source.media["duration"] + 0.1 < footage:
            raise ValueError("The requested edit is longer than the selected source video")
        if (
            footage > maximum
            or end_card
            or len(shots) > 1
            or (edit_source and edit_source.media["duration"] > 30)
        ):
            segments = plan_segments(footage, maximum, len(shots) if len(shots) > 1 else None)
            if len(shots) > 1:
                # Each clip shows its planned setting and system; extra clips continue the nearest shot.
                for segment in segments:
                    segment["shot"] = shots[segment["index"] * len(shots) // len(segments)].model_dump()
            values["video_segments"] = segments
        values["end_card"] = end_card
        # A full-length music track for a plain soundtrack direction; seed_audio reworks uploaded bites.
        values["soundtrack_model"] = (
            "music" if values["audio_prompt"].strip() and not brief.audio_reference_ids else "seed_audio"
        )
    if operation == "image":
        values.update(audio_prompt="", audio_reference_ids=[], end_card_asset_id="")
    return values


def check_real_media(db, settings, brief, sources):
    """Accept a recurring campaign when at least one destination can start producing media."""
    if brief.operation not in {"real", "mixed"}:
        return
    for platform in brief.platforms:
        drive_only = platform in REAL_MEDIA_ONLY
        if brief.operation == "mixed" and not drive_only:
            return
        profile = profiles(settings)[platform]
        if real_choice(db, brief, sources, profile, platform, 0, drive_only=drive_only):
            return
    raise ValueError(no_real_media(brief.platforms[0]))


def _add_job(db, brief, campaign, batch, platform, values):
    job = MediaJob(
        campaign_id=campaign.id if campaign else None,
        batch_key=batch + ":" + platform,
        platform=platform,
        brief=values,
        state="planned" if brief.workflow == "next" and not campaign else "queued",
    )
    db.add(job)
    return job


def _real_values(db, settings, brief, values, real, platform, profile, batch, style, *, live=False):
    """The job brief of a real project post: candidate media chosen now, the edit planned when it runs."""
    real_format, media_ids, sound_ids = real
    values = values | {
        "operation": "real",
        "real_format": real_format,
        "reference_ids": media_ids,
        "audio_reference_ids": sound_ids,
        "audio_prompt": "",
        "shots": [],
        "concept": "",
        "direction": "",
        "use_case": "",
        "generation_prompt": "",
        "website_snapshot": {},
        "seed": int(hashlib.sha256((batch + platform).encode()).hexdigest()[:8], 16),
        "execution_mode": settings.ai_mode,
        "end_card": None,
        "end_card_asset_id": "",
        "prepared_edit": {},
    }
    try:
        # Sent back by the browser from the plan page, so it's read as untrusted until it validates.
        prepared = RealEditPlan.model_validate(
            {k: v for k, v in brief.prepared_edit.items() if k in RealEditPlan.model_fields}
        ) if brief.prepared_edit else None
    except ValidationError:
        prepared = None
    if (
        prepared
        and prepared.items
        and real_format == brief.real_format
        and {i.asset_id for i in prepared.items} <= set(media_ids)
        and {c.asset_id for c in prepared.audio} <= set(sound_ids)
    ):
        # The plan page's edit fits this platform's media; otherwise the worker plans another.
        values["prepared_edit"] = prepared.model_dump() | {
            k: str(brief.prepared_edit.get(k, ""))[:100] for k in ("planner", "version")
        }
    if real_format == "video":
        if brief.duration > profile.max_duration:
            raise ValueError(f"{platform}: choose a duration of at most {profile.max_duration:g} seconds")
        if brief.duration < END_CARD_SECONDS + MIN_CLIP_SECONDS:
            raise ValueError(
                f"Every video ends with the {END_CARD_SECONDS}-second Tudelu logo, so choose a length of at "
                f"least {END_CARD_SECONDS + MIN_CLIP_SECONDS} seconds"
            )
        logo = ending_logo(db, brief, live=live)
        tracks = music_tracks(db, live=live, public=brief.rights != "not_public")
        values |= {
            "end_card": {"asset_id": logo.id, "seconds": END_CARD_SECONDS},
            "end_card_asset_id": logo.id,
            # Library music for silent footage, the same for every platform of the batch.
            "ambient_track_id": tracks[0].id if tracks else "",
            "fallback_ambient_style": style,
        }
    return values


def _queue_uploaded(db, settings, brief, snapshot, campaign, batch, *, live=False):
    """Prepare the uploaded master once, keeping a binding for each destination."""
    # A video ends on the logo. The app's ambient music replaces its sound when chosen, and is
    # added anyway when the video turns out to be silent.
    logo = ending_logo(db, brief, live=live) if brief.operation == "video" else None
    style = next_ambient_style(db) if brief.operation == "video" else ""
    tracks = music_tracks(db, live=live, public=brief.rights != "not_public") if brief.operation == "video" else []
    result = []
    platform_profiles = profiles(settings)
    for platform in brief.platforms:
        profile = platform_profiles[platform]
        if brief.operation == "video" and brief.duration > profile.max_duration:
            raise ValueError(f"{platform}: choose a duration of at most {profile.max_duration:g} seconds")
        if brief.operation == "image" and platform in VIDEO_ONLY:
            name = platform_name(platform)
            raise ValueError(f"{name} requires video; untick {name} to post a photo")
        values = brief.model_dump() | {
            "platforms": [platform],
            "generation_prompt": "",
            "concept": "",
            "direction": "",
            "website_snapshot": snapshot or {},
            "seed": 0,
            "execution_mode": settings.ai_mode,
            "end_card": {"asset_id": logo.id, "seconds": END_CARD_SECONDS} if logo else None,
            "end_card_asset_id": logo.id if logo else "",
            # The same ambient music for every platform; only recorded as used when it is laid.
            "ambient_track_id": tracks[0].id if tracks else "",
            "fallback_ambient_style": style,
        }
        job = _add_job(db, brief, campaign, batch, platform, values)
        job.source_asset_ids = brief.reference_ids + brief.audio_reference_ids
        result.append(job)
    platform = render_platform(brief.platforms, platform_profiles, video=brief.operation == "video",
                               shapes=requested_shapes(brief.prompt))
    bind_destinations(db, next(j for j in result if j.platform == platform), result)
    return result


def queue_prompt(db, settings, brief, account):
    jobs = queue_jobs(db, settings, brief)
    for job in jobs:
        job.brief = job.brief | account
    return jobs
