"""Advance scheduled campaigns and process media jobs through rendering and post creation."""

from datetime import timedelta

from sqlalchemy import select, update

from social.assets.rights import combined_rights
from social.studio.editing.edit_schema import NoMatchingMedia

from ..config import REAL_MEDIA_ONLY, profiles
from ..db import now
from ..models import Account, Asset, Control, MediaCampaign, MediaJob
from ..provider_errors import ProviderError
from ..storage import ingest
from ..website_context import WebsiteContextError
from ..website_context import WebsiteText as WebsiteText
from ..website_context import website_retry_after as website_retry_after
from ..website_context import website_snapshot as website_snapshot
from .editing.platform_media import ambient_sound as ambient_sound
from .editing.platform_media import finish_video as finish_video
from .editing.platform_media import platform_copy as platform_copy
from .generation.prompting import write_prompt
from .generation.runway import Runway, job_settings
from .generation.video_segments import (
    current_segment,
    original_shots,
    save_segment_prompt,
    segment_brief,
)
from .job_render import (
    _bind_post,  # noqa: F401
    _complete_job,
    _finish,
)
from .planning.creative_brief import REFERENCE_TYPES as REFERENCE_TYPES
from .planning.creative_brief import CreativeBrief, validate_sources
from .planning.creative_brief import check_logo as check_logo
from .planning.creative_brief import ending_logo as ending_logo
from .planning.media_planning import CONCEPTS as CONCEPTS
from .planning.media_planning import USE_CASES as USE_CASES
from .planning.media_planning import _media_brief, queue_jobs
from .planning.media_planning import check_real_media as check_real_media
from .recovery import runway_failure
from .shared_media import (
    VISUAL_DIRECTION,
    SharedMediaUnavailable,
    compatible_render,
    has_live_destination,
    independent_brief,
    media_enabled,
    restore_ad_revision_profile,
    runnable_jobs,
)


def activate_planned_jobs(db, settings):
    from ..automation import can_automate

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


def _queue_batch(db, settings, campaign, brief):
    """Prepare all destinations and advance the locked campaign in the same transaction."""
    from social.ads.optimization.ideas import direction_current

    from .series import Episode, construction_brief, next_slot, queue_episode

    metadata = {k: campaign.brief[k] for k in ("prompted_by", "prompted_by_label") if k in campaign.brief}
    series, slot = None, None
    if campaign.brief.get("series"):
        series, slot = next_slot(db, campaign, brief)
        if not slot:
            campaign.enabled = False
            return
        metadata["series_id"] = series.id

    if isinstance(slot, Episode):
        queue_episode(db, settings, campaign, brief, series, slot, metadata)
        if campaign.sequence + 1 == len(series.episodes):
            campaign.enabled = False
    else:
        if slot:
            brief = construction_brief(series, brief, slot)
            # The storyboard already sets the subject and location. A random use case
            # or a direction for a finished installation would conflict with its stages.
            metadata.update(
                construction_study=slot.title, concept="construction", use_case=slot.setting,
                direction="Show the storyboard stages in order, from the supported frame to the finished design.",
            )
        pending = campaign.brief.get("next_trend_direction")
        if pending:
            campaign.brief = {k: v for k, v in campaign.brief.items() if k != "next_trend_direction"}
            if direction_current(pending, now().date()):
                brief = brief.model_copy(update={"trend_direction": pending["direction"]})
                campaign.brief = campaign.brief | {"last_trend_direction": pending}
                metadata["trend_idea"] = pending
        for job in queue_jobs(db, settings, brief, campaign=campaign, sequence=campaign.sequence):
            job.brief = job.brief | metadata
    campaign.sequence += 1
    campaign.next_run_at = now() + timedelta(hours=brief.interval_hours)


def replenish_campaigns(db, settings):
    from ..automation import can_automate
    from ..campaigns import lock_campaign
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
        from ..adapters import ADAPTERS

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
                _queue_batch(db, settings, campaign, brief)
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
    from .generation.reference_grounding import current_plan

    if job.brief.get("active_generation") == "scene":
        from .generation.scene_generation import save_scene

        save_scene(db, settings, job, data)
        return
    if job.brief.get("active_generation") == "repair_keyframe":
        from .editing.video_repair import save_keyframe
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
        from .editing.video_repair import source_for_repair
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


def _fixture_output(job, brief):
    """Create the local media bytes for a simulated task."""
    if job.stage == "audio" or brief.operation == "audio":
        import io
        import wave

        stream = io.BytesIO()
        with wave.open(stream, "wb") as wav:
            wav.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\0\0" * 48000 * brief.duration)
        return stream.getvalue()

    from ..seed import seed_media

    segment = current_segment(job)
    image, video = seed_media(duration=segment["duration"] if segment else 4)
    return image if brief.operation == "image" else video


def _poll_task(db, settings, job, runway):
    from social.reporting import usage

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
        return
    usage.record_runway_task(job, task)
    if task.get("status") in {"FAILED", "CANCELED", "CANCELLED"}:
        # Kept as failed with its task ID; the In progress page offers a new submission.
        raise ValueError(runway_failure(job, task))
    if task.get("status") != "SUCCEEDED" or not task.get("output"):
        raise ValueError("Runway returned an invalid task result")
    _save_output(db, settings, job, runway.download(task["output"][0]))


def process_jobs(db, settings, provider=None):
    control = db.get(Control, 1)
    db.refresh(control)
    if control.killed:
        return
    runway = provider or Runway(settings)
    configured = settings
    from ..reporting import usage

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
                    _poll_task(db, settings, job, runway)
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
                        from .editing.real_edit import plan_edit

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
                from .generation.product_rules import enforce_job_prompt

                enforce_job_prompt(db, job)
                if job.brief["execution_mode"] == "fixture":
                    _save_output(db, settings, job, _fixture_output(job, brief))
                    continue
                if settings.ai_mode != "live":
                    continue
                if not settings.runway_api_key.get_secret_value():
                    raise ValueError("RUNWAY_API_KEY is missing")
                from .generation.requests import generation_request

                endpoint, payload, phase = generation_request(db, settings, job, brief, runway)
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
    from .generation.reference_grounding import current_plan

    plan = current_plan(job) or {}
    from .generation.scene_generation import approvable, outdated_canopy_check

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
