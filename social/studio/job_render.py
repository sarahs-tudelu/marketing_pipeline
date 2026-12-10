"""Render finished media and bind each rendition to its destination draft."""

import hashlib

from social.assets.provenance import requires_ai_review
from social.assets.rights import combined_rights
from social.publishing.delivery_privacy import requires_simulation
from social.publishing.lifecycle import transition
from social.publishing.pipeline import draft
from social.studio.planning.idea_signals import END_CARD_SECONDS, MIN_CLIP_SECONDS

from ..config import REAL_MEDIA_ONLY, platform_name, profiles
from ..models import Asset, MediaCampaign, MediaJob, Post
from ..storage import ingest, source_files, storage
from .editing.platform_media import fitted_copy, music_asset, real_ambient
from .editing.renditions import image_rendition, logo_card, video_sequence
from .generation.video_rules import (
    AMBIENT_STYLES,
    NO_LOGO,
    default_logo,
    fit_track,
    has_sound,
    next_ambient_style,
    seed_for,
)
from .generation.video_segments import original_shots, playback_rates, sequence_clip
from .generation.video_shape import brief_shape, fits_shape, video_size
from .shared_media import check_shared_source, has_live_destination, media_platform


def _uploaded_copy(db, settings, job, first, originals):
    """The platform copy of the admin's own photo or video, with an uploaded soundtrack and logo card."""
    from social.publishing.gate import media_errors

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
    from social.assets.visual_context import ensure_visual_summary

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
        from .editing.real_edit import real_copy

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
        from social.publishing.gate import media_errors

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
    from social.assets.provenance import real_drive_media_error
    from social.publishing.gate import media_errors
    from social.publishing.human_review import lock_delivery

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
            # A destination the idea asks another shape for gets its own copy (social/studio/generation/video_shape.py).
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
    from social.publishing.human_review import lock_delivery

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
            from social.ads.promotions.console import revised_assets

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
            from social.ads.promotions.console import carry_revised_copy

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
