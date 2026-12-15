from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from social.adapters import ADAPTERS
from social.app import create_app
from social.campaigns import import_campaigns
from social.db import now
from social.facts import load_facts, save_facts
from social.models import Account, Asset, MediaCampaign, MediaJob, Post
from social.providers import Providers
from social.publishing.pipeline import generate
from social.publishing.scheduler import companion_posts, permitted, schedule
from social.seed import seed_media
from social.studio.generation.prompting import write_prompt
from social.studio.generation.video_shape import requested_shapes
from social.studio.media_studio import CreativeBrief, queue_jobs, replenish_campaigns
from social.studio.series import TULIA, Series, construction_brief, episode_tags, series_status


@pytest.fixture
def current(db):
    return save_facts(db, {
        "version": "current", "brand_voice": "Clear", "hashtags": {},
        "facts": [{"id": "brand", "product": "company", "text": "Test brand."}],
    })


@pytest.fixture
def campaigns(db, settings, current):
    db.commit()
    imported = import_campaigns(db, settings, TULIA)
    return [db.get(MediaCampaign, r["id"]) for r in imported["campaigns"]]


def enable(db, settings, monkeypatch, campaign):
    for platform in campaign.brief["platforms"]:
        monkeypatch.setitem(ADAPTERS, platform, lambda *args: SimpleNamespace(dry=False))
    settings.ai_mode = "live"
    settings.live_platforms = ",".join(campaign.brief["platforms"])
    campaign.enabled = True
    db.commit()


def original(db, episode, edition):
    asset = Asset(
        original_name=episode.file, source="ai_generated", generator="test", prompt="Test concept",
        rights="public", checksum="a" * 64, storage_key="test.mp4",
        media={"mime": "video/mp4", "duration": 15.5, "width": 720, "height": 1280},
        tags=episode_tags(episode.file, edition),
    )
    db.add(asset)
    db.flush()
    return asset


def test_import_from_studio_and_link_original(db, settings, current):
    db.commit()
    with TestClient(create_app(settings)) as client:
        url = "/forms/series-campaigns"
        assert client.post(url).status_code == 403
        token = client.get("/api/session").json()["csrf"]
        page = client.post(url, data={"csrf": token})
        assert "Added 2 paused campaigns" in page.text
        assert "0 of 84 remaining files" in page.text
        assert "01 - Make it a star" in page.text and "42 - Remind me later" in page.text
        assert "14 construction studies" in page.text
        saved = db.scalars(select(MediaCampaign)).all()
        assert len(saved) == 2 and not any(c.enabled for c in saved)
        mini = next(c for c in saved if c.brief["series"]["episodes"])
        assert mini.brief["interval_hours"] == 24 and mini.brief["product"] == "design_studio"
        mini.name = "Renamed"
        db.commit()
        assert "Added 0 paused campaigns" in client.post(url, data={"csrf": token}).text
        assert len(db.scalars(select(MediaCampaign)).all()) == 2
        assert "Caption direction" in client.get(f"/admin/media-campaigns/{mini.id}/edit").text
        assert not db.scalar(select(MediaJob)) and not db.scalar(select(Post))
        _, video = seed_media()
        data = {"csrf": token, "series_edition": "Posts", "rights": "public", "source": "ai_edited",
                "generator": "Test generator", "prompt": "Test prompt"}
        for filename, expected in (("wrong.mp4", 400), ("01 - Make it a star.mp4", 201)):
            response = client.post("/forms/assets", data=data, headers={"Accept": "application/json"},
                                   files={"file": (filename, video, "video/mp4")})
            assert response.status_code == expected
        asset = db.get(Asset, response.json()["id"])
        assert asset.source == "ai_edited" and asset.tags["series_edition"] == "Posts"
        assert asset.tags["product"] == "canopies"
        assert "1 of 84 remaining files" in client.get("/admin/media-studio").text


def test_tulia_uses_exact_editions_and_stops_after_last(db, settings, campaigns, monkeypatch):
    mini, construction = campaigns
    series = Series.model_validate(mini.brief["series"])
    assert len(series.episodes) == 42
    assert series.episodes[21].file == "22 - Move it. Undo it..mp4"
    assert not any("$" in e.angle for e in series.episodes)
    first = series.episodes[0]
    originals = {name: original(db, first, name) for name in ("Posts", "Widescreen")}
    enable(db, settings, monkeypatch, mini)
    replenish_campaigns(db, settings)
    assert mini.sequence == 1 and construction.sequence == 0
    assert now() + timedelta(hours=23) < mini.next_run_at <= now() + timedelta(hours=24)
    jobs = db.scalars(select(MediaJob)).all()
    assert {j.platform for j in jobs} == {"instagram", "facebook", "youtube", "linkedin"}
    for job in jobs:
        assert job.state == "complete" and job.brief["series_episode"] == first.title
        post = db.get(Post, job.post_id)
        edition = "Widescreen" if job.platform == "linkedin" else "Posts"
        assert post.asset_ids == [originals[edition].id]
        assert post.status == "draft" and post.product == first.product and not post.human_review_required
    fixture = settings.model_copy(update={"ai_mode": "fixture"})
    provider = Mock(wraps=Providers(fixture))
    generate(db, fixture, post, provider)
    context = provider.caption.call_args.args[0]
    assert context["media"][0]["idea"] == first.angle
    assert context["media_kind"] == "design_study" and context["ai_disclosure"]
    assert "Design Studio" in context["style_brief"]["series_direction"]
    assert post.status == "generated" and post.ai_disclosure

    mini.next_run_at = now()
    db.commit()
    replenish_campaigns(db, settings)
    assert mini.sequence == 1 and "previous batch" in mini.error
    for post in db.scalars(select(Post)):
        post.status = "published"
    mini.sequence = 41
    for edition in ("Posts", "Widescreen"):
        original(db, series.episodes[-1], edition)
    db.commit()
    replenish_campaigns(db, settings)
    assert not mini.enabled and mini.sequence == 42
    assert series_status(db, mini)["next"] is None
    assert len(db.scalars(select(Post)).all()) == 8


@pytest.mark.parametrize("edition", ["Posts", "Widescreen"])
def test_tulia_only_needs_the_connected_editions_and_resumes_in_sequence(
    db, settings, campaigns, monkeypatch, edition,
):
    mini, _ = campaigns
    series = Series.model_validate(mini.brief["series"])
    enable(db, settings, monkeypatch, mini)
    platforms = mini.brief["platforms"]
    for p in platforms:
        db.get(Account, p).paused = True
    db.commit()
    replenish_campaigns(db, settings)
    assert mini.sequence == 0 and mini.enabled and "Waiting" in mini.error

    selected = {p for p in platforms if series.edition(p) == edition}
    for p in selected:
        db.get(Account, p).paused = False
    first = original(db, series.episodes[0], edition)
    db.commit()
    replenish_campaigns(db, settings)
    posts = db.scalars(select(Post)).all()
    assert {p.platform for p in posts} == selected and all(p.asset_ids == [first.id] for p in posts)
    assert mini.sequence == 1 and mini.enabled and not mini.error
    for post in posts:
        post.status = "published"
    for p in platforms:
        db.get(Account, p).paused = False
    second = {key: original(db, series.episodes[1], key) for key in ("Posts", "Widescreen")}
    mini.next_run_at = now()
    db.commit()
    replenish_campaigns(db, settings)
    drafts = db.scalars(select(Post).where(Post.status == "draft")).all()
    assert mini.sequence == 2 and len(drafts) == 4
    for post in drafts:
        assert post.asset_ids == [second[series.edition(post.platform)].id]


@pytest.mark.parametrize("problem", ["missing", "duplicate", "expired", "not_public", "demo_only", "removed", "facts"])
def test_unavailable_episode_never_skips_or_partially_posts(db, settings, campaigns, monkeypatch, problem):
    mini, _ = campaigns
    first = Series.model_validate(mini.brief["series"]).episodes[0]
    original(db, first, "Posts")
    if problem != "missing":
        asset = original(db, first, "Widescreen")
        if problem == "duplicate":
            original(db, first, "Widescreen")
        elif problem == "expired":
            asset.rights_expire_at = now() - timedelta(hours=1)
        elif problem == "not_public":
            asset.rights = "not_public"
        elif problem == "demo_only":
            asset.demo_only = True
        elif problem == "removed":
            asset.removed_at = now()
        elif problem == "facts":
            stale = save_facts(db, {"version": "old", "brand_voice": "Clear", "hashtags": {}, "facts": []})
            mini.brief = mini.brief | {"facts_id": stale.id}
    enable(db, settings, monkeypatch, mini)
    replenish_campaigns(db, settings)
    assert mini.sequence == 0 and not mini.enabled and first.title in mini.error
    assert not db.scalar(select(MediaJob)) and not db.scalar(select(Post))


def test_construction_runs_independently_and_rotates(db, settings, campaigns, monkeypatch, house_logo):
    mini, builds = campaigns
    builds.brief = builds.brief | {"website": False}
    enable(db, settings, monkeypatch, builds)
    settings.runway_api_key = SecretStr("fixture")
    replenish_campaigns(db, settings)
    assert builds.sequence == 1 and mini.sequence == 0
    assert not db.scalar(select(Post))
    jobs = db.scalars(select(MediaJob)).all()
    assert len(jobs) == len(builds.brief["platforms"])
    [master] = [j for j in jobs if j.state == "queued"]
    assert master.brief["construction_study"] == "A frame by the water"
    assert master.brief["series_id"] == "construction" and "lakeside" in master.brief["use_case"]
    assert not master.brief.get("original_candidates")
    assert master.brief["operation"] == "video" and len(master.brief["video_segments"]) == 3
    assert series_status(db, builds)["next"].title == "Shade in a zigzag"
    builds.sequence = 14
    assert series_status(db, builds)["next"].title == "A frame by the water"


def test_construction_chooses_render_shape_from_working_accounts(db, settings, campaigns, monkeypatch, house_logo):
    _, builds = campaigns
    builds.brief = builds.brief | {"website": False}
    enable(db, settings, monkeypatch, builds)
    settings.runway_api_key = SecretStr("fixture")
    settings.live_platforms = "linkedin"
    replenish_campaigns(db, settings)
    [job] = db.scalars(select(MediaJob)).all()
    assert job.platform == "linkedin" and job.state == "queued"
    assert requested_shapes(job.brief["prompt"])["linkedin"] == "landscape"
    assert "Instagram" not in job.brief["prompt"] and "media_destinations" not in job.brief
    assert builds.sequence == 1 and len(builds.brief["platforms"]) == 4


def test_all_construction_storyboards_fit_the_builder(db, settings, house_logo):
    load_facts(db, Path("config/facts.tudelu-2026-11-17-builder-v2.yaml"))
    db.commit()
    imported = import_campaigns(db, settings, TULIA)
    campaign = db.get(MediaCampaign, imported["campaigns"][1]["id"])
    series = Series.model_validate(campaign.brief["series"])
    assert len(series.builds) == 14
    for i, build in enumerate(series.builds):
        brief = construction_brief(series, CreativeBrief.model_validate(campaign.brief), build)
        for stage, shot in zip(build.stages, brief.shots, strict=True):
            assert stage in shot.setting and build.system == shot.configuration
        shapes = requested_shapes(brief.prompt)
        assert all(shapes[p] == ("landscape" if p in series.widescreen else "vertical") for p in brief.platforms)
        jobs = queue_jobs(db, settings, brief, campaign=campaign, sequence=i, snapshot={})
        [owner] = [job for job in jobs if job.state == "queued"]
        result = write_prompt(db, settings, owner)
        assert len(result["video_segments"]) == 3


@pytest.mark.parametrize("order", [("construction", "tulia-mini"), ("tulia-mini", "construction")])
def test_companions_share_a_day_only_with_each_other_and_within_limits(
    db, settings, campaigns, current, order,
):
    from social.config import profiles

    def approved(series_id, index):
        post = Post(platform="youtube", account_id="dry-youtube", campaign="A renamed campaign",
                    status="approved", facts_id=current.id, human_review_required=False,
                    kind="non_promotional", asset_ids=[])
        db.add(post)
        db.flush()
        db.add(MediaJob(post_id=post.id, platform=post.platform, state="complete",
                        batch_key=str(index), brief={"series_id": series_id}))
        db.commit()
        return post

    start = (now() + timedelta(days=2)).replace(hour=14, minute=0, second=0, microsecond=0)
    first = approved(order[0], 1)
    second = approved(order[1], 2)
    unrelated = approved("unrelated", 3)
    assert not companion_posts(db, unrelated)
    assert companion_posts(db, second) == {first.id}
    t1 = schedule(db, settings, first, earliest=start)
    t2 = schedule(db, settings, second, earliest=start)
    assert t2.date() == t1.date()
    assert t2 - t1 >= timedelta(hours=3)
    profile = profiles(settings)["youtube"]
    assert not permitted(t1 + timedelta(hours=1), second, [first], profile, settings, companions={first.id})
    strict = profile.model_copy(update={"hard_cap": 1})
    assert not permitted(t2, second, [first], strict, settings, companions={first.id})
    assert not permitted(t2, unrelated, [first], profile, settings)
    assert schedule(db, settings, unrelated, earliest=start).date() > t1.date()
