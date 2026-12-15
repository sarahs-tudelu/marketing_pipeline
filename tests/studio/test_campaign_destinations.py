from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from social.adapters import ADAPTERS
from social.adapters.base import PublishResult
from social.app import create_app
from social.db import now, uid
from social.facts import content_digest
from social.models import Account, MediaJob, Post
from social.publishing.pipeline import draft, publish_due
from social.studio.media_studio import replenish_campaigns
from social.worker import advance_queue
from tests.studio.test_campaign_edit import campaign_fixture  # noqa: F401


@pytest.fixture
def social_campaign(db, settings, campaign, monkeypatch):
    campaign.enabled = True
    campaign.brief = campaign.brief | {"platforms": ["instagram", "facebook"], "rights": "public"}
    for platform in campaign.brief["platforms"]:
        monkeypatch.setitem(ADAPTERS, platform, lambda *args, **kwargs: SimpleNamespace(dry=False))
    settings.ai_mode = "live"
    settings.live_platforms = "instagram,facebook"
    settings.runway_api_key = SecretStr("test-only")
    db.commit()
    return campaign


def jobs(db, campaign, sequence):
    return db.scalars(select(MediaJob).where(
        MediaJob.batch_key.like(f"{campaign.id}:{sequence}:%")
    )).all()


@pytest.mark.parametrize("problem", ["missing", "paused", "disabled", "dry", "expired", "auth", "broken"])
def test_only_ready_accounts_receive_jobs(db, settings, social_campaign, monkeypatch, problem):
    def broken(*args):
        raise ValueError("private token details")

    c = social_campaign
    account = db.get(Account, "instagram")
    if problem == "missing":
        db.delete(account)
    elif problem == "paused":
        account.paused = True
    elif problem == "disabled":
        account.live_enabled = False
    elif problem == "dry":
        monkeypatch.setitem(ADAPTERS, "instagram", lambda *args: SimpleNamespace(dry=True))
    elif problem == "expired":
        account.expires_at = now() - timedelta(seconds=1)
    elif problem == "auth":
        account.auth_error = "Reconnect"
    else:
        monkeypatch.setitem(ADAPTERS, "instagram", broken)
    db.commit()
    before = now()
    replenish_campaigns(db, settings)
    replenish_campaigns(db, settings)
    assert c.enabled and not c.error and c.sequence == 1
    assert c.brief["platforms"] == ["instagram", "facebook"]
    assert before + timedelta(hours=48) <= c.next_run_at <= now() + timedelta(hours=48)
    [job] = jobs(db, c, 0)
    assert job.platform == "facebook" and job.state == "queued"
    assert "media_destinations" not in job.brief and not jobs(db, c, 1)
    if problem == "paused":
        with TestClient(create_app(settings)) as client:
            page = client.get("/admin/media-studio")
            assert "Last batch queued for Facebook." in page.text


def test_no_accounts_waits_then_rejoins_without_catchup(db, settings, social_campaign):
    c = social_campaign
    due = c.next_run_at
    instagram, facebook = [db.get(Account, p) for p in c.brief["platforms"]]
    instagram.paused = facebook.paused = True
    db.commit()
    replenish_campaigns(db, settings)
    assert "Waiting" in c.error and c.enabled and not c.sequence and c.next_run_at == due
    assert not db.scalar(select(MediaJob))
    instagram.paused = False
    db.commit()
    replenish_campaigns(db, settings)
    [job] = jobs(db, c, 0)
    assert job.platform == "instagram" and c.sequence == 1 and not c.error
    job.state = "cancelled"
    facebook.paused = False
    db.commit()
    replenish_campaigns(db, settings)
    assert len(jobs(db, c, 0)) == 1 and not jobs(db, c, 1)
    c.next_run_at = now()
    db.commit()
    replenish_campaigns(db, settings)
    assert {j.platform for j in jobs(db, c, 1)} == {"instagram", "facebook"}
    assert c.sequence == 2 and not c.error


@pytest.mark.parametrize("state", ["failed", "held", "scheduled", "publishing", "awaiting_review"])
def test_unresolved_owner_post_blocks_only_its_platform(db, settings, social_campaign, assets, state):
    c = social_campaign
    replenish_campaigns(db, settings)
    batch = jobs(db, c, 0)
    owner = next(j for j in batch if j.state == "queued")
    peer = next(j for j in batch if j.state == "waiting_media")
    assert set(owner.brief["media_destinations"]) == {owner.platform, peer.platform}
    db.get(Account, owner.platform).paused = True
    c.next_run_at = now()
    db.commit()
    replenish_campaigns(db, settings)
    assert c.sequence == 1 and "shared media job" in c.error
    db.get(Account, owner.platform).paused = False
    for job in batch:
        post = draft(db, job.platform, c.name, [assets[0].id], c.brief["facts_id"], commit=False)
        job.state, job.post_id = "complete", post.id
        post.status = state if job == owner else "published"
    db.commit()
    replenish_campaigns(db, settings)
    [next_job] = jobs(db, c, 1)
    assert c.sequence == 2 and not c.error and next_job.platform == peer.platform
    assert db.get(Post, owner.post_id).status == state


@pytest.mark.parametrize("workflow", ["automatic", "immediate", "next"])
def test_unavailable_platform_work_does_not_stop_others(db, settings, social_campaign, workflow):
    c = social_campaign
    db.get(Account, "instagram").paused = True
    stalled = MediaJob(
        campaign_id=c.id if workflow == "automatic" else None, platform="instagram",
        batch_key=uid(), brief={"workflow": workflow}, state="failed",
    )
    db.add(stalled)
    db.commit()
    replenish_campaigns(db, settings)
    [job] = jobs(db, c, 0)
    assert job.platform == "facebook" and stalled.state == "failed"


def test_paused_backlog_does_not_consume_queue_limit(db, settings, assets, campaign, monkeypatch):
    db.get(Account, "instagram").paused = True
    for platform in ["instagram"] * 10 + ["facebook"]:
        draft(db, platform, campaign.name, [assets[0].id], campaign.brief["facts_id"], commit=False)
    db.commit()
    processed = []
    monkeypatch.setattr("social.worker.generate", lambda db, settings, post: processed.append(post.platform))
    advance_queue(db, settings)
    assert processed == ["facebook"]


def test_connection_lost_after_generation_does_not_simulate_or_block_others(
    db, settings, assets, social_campaign, monkeypatch,
):
    c = social_campaign
    replenish_campaigns(db, settings)
    posts = {}
    for job in jobs(db, c, 0):
        post = draft(db, job.platform, c.name, [assets[0].id], c.brief["facts_id"],
                     commit=False, human_review_required=False, kind="non_promotional")
        post.status = "approved"
        post.approved_digest = content_digest(post, [assets[0]])
        db.get(Account, job.platform).external_id = "test-" + job.platform
        posts[job.platform] = post
        job.state, job.post_id = "complete", post.id
        job.brief = job.brief | {"execution_mode": "live"}
    account = db.get(Account, "instagram")
    account.live_enabled = False
    db.commit()
    advance_queue(db, settings)
    instagram, facebook = posts["instagram"], posts["facebook"]
    assert instagram.status == "approved" and not instagram.scheduled_at
    assert facebook.status == "scheduled" and not facebook.dry_run
    scheduled = facebook.scheduled_at
    delivered = []

    def publish(post, key):
        delivered.append((post.platform, key))
        return PublishResult("fixture", "https://example.org/test", "published")

    monkeypatch.setitem(ADAPTERS, "facebook", lambda *args, **kwargs: SimpleNamespace(dry=False, publish=publish))
    monkeypatch.setattr("social.publishing.pipeline.evaluate", lambda *args, **kwargs: ([], [assets[0]]))
    publish_due(db, settings, at=scheduled)
    assert delivered == [("facebook", facebook.idempotency_key)]
    assert facebook.status == "published" and instagram.status == "approved"
    account.live_enabled = True
    db.commit()
    advance_queue(db, settings)
    assert instagram.status == "scheduled" and not instagram.dry_run
    assert facebook.scheduled_at == scheduled and facebook.status == "published"
