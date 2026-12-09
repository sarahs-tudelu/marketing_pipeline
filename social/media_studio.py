"""Advance scheduled campaigns and process media jobs through rendering and post creation."""

import hashlib
from datetime import timedelta

from sqlalchemy import select, update

from .config import REAL_MEDIA_ONLY, platform_name, profiles
from .creative_brief import REFERENCE_TYPES as REFERENCE_TYPES
from .creative_brief import CreativeBrief, validate_sources
from .creative_brief import check_logo as check_logo
from .creative_brief import ending_logo as ending_logo
from .db import now
from .delivery_privacy import requires_simulation
from .idea_plan import END_CARD_SECONDS, MIN_CLIP_SECONDS
from .lifecycle import transition
from .media_planning import CONCEPTS as CONCEPTS
from .media_planning import USE_CASES as USE_CASES
from .media_planning import _media_brief, queue_jobs
from .media_planning import check_real_media as check_real_media
from .models import Account, Asset, Control, MediaCampaign, MediaJob, Post
from .pipeline import draft
from .platform_media import ambient_sound as ambient_sound
from .platform_media import finish_video as finish_video
from .platform_media import fitted_copy, music_asset, real_ambient
from .platform_media import platform_copy as platform_copy
from .prompting import write_prompt
from .provenance import requires_ai_review
from .provider_errors import ProviderError
from .real_edit import NoMatchingMedia
from .recovery import runway_failure
from .renditions import image_rendition, logo_card, video_sequence
from .rights import combined_rights
from .runway import Runway, job_settings, payload_for
from .shared_media import (
    VISUAL_DIRECTION,
    SharedMediaUnavailable,
    check_shared_source,
    compatible_render,
    has_live_destination,
    independent_brief,
    media_enabled,
    media_platform,
    restore_ad_revision_profile,
    runnable_jobs,
)
from .storage import ingest, source_files, storage
from .video_rules import (
    AMBIENT_STYLES,
    NO_LOGO,
    default_logo,
    fit_track,
    has_sound,
    next_ambient_style,
    seed_for,
)
from .video_segments import (
    current_segment,
    edit_reference,
    original_shots,
    playback_rates,
    save_segment_prompt,
    segment_brief,
    sequence_clip,
)
from .video_shape import brief_shape, fits_shape, video_size
from .website_context import WebsiteContextError
from .website_context import WebsiteText as WebsiteText
from .website_context import website_retry_after as website_retry_after
from .website_context import website_snapshot as website_snapshot


def activate_planned_jobs(db, settings):
    from .automation import can_automate

    if not can_automate(db, settings):
        return
    activated = set()
    for job in db.scalars(select(MediaJob).where(
        MediaJob.state == "planned", MediaJob.brief["media_owner_id"].as_string().is_(None)
    ).order_by(MediaJob.created_at)).all():
        if not can_automate(db, settings):
            return
        destinations = set(job.brief.get("media_destinations", [job.platform]))
        if not media_enabled(db, job) or destinations & activated:
            continue
        running = select(MediaJob.id).where(MediaJob.state.in_(["queued", "submitting", "running", "rendering"]))
        busy = db.scalar(select(MediaJob.id).where(
            MediaJob.platform.in_(destinations),
            MediaJob.id.in_(running) | MediaJob.brief["media_owner_id"].as_string().in_(running),
        ).limit(1))
        if busy:
            continue
        changed = db.execute(update(MediaJob).where(MediaJob.id == job.id, MediaJob.state == "planned").values(state="queued"))
        db.commit()
        if changed.rowcount:
            activated.update(destinations)


def replenish_campaigns(db, settings):
    from .ads.ideas import direction_current
    from .automation import can_automate
    from .campaigns import lock_campaign
    from .media_queue import campaign_wait_reason

    if not can_automate(db, settings) or settings.ai_mode != "live":
        return
    due = db.scalars(select(MediaCampaign.id).where(
        MediaCampaign.enabled.is_(True), MediaCampaign.next_run_at <= now()
    )).all()
    for campaign_id in due:
        if not can_automate(db, settings):
            return
        campaign = lock_campaign(db, campaign_id)
        if not campaign or not campaign.enabled or campaign.next_run_at > now():
            db.commit()
            continue
        brief = CreativeBrief.model_validate(campaign.brief, context={"stored": True})
        if reason := campaign_wait_reason(db, campaign):
            campaign.error = reason
            db.commit()
            continue
        from .adapters import ADAPTERS

        accounts = [db.get(Account, p) for p in brief.platforms]
        if any(a is None or a.paused for a in accounts) or (not brief.ad_only and any(
            not settings.wants_live(a.platform, a) or ADAPTERS[a.platform](settings, db, None).dry
            for a in accounts
        )):
            campaign.error = ("Waiting for selected platforms to be unpaused." if brief.ad_only
                              else "Waiting for selected platforms to be live, connected and unpaused.")
            db.commit()
            continue
        try:
            # Roll back a partial batch on error while keeping the campaign locked until its status is saved.
            with db.begin_nested():
                pending = campaign.brief.get("next_trend_direction")
                apply_direction = pending and direction_current(pending, now().date())
                if apply_direction:
                    brief = brief.model_copy(update={"trend_direction": pending["direction"]})
                jobs = queue_jobs(db, settings, brief, campaign=campaign, sequence=campaign.sequence)
                if pending:
                    campaign.brief = {k: v for k, v in campaign.brief.items() if k != "next_trend_direction"}
                if apply_direction:
                    campaign.brief = campaign.brief | {"last_trend_direction": pending}
                    for job in jobs:
                        job.brief = job.brief | {"trend_idea": pending}
            for job in jobs:
                job.brief = job.brief | {k: campaign.brief[k] for k in ("prompted_by", "prompted_by_label") if k in campaign.brief}
            campaign.sequence += 1
            campaign.next_run_at = now() + timedelta(hours=brief.interval_hours)
            campaign.error = ""
            db.commit()
        except WebsiteContextError as exc:
            campaign.error = str(exc)
            if exc.retryable:
                campaign.next_run_at = now() + timedelta(seconds=max(300, exc.retry_after))
                campaign.error += f" Campaign remains enabled; next attempt at {campaign.next_run_at.isoformat()} UTC."
            else:
                campaign.enabled = False
            db.commit()
        except ValueError as exc:
            campaign.error = str(exc)
            campaign.enabled = False
            db.commit()


def _save_output(db, settings, job, data):
    from .reference_grounding import current_plan

    if job.brief.get("active_generation") == "scene":
        from .scene_generation import save_scene

        save_scene(db, settings, job, data)
        return
    if job.brief.get("active_generation") == "repair_keyframe":
        from .video_repair import save_keyframe
        save_keyframe(db, settings, job, data)
        return
    brief = segment_brief(job)
    segment = current_segment(job) if job.stage == "visual" else None
    is_audio = job.stage == "audio" or brief["operation"] == "audio"
    model = (
        (settings.runway_music_model if brief.get("soundtrack_model") == "music" else settings.runway_audio_model)
        if is_audio
        else (
            settings.runway_image_model
            if brief["operation"] == "image"
            else settings.runway_edit_model
            if brief["operation"] == "video_edit"
            else settings.runway_video_model
        )
    )
    if job.brief.get("active_generation") == "repair_edit":
        model = "aleph2"
    if not is_audio and job.brief.get("active_generation") == "repair_edit" and segment:
        from .video_repair import source_for_repair
        source_for_repair(db, job, segment["repair"])
    reference_plan = current_plan(job) if not is_audio else None
    reference_ids = ([r["asset_id"] for r in reference_plan["references"] if r.get("asset_id")]
                     if reference_plan else brief["reference_ids"])
    if reference_plan and reference_plan.get("scene_reference"):
        reference_ids += [reference_plan["scene_reference"]["asset_id"]]
    if segment and (repair := segment.get("repair")) and repair["route"] == "aleph":
        reference_ids.append(repair["source_id"])
        if repair.get("keyframe"):
            reference_ids.append(repair["keyframe"]["asset_id"])
    refs = [db.get(Asset, i) for i in dict.fromkeys(reference_ids + brief["audio_reference_ids"])]
    expiries = [a.rights_expire_at for a in refs if a.rights_expire_at]
    prompt = brief["audio_prompt"] if job.stage == "audio" else brief["generation_prompt"]
    extension = (
        ("wav" if data.startswith(b"RIFF") else "mp3")
        if is_audio
        else ("png" if brief["operation"] == "image" else "mp4")
    )
    asset = ingest(
        db,
        settings,
        data,
        f"runway-{job.id}-{job.stage}{'-' + str(segment['index'] + 1) if segment else ''}.{extension}",
        source="ai_edited" if refs else "ai_generated",
        generator=("fixture/runway/" if brief["execution_mode"] == "fixture" else "runway/") + model,
        prompt=prompt,
        rights=combined_rights(brief["rights"], refs),
        owner=brief.get("owner", ""),
        rights_expire_at=min(expiries) if expiries else None,
        demo_only=brief["execution_mode"] == "fixture" or any(a.demo_only for a in refs),
        tags={
            "product": brief["product"],
            "campaign": brief["campaign"],
            "source_asset_ids": [a.id for a in refs],
            "runway_task_id": job.task_id,
            "reference_provenance": [
                {"asset_id": a.id, "checksum": a.checksum, "tags": a.tags, "rights": a.rights} for a in refs
            ],
            **({"reference_plan": reference_plan} if reference_plan else {}),
            "media_job_id": job.id,
            "website_snapshot": brief["website_snapshot"],
            "creative_brief": {k: brief[k] for k in ("prompt", "concept", "kind")}
            | {"system": (segment or {}).get("system") or brief.get("depicted_system", "")},
            "generated_audio": is_audio,
            "audio_prompt": brief["audio_prompt"],
            **({"audio_fallback": brief["audio_fallback"]} if is_audio and brief.get("audio_fallback") else {}),
            **({"video_segment": {"index": segment["index"], "start": segment["start"],
                                   "duration": segment["duration"], "input_asset_id": segment.get("input_asset_id")}}
               if segment else {}),
        },
    )
    job.source_asset_ids = job.source_asset_ids + [asset.id]
    job.task_history = job.task_history + [{"stage": job.stage, "task_id": job.task_id, "model": model,
                                           **({"segment_index": segment["index"], "output_asset_id": asset.id,
                                               "prompt": prompt, "duration": segment["duration"]} if segment else {})}]
    if segment:
        job.brief = job.brief | {"video_segments": [s | {"output_asset_id": asset.id} if s["index"] == segment["index"] else s
                                                 for s in job.brief["video_segments"]]}
    job.task_id, job.submitted_at = "", None
    if segment and current_segment(job):
        job.state = "queued"
        db.commit()
        return
    # A clip regeneration reuses the finished video's soundtrack instead of composing another.
    job.state = "queued" if not is_audio and brief["audio_prompt"] and not brief.get("soundtrack_asset_id") else "rendering"
    if job.state == "queued":
        job.stage = "audio"
    db.commit()


def _uploaded_copy(db, settings, job, first, originals):
    """The platform copy of the admin's own photo or video, with an uploaded soundtrack and logo card."""
    from .gate import media_errors

    brief = job.brief
    profile = profiles(settings)[job.platform]
    sound = next((a for a in originals if a.media["mime"].startswith("audio/")), None)
    soundtrack = None
    if sound:
        soundtrack = storage(settings).read(sound.storage_key)
        if hashlib.sha256(soundtrack).hexdigest() != sound.checksum:
            raise ValueError("Soundtrack integrity failed before creating the video")
    video = brief["operation"] == "video"
    end_card = brief.get("end_card") if video else None
    logo = db.get(Asset, end_card["asset_id"]) if end_card else None
    if end_card and not logo:
        raise ValueError("The end-card logo is missing from the asset library; upload it and create the post again")
    duration = brief["duration"]
    live = has_live_destination(db, settings, job)
    if video and not logo:
        # Planned before every video ended on the logo: the card follows the planned footage.
        logo = default_logo(db, live=live)
        if not logo:
            raise ValueError(NO_LOGO)
        end_card = {"asset_id": logo.id, "seconds": END_CARD_SECONDS}
        duration += END_CARD_SECONDS
    data, extension, sound_tags = fitted_copy(
        settings,
        first,
        profile,
        job.platform,
        duration=duration,
        soundtrack=soundtrack,
        logo=logo,
        card_seconds=end_card["seconds"] if end_card else 0,
        ambient=real_ambient(
            db,
            live=live,
            public=brief["rights"] != "not_public",
            track_id=brief.get("ambient_track_id", ""),
            style=brief.get("fallback_ambient_style", ""),
        )
        if video
        else None,
        replace_sound=bool(brief.get("ambient_music")),
        seed=seed_for(job.batch_key.rsplit(":", 1)[0]),
        shape=brief_shape(brief, job.platform) if video else "",
    )
    music = music_asset(db, sound_tags)
    used = [a for a in [first, sound, logo, music] if a]
    end_card_tag = {
        "asset_id": logo.id,
        "checksum": logo.checksum,
        "seconds": end_card["seconds"],
        "note": "The final seconds show Tudelu's official logo, supplied as company media and added by the app.",
    } if logo else None
    result = ingest(
        db,
        settings,
        data,
        f"{job.platform}-{job.id}.{extension}",
        source=first.source,
        rights=combined_rights(first.rights, [a for a in [sound, logo, music] if a]),
        owner=first.owner,
        rights_expire_at=min([a.rights_expire_at for a in used if a.rights_expire_at], default=None),
        customer_permission=first.customer_permission,
        permission_reference=first.permission_reference,
        demo_only=any(a.demo_only for a in used),
        tags=first.tags
        | {
            "source_asset_ids": [a.id for a in used],
            "rendition": {"platform": job.platform, "original_asset_id": first.id},
            "media_job_id": job.id,
            "as_uploaded": True,
            "generated_audio": False,
            "creative_brief": {"prompt": brief["prompt"], "kind": brief["kind"], "concept": ""},
            **({"soundtrack_asset_id": sound.id} if sound else {}),
            **({"end_card": end_card_tag} if end_card_tag else {}),
            **sound_tags,
        },
    )
    errors = media_errors([result], profile, job.platform)
    if errors:
        raise ValueError(f"Your media doesn't fit {platform_name(job.platform)}: " + ", ".join(errors))
    return result


def _finish(db, settings, job):
    from .visual_context import ensure_visual_summary

    brief = job.brief
    originals = [db.get(Asset, i) for i in job.source_asset_ids]
    # A redone single take is saved after the reused music, so pick the first picture, not the first source.
    first = next((a for a in originals if not a.media["mime"].startswith("audio/")), originals[0])
    summary_settings = settings.model_copy(update={"ai_mode": brief["execution_mode"]})
    for original in originals:
        ensure_visual_summary(db, summary_settings, original)
        db.commit()
    if job.output_asset_id:
        result = db.get(Asset, job.output_asset_id)
    elif brief["operation"] == "audio":
        result = first
    elif brief.get("as_uploaded"):
        result = _uploaded_copy(db, settings, job, first, originals)
    elif brief["operation"] == "real":
        from .real_edit import real_copy

        result = real_copy(db, settings, job)
    else:
        platform = media_platform(job)
        profile = profiles(settings)[platform]
        end_card = brief.get("end_card") if brief["operation"] != "image" else None
        logo = db.get(Asset, end_card["asset_id"]) if end_card else None
        if end_card and not logo:
            raise ValueError("The end-card logo is missing from the asset library; upload it and create the post again")
        sound_tags = {}
        inserts = []
        if brief["operation"] == "image":
            data = storage(settings).read(first.storage_key)
            if hashlib.sha256(data).hexdigest() != first.checksum:
                raise ValueError("Source integrity failed before creating the publishing rendition")
            data = image_rendition(data, profile.image_width, profile.image_height,
                                   source=first.source, generator=first.generator)
            name = f"{job.platform}-{job.id}.jpg"
        else:
            inserts = original_shots(db, brief)
            visuals = [a for a in originals if not a.media["mime"].startswith("audio/")]
            with source_files(settings, visuals + inserts) as files:
                sound_asset = next((a for a in originals if a.media["mime"].startswith("audio/")), None)
                soundtrack = storage(settings).read(sound_asset.storage_key) if sound_asset else None
                if not logo:
                    # Planned before every video ended on the logo: the card is added after the footage.
                    logo = default_logo(db, live=has_live_destination(db, settings, job))
                    if not logo:
                        raise ValueError(NO_LOGO)
                    end_card = {"asset_id": logo.id, "seconds": END_CARD_SECONDS}
                # The shape the idea asks for, or the platform's; footage of another shape is fitted into it.
                size = video_size(profile, brief_shape(brief, platform))
                if brief.get("video_segments"):
                    clips = [sequence_clip(db, segment, files, size) for segment in brief["video_segments"]]
                else:
                    clips = [(files[first.id], 0, brief["duration"])]
                excess = sum(c[2] for c in clips) + end_card["seconds"] - profile.max_duration
                if excess > 0:
                    clips[-1] = clips[-1][:2] + (max(MIN_CLIP_SECONDS, clips[-1][2] - excess),)
                sound_tags = {"video_sound": "music" if sound_asset else "own"}
                if soundtrack is not None:
                    if hashlib.sha256(soundtrack).hexdigest() != sound_asset.checksum:
                        raise ValueError("Soundtrack integrity failed before assembly")
                    if brief.get("audio_fallback"):
                        # Seed Audio has no duration parameter. Keep its original bytes and fit only
                        # the publishing copy, including the logo ending, before full-stream audio review.
                        seconds = sum(c[2] for c in clips) + end_card["seconds"]
                        soundtrack = fit_track(soundtrack, seconds)
                        sound_tags.update(audio_fallback=brief["audio_fallback"], soundtrack_fit={
                            "asset_id": sound_asset.id, "checksum": sound_asset.checksum,
                            "generator": sound_asset.generator, "source_seconds": sound_asset.media["duration"],
                            "seconds": seconds, "looped": sound_asset.media["duration"] < seconds,
                            "crossfade_seconds": 2.0, "fade_out_seconds": 1.5,
                        })
                if soundtrack is None and not any(has_sound(c[0]) for c in clips):
                    # Planned before every video had sound: Runway composes calm ambient music first,
                    # then the video is assembled with it.
                    style = next_ambient_style(db)
                    job.brief = job.brief | {
                        "audio_prompt": AMBIENT_STYLES[style][1],
                        "ambient_style": style,
                        "soundtrack_model": "music",
                        "soundtrack_asset_id": "",
                    }
                    job.stage, job.state = "audio", "queued"
                    db.commit()
                    return
                logo_data = storage(settings).read(logo.storage_key)
                if hashlib.sha256(logo_data).hexdigest() != logo.checksum:
                    raise ValueError("Logo integrity failed before creating the end card")
                card = logo_card(logo_data, *size, end_card["seconds"])
                clips.append((card, 0, end_card["seconds"]))
                data = video_sequence(clips, *size, soundtrack,
                                      require_full_duration=bool(brief.get("video_segments")),
                                      playback_rates=playback_rates(db, brief["video_segments"], soundtrack) + [1]
                                      if brief.get("video_segments") else None)
                name = f"{job.platform}-{job.id}.mp4"
        # A multi-clip video records every clip's prompt, not only the first clip's.
        clip_prompts = [f"Clip {s['index'] + 1}: {s['prompt']}" for s in brief.get("video_segments", []) if s.get("prompt")]
        used_media = originals + inserts + ([logo] if logo else [])
        source_ids = brief["reference_ids"] + brief.get("grounded_reference_ids", []) + brief["audio_reference_ids"]
        if brief.get("repair_routes"):
            # The output clips carry their own ancestry. A discarded scene isn't an input to a library cut.
            source_ids = []
        source_ids += [a.id for a in used_media]
        source = "ai_edited" if inserts else first.source
        generator = first.generator
        prompt = " ".join(clip_prompts) if len(clip_prompts) > 1 or (inserts and clip_prompts) else first.prompt
        if inserts:
            ai_inputs = [a for a in used_media if requires_ai_review(a)]
            source = "ai_edited" if ai_inputs else "company"
            generator = first.generator or next((a.generator for a in ai_inputs if a.generator), None)
            prompt = (prompt or brief["prompt"]) if ai_inputs else None
        result = ingest(
            db,
            settings,
            data,
            name,
            source=source,
            generator=generator,
            prompt=prompt,
            rights=combined_rights(first.rights, used_media),
            owner=first.owner,
            rights_expire_at=min(
                [a.rights_expire_at for a in used_media if a.rights_expire_at], default=None
            ),
            demo_only=any(a.demo_only for a in used_media),
            tags=first.tags
            | {
                "source_asset_ids": list(dict.fromkeys(source_ids)),
                "rendition": {"platform": job.platform, "original_asset_id": first.id},
                "media_job_id": job.id,
                **({"replaces": brief["replaces"]} if brief.get("replaces") else {}),
                **({"repair_routes": brief["repair_routes"],
                    "creative_brief": {k: brief.get(k, "") for k in ("prompt", "concept", "kind")},
                    **({"asset_type": "ai_concept"} if source in {"ai_generated", "ai_edited"} else {})}
                   if brief.get("repair_routes") else {}),
                "generated_audio": any(a.media["mime"].startswith("audio/") and requires_ai_review(a) for a in originals),
                **({"video_sequence": brief["video_segments"], "requested_duration": brief["duration"]}
                   if brief.get("video_segments") else {}),
                **({"end_card": {
                    "asset_id": logo.id,
                    "checksum": logo.checksum,
                    "seconds": end_card["seconds"],
                    "note": "The final seconds show Tudelu's official logo, supplied as company media and "
                    "added by the app after generation.",
                }} if logo else {}),
                **sound_tags,
            },
        )
        from .gate import media_errors

        errors = media_errors([result], profile, platform)
        if errors:
            raise ValueError("Generated rendition failed platform checks: " + ", ".join(errors))
    job.output_asset_id = result.id
    # Keep the rendition on summary failure; resume never regenerates or re-renders it.
    db.commit()
    ensure_visual_summary(db, summary_settings, result)
    db.commit()
    if job.brief.get("media_destinations"):
        _finish_batch(db, settings, job, result)
    else:
        _complete_job(db, job, result, settings=settings)


def _finish_batch(db, settings, owner, result):
    from .gate import media_errors
    from .human_review import lock_delivery
    from .provenance import real_drive_media_error

    # Publish the bindings together. A failed fit or a retry reuses the saved master.
    lock_delivery(db)
    db.refresh(owner)
    if owner.state == "complete":
        return
    destinations = owner.brief["media_destinations"]
    db.refresh(result)
    check_shared_source(
        db, owner, result, live=has_live_destination(db, settings, owner) or owner.brief["execution_mode"] == "live",
        public=owner.brief.get("rights") != "not_public",
    )
    if REAL_MEDIA_ONLY.intersection(destinations) and (error := real_drive_media_error(db, [result])):
        raise ValueError(error)
    renditions = [result]
    platform_profiles = profiles(settings)
    for platform, member_id in destinations.items():
        member = db.get(MediaJob, member_id)
        if member.id == owner.id:
            asset = result
        else:
            profile = platform_profiles[platform]
            # A destination the idea asks another shape for gets its own copy (social/video_shape.py).
            wanted = brief_shape(owner.brief, platform) if result.media["mime"].startswith("video/") else ""
            asset = result if owner.brief["operation"] == "audio" else next(
                (a for a in renditions if not media_errors([a], profile, platform) and fits_shape(a.media, wanted)),
                None,
            )
            if asset is None:
                data, extension, _ = fitted_copy(settings, result, profile, platform, shape=wanted)
                asset = ingest(
                    db, settings, data, f"{platform}-{owner.id}.{extension}", source=result.source,
                    generator=result.generator, prompt=result.prompt, rights=result.rights, owner=result.owner,
                    rights_expire_at=result.rights_expire_at, customer_permission=result.customer_permission,
                    permission_reference=result.permission_reference, demo_only=result.demo_only,
                    tags=result.tags | {"source_asset_ids": [result.id],
                                        "rendition": {"platform": platform, "original_asset_id": result.id}},
                )
                if errors := media_errors([asset], profile, platform):
                    raise ValueError(f"Shared media cannot be fitted for {platform}: " + ", ".join(errors))
                renditions.append(asset)
            member.brief = {k: v for k, v in owner.brief.items() if k not in {
                "media_destinations", "replaces", "failed_tasks", "task_history", "active_generation",
            }} | member.brief
            member.source_asset_ids = list(owner.source_asset_ids)
        _bind_post(db, member, asset)
    db.commit()


def _complete_job(db, job, result, *, settings=None):
    from .human_review import lock_delivery

    if job.brief["create_posts"]:
        lock_delivery(db)
    _bind_post(db, job, result, settings=settings)
    db.commit()


def _bind_post(db, job, result, *, settings=None):
    brief = job.brief
    job.output_asset_id = result.id
    if brief["create_posts"] and not job.post_id:
        campaign = db.get(MediaCampaign, job.campaign_id, populate_existing=True) if job.campaign_id else None
        replaced = brief.get("replaces")
        held = db.get(Post, replaced["post_id"], populate_existing=True) if replaced else None
        if held:
            # The shared master can belong to another platform with a different caption brief.
            job.brief = brief = brief | {"kind": held.kind, "campaign": held.campaign,
                                         "facts_id": held.facts_id, "product": held.product}
        automatic = bool(job.campaign_id)
        if replaced:
            automatic = bool(
                held and held.status == "held" and replaced.get("auto_attempt") and brief.get("workflow") == "automatic"
            )
        ad_only = bool(brief.get("ad_only") or (held and held.ad_only))
        assets = [result]
        if brief.get("render_platform"):
            from .ads.console import revised_assets

            if not held or not held.ad_only or held.platform != job.platform:
                raise ValueError("The ad draft for this media revision is unavailable.")
            assets = revised_assets(db, settings, held, replaced["asset_id"], result)
            job.output_asset_id = assets[held.asset_ids.index(replaced["asset_id"])].id
        post = draft(
            db,
            job.platform,
            brief["campaign"],
            [asset.id for asset in assets],
            brief["facts_id"],
            brief["product"],
            brief["kind"],
            commit=False,
            human_review_required=ad_only or not automatic,
            ad_only=ad_only,
        )
        if brief.get("render_platform"):
            from .ads.console import carry_revised_copy

            carry_revised_copy(db, held, post, assets, replaced["requested_by"])
        elif held and held.ad_only:
            post.style_tags = dict(held.style_tags or {})
        post.prompted_by = brief.get("prompted_by")
        post.prompted_by_label = brief.get("prompted_by_label")
        post.simulation_only = bool(
            brief.get("rights") == "not_public"
            or (campaign and campaign.brief.get("rights") == "not_public")
            or (held and requires_simulation(db, held))
        )
        job.post_id = post.id
        if held and held.status == "held":
            if replaced.get("request"):
                reason = f"Replaced by post {post.id} with the media changes requested: {replaced['request'][:300]}"
            else:
                reason = (
                    f"Replaced by post {post.id} after "
                    f"{replaced.get('label') or 'clip ' + str(replaced['clip_index'] + 1)} "
                    + ("were" if replaced.get("count", 1) > 1 else "was")
                    + " regenerated"
                    + (" automatically" if replaced.get("auto_attempt") else "")
                )
            transition(db, held, "failed", reason, replaced.get("requested_by") or "admin")
    job.state, job.error = "complete", ""


def _reuse_render(db, settings, job, source, *, live):
    """Return False when this destination needs its own render."""
    try:
        if source and source.brief.get("generated_after_no_match") and not _allows_generated_fallback(db, job):
            raise SharedMediaUnavailable("This platform requires a real project.")
        match = compatible_render(db, job, source, profiles(settings)[job.platform], live=live)
    except SharedMediaUnavailable:
        job.brief = independent_brief(job)
        return False
    claimed = db.execute(update(MediaJob).where(MediaJob.id == job.id, MediaJob.state == "queued")
                         .values(state="rendering"))
    if not claimed.rowcount:
        db.rollback()
        return True
    if match:
        renderer, asset = match
        if renderer.brief.get("generated_after_no_match"):
            job.brief = job.brief | {"operation": renderer.brief["operation"], "real_format": "",
                                     "reference_ids": [], "generated_after_no_match": True}
        job.brief = job.brief | {k: renderer.brief[k] for k in VISUAL_DIRECTION if k in renderer.brief} | {
            "shared_render_from": renderer.id, "shared_render_platform": renderer.platform}
        _complete_job(db, job, asset)
        return True
    # The completed file doesn't fit this destination. Assemble its local rendition from the
    # same original clips, edit decisions and music without sending another provider request.
    job.brief = {k: v for k, v in source.brief.items()
                 if k not in {"usage_checked", "failed_tasks", "active_generation", "active_model",
                              "active_estimate", "runway_retry_at"}} | {"platforms": [job.platform], "rendition_of_job_id": source.id}
    job.source_asset_ids = list(source.source_asset_ids)
    db.commit()
    _finish(db, settings, job)
    return True


def needs_prompt(job):
    """Visual jobs get a written prompt once; queued jobs from before this existed are rewritten."""
    return (
        job.stage == "visual"
        and job.brief["operation"] != "audio"
        and "prompt_writer" not in job.brief
        and not job.task_history
    )


def _allows_generated_fallback(db, job):
    brief = job.brief
    if (not job.campaign_id or REAL_MEDIA_ONLY.intersection(brief.get("media_destinations", [job.platform]))
            or brief.get("revision") or brief.get("prepared_edit")):
        return False
    if "allow_generated_fallback" in brief:
        return brief["allow_generated_fallback"]
    # Legacy campaign jobs predate the per-job format permission.
    campaign = db.get(MediaCampaign, job.campaign_id)
    return bool(campaign and campaign.brief.get("operation") == "mixed"
                and all(brief.get(k) == campaign.brief.get(k) for k in ("prompt", "product", "facts_id")))


def _generate_after_no_match(db, settings, job, brief, rejection, live):
    # Use the ordinary image/video path, with fresh references and the same campaign and delivery rights.
    video = brief.real_format == "video"
    generated = CreativeBrief.model_validate(brief.model_dump() | {
        "operation": "video" if video else "image", "real_format": "", "reference_ids": [],
        "audio_reference_ids": [], "audio_prompt": "", "end_card_asset_id": brief.end_card_asset_id if video else "",
    } | (job.brief.get("fallback_audio", {}) if video else {}), context={"stored": True})
    sources = validate_sources(db, generated, live=live)
    planning = settings.model_copy(update={"ai_mode": job.brief["execution_mode"]})
    batch = job.batch_key.rsplit(":", 1)[0]
    values = _media_brief(db, planning, generated, sources, live, batch, job.platform,
                          snapshot=job.brief.get("website_snapshot"))
    if video and "real_library_scope" in job.brief:
        values["repair_library_scope"] = job.brief["real_library_scope"]
    for key in ("prompted_by", "prompted_by_label", "media_destinations"):
        if key in job.brief:
            values[key] = job.brief[key]
    waiting = db.scalars(select(MediaJob).where(
        MediaJob.campaign_id == job.campaign_id, MediaJob.brief["shared_render_from"].as_string() == job.id,
        MediaJob.state.in_(["planned", "queued"])
    ))
    for peer in waiting:
        if not _allows_generated_fallback(db, peer):
            peer.brief = independent_brief(peer)
    job.brief = values | {"generated_after_no_match": True, "rejected_original_ids": rejection.reviewed}
    db.commit()


def process_jobs(db, settings, provider=None):
    control = db.get(Control, 1)
    db.refresh(control)
    if control.killed:
        return
    runway = provider or Runway(settings)
    configured = settings
    from . import usage

    try:
        for job in runnable_jobs(db, settings.media_jobs_per_tick, now()):
            # The previous job has committed; save its recorded requests before starting this one.
            usage.flush(db)
            usage.attribute(media_job_id=job.id, platform=job.platform, post_id=job.post_id)
            settings = job_settings(configured, job.brief)
            db.refresh(control)
            if control.killed:
                break
            if not media_enabled(db, job):
                continue
            if (
                job.brief["execution_mode"] == "live"
                and settings.ai_mode != "live"
                and job.state != "rendering"
            ):
                continue
            try:
                if job.state == "submitting":
                    job.state = "uncertain"
                    job.error = (
                        "Submission was interrupted. Reconcile the task ID with Runway before retrying."
                    )
                    db.commit()
                    continue
                restore_ad_revision_profile(db, job)
                if job.state == "rendering":
                    _finish(db, settings, job)
                    continue
                if job.state == "running":
                    if now() - job.submitted_at > timedelta(seconds=settings.runway_task_timeout_seconds):
                        raise ValueError(
                            "Runway task exceeded the wait limit. Resume the saved task to check again."
                        )
                    task = runway.task(job.task_id)
                    if task.get("status") in {"PENDING", "THROTTLED", "RUNNING"}:
                        estimate = (task.get("estimatedCost") or {}).get("credits")
                        if estimate is not None and job.brief.get("active_estimate") != estimate:
                            # Kept in case the finished task doesn't report its final cost.
                            job.brief = job.brief | {"active_estimate": estimate}
                            db.commit()
                        continue
                    usage.record_runway_task(job, task)
                    if task.get("status") in {"FAILED", "CANCELED", "CANCELLED"}:
                        # Kept as failed with its task ID; the In progress page offers a new submission.
                        raise ValueError(runway_failure(job, task))
                    if task.get("status") != "SUCCEEDED" or not task.get("output"):
                        raise ValueError("Runway returned an invalid task result")
                    _save_output(db, settings, job, runway.download(task["output"][0]))
                    continue
                brief = CreativeBrief.model_validate(
                    {k: v for k, v in job.brief.items() if k in CreativeBrief.model_fields},
                    context={"stored": True},
                )
                live = has_live_destination(db, settings, job)
                # An automatic edit checks candidates individually. A shared real edit checks the
                # originals it actually used. A rejected or deleted candidate cannot veto either.
                searching = brief.operation == "real" and not any((
                    brief.prepared_edit, job.brief.get("revision"), job.brief.get("real_edit"),
                ))
                validate_sources(db, brief.model_copy(update={"reference_ids": []}) if searching else brief, live=live)
                if (source_id := job.brief.get("shared_render_from")) and _reuse_render(
                    db, settings, job, db.get(MediaJob, source_id), live=live
                ):
                    continue
                if brief.as_uploaded or brief.operation == "real":
                    if brief.operation == "real" and "real_edit" not in job.brief:
                        from .real_edit import plan_edit

                        # The media and edit values are saved before rendering; a resume reuses them.
                        try:
                            plan_edit(db, settings, job)
                        except NoMatchingMedia as exc:
                            if not _allows_generated_fallback(db, job):
                                raise
                            _generate_after_no_match(db, configured, job, brief, exc, live)
                            continue
                    job.state = "rendering"
                    db.commit()
                    _finish(db, settings, job)
                    continue
                if needs_prompt(job):
                    # Written once and saved before any paid request; resume reuses it.
                    job.brief = job.brief | write_prompt(db, settings, job)
                    db.commit()
                if job.brief.get("original_candidates"):
                    original_shots(db, job.brief)
                save_segment_prompt(db, job)
                from .product_rules import enforce_job_prompt

                enforce_job_prompt(db, job)
                if job.brief["execution_mode"] == "fixture":
                    from .seed import seed_media

                    if job.stage == "audio" or brief.operation == "audio":
                        import io
                        import wave

                        stream = io.BytesIO()
                        with wave.open(stream, "wb") as wav:
                            wav.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                            wav.writeframes(b"\0\0" * 48000 * brief.duration)
                        # PyAV detects the actual WAV bytes regardless of provider output extension.
                        data = stream.getvalue()
                    else:
                        segment = current_segment(job)
                        data = seed_media(duration=segment["duration"] if segment else 4)[0 if brief.operation == "image" else 1]
                    _save_output(db, settings, job, data)
                    continue
                if settings.ai_mode != "live":
                    continue
                if not settings.runway_api_key.get_secret_value():
                    raise ValueError("RUNWAY_API_KEY is missing")
                from types import SimpleNamespace

                from .reference_grounding import prepare as prepare_references
                from .scene_generation import generation_inputs
                from .video_repair import repair_payload

                targeted = repair_payload(db, settings, job, runway)
                if targeted:
                    endpoint, payload, phase = targeted
                else:
                    grounded_references = prepare_references(db, settings, job)
                    generation_brief, grounded_references, phase = generation_inputs(db, settings, job, grounded_references)
                    ids = brief.audio_reference_ids if job.stage == "audio" else brief.reference_ids
                    segment = current_segment(job) if job.stage == "visual" else None
                    if job.stage == "audio" and job.brief.get("soundtrack_model") == "music":
                        ids = []
                    if brief.operation == "audio":
                        ids = list(dict.fromkeys(ids + brief.audio_reference_ids))[:3]
                    style_uri = None
                    if grounded_references is not None:
                        references = [
                            runway.reference(SimpleNamespace(**r))
                            for r in grounded_references
                            if r.get("role") != "style"
                        ]
                        style_uri = next(
                            (runway.reference(SimpleNamespace(**r)) for r in grounded_references if r.get("role") == "style"),
                            None,
                        )
                    elif job.stage == "visual" and brief.operation == "video_edit" and current_segment(job):
                        # Never send the unsplit original to Runway for a segmented edit.
                        references = [runway.reference(edit_reference(db, settings, job))]
                    else:
                        references = [runway.reference(db.get(Asset, i)) for i in ids]
                    endpoint, payload = payload_for(
                        settings, generation_brief, media_platform(job), references, audio=job.stage == "audio", style=style_uri
                    )
                db.refresh(control)
                if control.killed or not media_enabled(db, job):
                    continue
                job.brief = job.brief | {
                    "active_generation": phase, "active_model": payload.get("model", ""), "active_estimate": None,
                }
                job.brief = {k: v for k, v in job.brief.items() if k != "runway_retry_at"}
                # Persist before the paid request; crash recovery never blindly re-submits.
                claimed = db.execute(
                    update(MediaJob)
                    .where(MediaJob.id == job.id, MediaJob.state == "queued")
                    .values(state="submitting")
                )
                if not claimed.rowcount:
                    db.rollback()
                    continue
                db.commit()
                job.task_id = runway.submit(endpoint, payload)
                job.state, job.submitted_at, job.error = "running", now(), ""
                db.commit()
            except Exception as exc:
                # Retain task IDs and saved originals for download/render recovery, without paid retries.
                db.rollback()
                db.refresh(job)
                if isinstance(exc, ProviderError) and exc.category == "poll":
                    job.error = str(exc)
                else:
                    rejected = (
                        isinstance(exc, ProviderError)
                        and exc.upstream_status is not None
                        and 400 <= exc.upstream_status < 500
                    )
                    job.state = "uncertain" if job.state == "submitting" and not rejected else "failed"
                    if isinstance(exc, NoMatchingMedia) and exc.reviewed:
                        # A manual resume starts with unseen originals. Retried files go to the end.
                        recent = set(exc.reviewed)
                        older = [i for i in job.brief.get("reviewed_original_ids", []) if i not in recent]
                        job.brief = job.brief | {"reviewed_original_ids": older + exc.reviewed}
                    job.error = (
                        str(exc)
                        if isinstance(exc, ValueError)
                        else (
                            "Media processing failed ("
                            + type(exc).__name__
                            + "). Resume saved output after correcting storage/configuration."
                        )
                    )
                db.commit()
                from .recovery import auto_retry

                # A scene the quality review rejected is corrected and made again without waiting.
                auto_retry(db, settings, job)
    finally:
        usage.attribute()
        usage.flush(db)
        if provider is None:
            runway.close()


def resume_job(job):
    if job.state not in {"failed", "uncertain"}:
        raise ValueError("Only failed or uncertain jobs can be resumed")
    if job.brief.get("render_peers"):
        job.state, job.error = "queued", ""
        return
    from .reference_grounding import current_plan

    plan = current_plan(job) or {}
    from .scene_generation import approvable, outdated_canopy_check

    if not job.task_id and approvable(plan) and not outdated_canopy_check(plan):
        raise ValueError("This scene was rejected. Use Generate corrected scene so its review findings are addressed.")
    if job.task_id:
        job.state, job.submitted_at = "running", now()
    elif job.state == "uncertain":
        raise ValueError("Reconcile the interrupted submission's task ID in Runway before resuming")
    elif job.source_asset_ids:
        unfinished_video = job.stage == "visual" and current_segment(job)
        waiting_audio = job.stage == "audio" and not any(h["stage"] == "audio" for h in job.task_history)
        job.state = "queued" if unfinished_video or waiting_audio else "rendering"
    else:
        job.state = "queued"  # Failure occurred before the paid submission checkpoint.
    job.error = ""
