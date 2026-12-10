from unittest.mock import patch

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from social.app import create_app
from social.config import PLATFORMS, profiles
from social.db import now
from social.facts import content_digest
from social.models import Account, Asset, CheckResult, MediaCampaign, MediaJob, Post
from social.publishing.gate import media_errors, run_gate
from social.publishing.human_review import approve, stop
from social.publishing.lifecycle import transition
from social.publishing.pipeline import generate, publish_due
from social.publishing.scheduler import schedule
from social.studio import job_render, media_studio
from social.studio.editing.clip_replace import auto_regenerate, replace_part, source_job
from social.studio.editing.clip_replace import replacement as pending_replacement
from social.studio.editing.media_changes import request_changes
from social.studio.media_queue import in_progress_count, recent_media_jobs
from social.studio.media_studio import process_jobs, queue_jobs, resume_job
from social.worker import advance_queue
from tests.studio.test_runway_media import brief_for


def finish(db, settings, jobs):
    for _ in range(12):
        if all(j.state == "complete" for j in jobs):
            return
        process_jobs(db, settings)
        db.expire_all()
    assert all(j.state == "complete" for j in jobs), [(j.platform, j.state, j.error) for j in jobs]


def test_campaign_repair_schedules_passing_destinations_and_honors_a_stop(db, settings):
    brief = brief_for(db, settings, platforms=["facebook", "instagram", "linkedin"])
    campaign = MediaCampaign(name=brief.campaign, brief=brief.model_dump())
    db.add(campaign)
    db.flush()
    jobs = queue_jobs(db, settings, brief, campaign=campaign)
    db.commit()
    finish(db, settings, jobs)
    posts = {j.platform: db.get(Post, j.post_id) for j in jobs}
    stopped = posts["instagram"]
    generate(db, settings, stopped)
    run_gate(db, settings, stopped)
    schedule(db, settings, stopped)
    stop(db, stopped, "operator")

    for attempt in (1, 2):
        original = posts["facebook"]
        transition(db, original, "held", "Visual check failed")
        db.add(CheckResult(post_id=original.id, run_id=str(attempt), name="vision_review", passed=False,
                           details={"reasons": ["Garbled lettering on the sign."]}))
        db.commit()
        revision = auto_regenerate(db, settings, original)
        assert revision.brief["replaces"]["auto_attempt"] == attempt
        jobs = [db.get(MediaJob, key) for key in revision.brief["media_destinations"].values()]
        finish(db, settings, jobs)
        posts = {j.platform: db.get(Post, j.post_id) for j in jobs}
        assert posts["instagram"].human_review_required
        assert not posts["facebook"].human_review_required and not posts["linkedin"].human_review_required

    settings.auto_advance = False
    advance_queue(db, settings)
    assert posts["facebook"].status == posts["linkedin"].status == "draft"
    settings.auto_advance = True
    advance_queue(db, settings)
    assert posts["instagram"].status == "awaiting_review"
    assert posts["facebook"].status == posts["linkedin"].status == "scheduled"
    facebook = posts["facebook"]
    publish_due(db, settings, at=facebook.scheduled_at)
    assert facebook.status == "published" and facebook.dry_run


def test_one_video_three_independently_reviewable_posts(db, settings, house_logo):
    brief = brief_for(db, settings, operation="video", platforms=["linkedin", "instagram", "facebook"])
    jobs = queue_jobs(db, settings, brief)
    db.commit()
    assert len(recent_media_jobs(db)) == in_progress_count(db) == 1
    assert sorted(j.state for j in jobs) == ["queued", "waiting_media", "waiting_media"]
    settings.media_jobs_per_tick = 1
    with patch.object(job_render, "video_sequence", wraps=job_render.video_sequence) as render:
        finish(db, settings, jobs)
    assert render.call_count == 1
    assert len({j.output_asset_id for j in jobs}) == 1
    assert len({j.post_id for j in jobs}) == 3
    origin = next(j for j in jobs if j.task_history)
    assert origin.platform == "facebook"
    assert [h["stage"] for h in origin.task_history] == ["visual", "audio"]
    assert sum(len(j.task_history) for j in jobs) == 2
    asset = db.get(Asset, origin.output_asset_id)
    assert (asset.media["width"], asset.media["height"]) == (720, 1280)
    posts = [db.get(Post, j.post_id) for j in jobs]
    for post in posts:
        assert post.asset_ids == [asset.id] and post.human_review_required
        assert not media_errors([asset], profiles(settings)[post.platform], post.platform)
        assert source_job(db, post).id == origin.id
        generate(db, settings, post)
        run_gate(db, settings, post)
        assert post.status == "awaiting_review"
    assert len({p.caption for p in posts}) == 3
    linkedin, instagram, facebook = posts
    approve(db, settings, facebook, "admin", content_digest(facebook, [asset]))
    schedule(db, settings, facebook)
    assert facebook.dry_run
    publish_due(db, settings, at=facebook.scheduled_at)
    assert facebook.status == "published" and linkedin.status == instagram.status == "awaiting_review"
    replacement = replace_part(db, linkedin, "music", "Calmer music", "admin")
    assert replacement.platform == "linkedin" and replacement.brief["platforms"] == ["linkedin"]
    assert replacement.brief["replaces"]["media_job_id"] == origin.id
    assert set(replacement.brief["media_destinations"]) == {"linkedin", "instagram"}
    assert pending_replacement(db, instagram).id == replacement.id
    assert replace_part(db, instagram, "music", "Calmer music", "admin").id == replacement.id
    assert instagram.status == "held"
    finish(db, settings, [replacement])
    assert db.get(Post, replacement.post_id).platform == "linkedin"
    assert replacement.output_asset_id != asset.id
    assert facebook.asset_ids == instagram.asset_ids == [asset.id]
    assert facebook.status == "published" and instagram.status == "failed"
    revised_ig = db.get(Post, pending_replacement(db, instagram).post_id)
    assert revised_ig.platform == "instagram" and revised_ig.asset_ids == [replacement.output_asset_id]
    assert revised_ig.human_review_required and not revised_ig.approved_digest


def test_all_six_platforms_queue_and_cancel_one_idea(db, settings, house_logo, assets):
    source = assets[0]
    source.tags = source.tags | {"google_drive_file_id": "project-photo"}
    brief = brief_for(db, settings, platforms=list(PLATFORMS), operation="real", reference_ids=[source.id])
    db.commit()
    with TestClient(create_app(settings)) as client:
        csrf = client.get("/api/session").json()["csrf"]
        response = client.post("/api/media-jobs", json=brief.model_dump(), headers={"x-csrf-token": csrf})
        assert response.status_code == 200, response.text
        [owner] = response.json()["jobs"]
        assert set(owner["platforms"]) == set(PLATFORMS)
        [progress] = client.get("/api/media-jobs").json()
        assert progress["id"] == owner["id"] and set(progress["platforms"]) == set(PLATFORMS)
        page = client.get("/admin/media-queue")
        assert page.status_code == 200 and page.text.count("data-job-id=") == 1
        assert "Shared media" in page.text and "Each platform gets its own caption." in page.text
        assert db.get(MediaJob, owner["id"]).brief["real_format"] == "video"
        assert in_progress_count(db) == 1 and not db.scalar(select(Post.id))
        db.rollback()
        response = client.post(f"/forms/media-jobs/{owner['id']}/cancel", data={"csrf": csrf})
        assert response.status_code == 200, response.text
        assert client.get("/api/media-jobs").json() == []
    assert set(db.scalars(select(MediaJob.state))) == {"cancelled"}


def test_revision_of_older_batch_holds_scheduled_sibling_only_in_that_occurrence(db, settings):
    brief = brief_for(db, settings, platforms=["linkedin", "instagram", "facebook"])
    group = queue_jobs(db, settings, brief)
    later = queue_jobs(db, settings, brief)
    db.commit()
    finish(db, settings, group + later)
    # Older releases stored one job per platform with a common batch prefix.
    for job in group:
        job.brief = {k: v for k, v in job.brief.items() if k not in {"media_destinations", "media_owner_id"}}
    requester, scheduled, delivering = [db.get(Post, j.post_id) for j in group]
    requester.status = "awaiting_review"
    requester.kind = "non_promotional"
    scheduled.status, scheduled.scheduled_at = "scheduled", now()
    scheduled.approved_digest = scheduled.human_approved_digest = "previous-approval"
    delivering.status, delivering.remote_id = "held", "remote-receipt"
    db.commit()
    revision = replace_part(db, requester, "visual", "A wider view of the entrance", "admin")
    assert set(revision.brief["media_destinations"]) == {requester.platform, scheduled.platform}
    assert scheduled.status == "held" and scheduled.scheduled_at is None
    assert not scheduled.approved_digest and not scheduled.human_approved_digest
    assert not pending_replacement(db, delivering)
    assert all(db.get(Post, j.post_id).status == "draft" and not pending_replacement(db, db.get(Post, j.post_id)) for j in later)
    finish(db, settings, [revision])
    new_requester = db.get(Post, revision.post_id)
    assert new_requester.kind == "non_promotional"
    new_requester.status = "awaiting_review"
    delivering.remote_id = ""  # Reconciliation confirmed the old post never reached its destination.
    db.commit()
    second = replace_part(db, new_requester, "visual", "Include the entire entrance", "admin")
    assert set(second.brief["media_destinations"]) == {j.platform for j in group}
    assert pending_replacement(db, delivering).id == second.id


def test_shared_library_audio_renders_once_without_platform_posts(db, settings):
    brief = brief_for(db, settings, platforms=["instagram", "linkedin"], operation="audio", create_posts=False)
    jobs = queue_jobs(db, settings, brief)
    db.commit()
    finish(db, settings, jobs)
    assert jobs[0].output_asset_id == jobs[1].output_asset_id
    assert sum(len(j.task_history) for j in jobs) == 1
    assert not db.scalar(select(Post.id))


def test_worker_adopts_compatible_older_queued_batch_before_rendering(db, settings):
    jobs = queue_jobs(db, settings, brief_for(db, settings, platforms=["linkedin", "instagram"]))
    original = next(j for j in jobs if j.state == "queued")
    common = {k: v for k, v in original.brief.items() if k != "media_destinations"}
    peers = [j.id for j in jobs]
    for member in jobs:
        member.state = "queued"
        member.brief = common | {"platforms": [member.platform], "render_peers": peers}
    db.commit()
    finish(db, settings, jobs)
    assert set(original.brief["media_destinations"].values()) == set(peers)
    assert len({j.post_id for j in jobs}) == 2
    assert len({j.output_asset_id for j in jobs}) == 1 and sum(len(j.task_history) for j in jobs) == 1


def test_resume_after_destination_failure_uses_saved_master_without_duplicate_posts(db, settings):
    jobs = queue_jobs(db, settings, brief_for(db, settings, platforms=["linkedin", "instagram"]))
    owner = next(j for j in jobs if j.state == "queued")
    db.commit()
    bind = job_render._bind_post

    def interrupt(db, member, asset):
        bind(db, member, asset)
        if member.platform == "instagram":
            raise ValueError("Interrupted during fan-out")

    with patch.object(job_render, "_bind_post", interrupt):
        for _ in range(4):
            process_jobs(db, settings)
            if owner.state == "failed":
                break
    assert owner.error == "Interrupted during fan-out" and not db.scalar(select(Post.id))
    master, history = owner.output_asset_id, list(owner.task_history)
    assert master and history
    saved = db.get(Asset, master)
    saved.removed_at = now()
    resume_job(owner)
    db.commit()
    process_jobs(db, settings)
    assert owner.state == "failed" and "removed" in owner.error and not db.scalar(select(Post.id))
    saved.removed_at = None
    resume_job(owner)
    db.commit()
    finish(db, settings, jobs)
    assert owner.output_asset_id == master and owner.task_history == history
    assert set(db.scalars(select(Post.id))) == {j.post_id for j in jobs}


def test_incompatible_image_size_reuses_generated_source(db, settings, tmp_path):
    document = yaml.safe_load(settings.profiles_path.read_text(encoding="utf-8"))
    document["facebook"]["image_height"] = 1350
    for platform in ("linkedin", "x"):
        document[platform]["image_min_ratio"] = 1
    settings.profiles_path = tmp_path / "platforms.yaml"
    settings.profiles_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    jobs = queue_jobs(
        db, settings, brief_for(db, settings, platforms=["instagram", "facebook", "linkedin", "x"])
    )
    db.commit()
    finish(db, settings, jobs)
    instagram, facebook, linkedin, x = jobs
    assert instagram.output_asset_id == facebook.output_asset_id
    assert x.output_asset_id == linkedin.output_asset_id
    assert instagram.output_asset_id != linkedin.output_asset_id
    assert len(instagram.task_history) == 1 and not linkedin.task_history
    assert linkedin.source_asset_ids == instagram.source_asset_ids
    output = db.get(Asset, linkedin.output_asset_id)
    assert not media_errors([output], profiles(settings)["linkedin"], "linkedin")
    assert source_job(db, db.get(Post, linkedin.post_id)).id == instagram.id


def test_planned_real_idea_uses_one_drive_edit_and_revises_all_destinations(db, settings, assets):
    brief = brief_for(
        db,
        settings,
        platforms=["linkedin", "facebook", "pinterest"],
        operation="real",
        real_format="photo",
        reference_ids=[assets[0].id],
        workflow="next",
    )
    assets[0].tags = assets[0].tags | {"google_drive_file_id": "project-photo"}
    jobs = queue_jobs(db, settings, brief)
    first, later, pin = jobs
    assert pin.state == "planned" and first.state == later.state == "waiting_media"
    pin.state = "queued"
    db.commit()
    finish(db, settings, jobs)
    for member in (first, later):
        rendition = db.get(Asset, member.output_asset_id)
        assert rendition.id == pin.output_asset_id or rendition.tags["rendition"]["original_asset_id"] == pin.output_asset_id
    assert source_job(db, db.get(Post, later.post_id)).id == pin.id
    post = db.get(Post, later.post_id)
    post.status = "awaiting_review"
    db.commit()
    revised = request_changes(db, settings, post, "Brighten the photo", "admin")
    assert revised.platform == "facebook" and revised.brief["platforms"] == ["facebook"]
    assert revised.brief["revision"]["previous_edit"]["items"] == pin.brief["real_edit"]["items"]
    assert set(revised.brief["media_destinations"]) == {"linkedin", "facebook", "pinterest"}
    finish(db, settings, [revised])
    assert all(db.get(Post, j.post_id).status == "failed" for j in jobs)
    for member_id in revised.brief["media_destinations"].values():
        child = db.get(MediaJob, member_id)
        assert child.state == "complete" and source_job(db, db.get(Post, child.post_id)).id == revised.id


@pytest.mark.parametrize("stopped", ["failed", "uncertain", "cancelled"])
def test_stopped_shared_job_never_triggers_another_platform_render(db, settings, stopped):
    settings.media_jobs_per_tick = 1
    jobs = queue_jobs(db, settings, brief_for(db, settings, platforms=["instagram", "linkedin", "facebook"]))
    # A paused account doesn't have to start the batch for eligible platforms.
    db.get(Account, "facebook").paused = True
    [independent] = queue_jobs(db, settings, brief_for(db, settings, platforms=["x"]))
    db.commit()
    with patch.object(media_studio, "write_prompt", side_effect=ValueError("Test failure")):
        process_jobs(db, settings)
    failed = next(j for j in jobs if j.state == "failed")
    assert failed.brief["media_destinations"] and len(recent_media_jobs(db)) == 2
    failed.state = stopped
    db.commit()
    finish(db, settings, [independent])
    assert failed.state == stopped and not failed.post_id
    remaining = [j for j in jobs if j != failed]
    assert all(j.state == "waiting_media" and not j.task_history for j in remaining)
    assert len(db.scalars(select(MediaJob).where(MediaJob.state == "complete")).all()) == 1
    if stopped == "failed":
        resume_job(failed)
        db.commit()
        finish(db, settings, [failed])
        assert failed.post_id not in {j.post_id for j in remaining}
