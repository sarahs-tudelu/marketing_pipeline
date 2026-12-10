import asyncio
import os
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from social.app import create_app
from social.models import Asset, CheckResult, MediaJob, Post, Transition
from social.publishing.lifecycle import transition
from social.storage import storage
from social.studio.editing.clip_replace import FIXES, flagged, suggested_prompt
from social.studio.media_studio import process_jobs
from tests.studio.test_idea_plans import IDEA, PRODUCTS, facts, frames, logo  # noqa: F401

REASON = (
    "At about 15–17 seconds, inside the generated storefront scene, garbled brand-like lettering appears on a "
    "neighboring storefront."
)


def run(db, settings, job):
    for _ in range(12):
        process_jobs(db, settings)
        db.refresh(job)
        if job.state == "complete":
            return
    raise AssertionError(job.error)


def held_video(db, settings, client, facts, logo):  # noqa: F811
    token = client.get("/api/session").json()["csrf"]
    created = client.post(
        "/forms/ideas/create",
        data={
            "csrf": token,
            "prompt": IDEA,
            "format": "auto",
            "kind": "auto",
            "platforms": ["instagram"],
            "rights": "public",
            "website": "on",
            "facts_id": facts.id,
            "campaign": "Introducing Tudelu",
            "operation": "video",
            "duration": "30",
            "plan_kind": "promotional",
            "shot_setting": ["backyard", "walkway", "storefront", "storefront at dusk"],
            "shot_system": PRODUCTS,
            "soundtrack": "soft ambient music in the morning",
            "end_card": "on",
            "logo_id": logo.id,
            "mode": "once",
        },
    )
    assert created.status_code == 200
    job = db.scalar(select(MediaJob))
    run(db, settings, job)
    post = db.get(Post, job.post_id)
    transition(db, post, "held", "Visual check failed")
    db.add(
        CheckResult(
            post_id=post.id,
            run_id="vision-run",
            name="vision_review",
            passed=False,
            details={
                "passed": False,
                "reasons": [REASON],
                "garbled_text": True,
                "misused_logos": True,
                "unexpected_people": False,
                "visible_claims": [],
            },
        )
    )
    db.commit()
    return token, job, post


def test_flagged_times_and_suggested_wording():
    segments = [
        {"index": i, "start": s, "duration": d} for i, (s, d) in enumerate([(0, 7), (7, 7), (14, 7), (21, 6)])
    ]
    assert flagged({"reasons": [REASON]}, segments) == {2}
    assert flagged({"reasons": ["Lettering at 7 s and around 22 seconds."]}, segments) == {1, 3}
    assert flagged({"reasons": ["The track is 30.0 s"]}, segments) == set()
    # The review's frame times place the problem even when its reasons don't say where.
    assert flagged(
        {"reasons": ["Garbled lettering on a sign."], "problem_seconds": [8.0, 9.0]}, segments
    ) == {1}
    assert flagged({"reasons": ["Signs between 3 and 4 seconds, again 22s-23s, and at 0:15."]}, segments) == {
        0,
        2,
        3,
    }
    # An aspect ratio isn't a time, and "and" alone doesn't make a range.
    assert flagged({"reasons": ["A 16:9 frame at 2 s and 25 seconds."]}, segments) == {0}
    clip = {"prompt": "Tudelu Sunshades at a storefront. Plain, unmarked surfaces."}
    assert suggested_prompt(clip, {"garbled_text": True}).endswith(FIXES["text"])
    assert suggested_prompt(clip, {"unexpected_people": True}).endswith(FIXES["people"])
    assert suggested_prompt(clip, {"visible_claims": ["x"]}) == clip["prompt"]
    long = {"prompt": "word " * 400}
    fixed = suggested_prompt(long, {"misused_logos": True})
    assert fixed.endswith(FIXES["text"]) and len(fixed.encode("utf-16-le")) <= 2000


def test_held_video_regenerates_only_the_flagged_clip(db, settings, facts, logo, monkeypatch):  # noqa: F811
    def offline(*args, **kwargs):
        raise AssertionError("Fixture mode must not contact external services")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", offline)
    with TestClient(create_app(settings)) as client:
        token, job, post = held_video(db, settings, client, facts, logo)
        page = client.get(f"/posts/{post.id}").text
        assert (
            'id="fix-clip"' in page and "What the visual check found" in page and "garbled brand-like" in page
        )
        assert '<details id="part-2" open><summary><b>Clip 3</b> · 14–21 s · storefront · Sunshades' in page
        assert page.count("Flagged by the check") == 1 and FIXES["text"] in page
        assert "one new 7-second simulated clip" in page

        too_far = client.post(f"/forms/posts/{post.id}/clips/9/regenerate", data={"csrf": token})
        assert (
            too_far.status_code == 400 and "Choose one of the parts listed on the post page" in too_far.text
        )
        queued = client.post(f"/forms/posts/{post.id}/clips/2/regenerate", data={"csrf": token, "prompt": ""})
        assert queued.status_code == 200 and str(queued.url).endswith("/admin/media-queue")
        assert (
            "Regenerating clip 3 of a" in queued.text
            and "the music and the logo end card are reused" in queued.text
        )
        again = client.post(f"/forms/posts/{post.id}/clips/1/regenerate", data={"csrf": token})
        assert again.status_code == 200
        assert "Regenerating clip 3…" in client.get(f"/posts/{post.id}").text

    jobs = db.scalars(select(MediaJob).order_by(MediaJob.created_at)).all()
    assert len(jobs) == 2
    redo = jobs[1]
    old, new = job.brief["video_segments"], redo.brief["video_segments"]
    music = next(i for i in job.source_asset_ids if db.get(Asset, i).media["mime"].startswith("audio/"))
    assert redo.brief["replaces"] == {
        "post_id": post.id,
        "media_job_id": job.id,
        "part": "2",
        "label": "clip 3",
        "clip_index": 2,
        "count": 1,
        "requested_by": "local-developer",
    }
    assert redo.brief["soundtrack_asset_id"] == music and redo.brief["workflow"] == "immediate"
    assert old[2]["output_asset_id"] not in redo.source_asset_ids and music in redo.source_asset_ids
    assert "output_asset_id" not in new[2] and new[2]["replaced_asset_id"] == old[2]["output_asset_id"]
    assert new[2]["seed"] == (old[2]["seed"] + 1) % 2**32 and new[2]["prompt"].endswith(FIXES["text"])
    # A clip made without a scene image still tells the planner what the check found.
    assert new[2]["scene_retry"]["review"] == {"passed": False, "reasons": [REASON]}
    assert new[2]["scene_retry"]["video_check"]["covers"] == "14–21 seconds of the video"
    assert "scene" not in new[2]["scene_retry"] and new[2]["scene_retry"]["prompt_edited"] is False
    assert "operator_edits" not in new[2]["scene_retry"]
    assert [new[i] for i in (0, 1, 3)] == [old[i] for i in (0, 1, 3)]

    run(db, settings, redo)
    # One new clip; the other three clips and the music are reused.
    assert [(h["stage"], h.get("segment_index")) for h in redo.task_history] == [("visual", 2)]
    clips = [s["output_asset_id"] for s in redo.brief["video_segments"]]
    assert clips[:2] + clips[3:] == [old[i]["output_asset_id"] for i in (0, 1, 3)]
    assert clips[2] != old[2]["output_asset_id"]
    result = db.get(Asset, redo.output_asset_id)
    assert result.media["duration"] == 30 and result.media["audio_codecs"] == ["aac"]
    assert result.tags["end_card"]["asset_id"] == logo.id and result.tags["media_job_id"] == redo.id
    assert result.tags["replaces"]["clip_index"] == 2 and music in result.tags["source_asset_ids"]
    assert all(f"Clip {n}: " in result.prompt for n in range(1, 5)) and FIXES["text"] in result.prompt
    last = frames(storage(settings).read(result.storage_key))[-1]
    assert last.getpixel((5, 5)) == (255, 255, 255)

    db.refresh(post)
    replacement = db.get(Post, redo.post_id)
    assert (
        replacement.id != post.id and replacement.status == "draft" and replacement.asset_ids == [result.id]
    )
    assert post.status == "failed"
    reason = db.scalars(select(Transition.reason).where(Transition.post_id == post.id)).all()[-1]
    assert reason == f"Replaced by post {replacement.id} after clip 3 was regenerated"
    with TestClient(create_app(settings)) as client:
        assert 'id="fix-clip"' not in client.get(f"/posts/{post.id}").text


@pytest.mark.parametrize("legacy", [False, True], ids=["new-request", "resume-saved-failure"])
def test_reddit_ad_soundtrack_repair_uses_instagram_source(db, settings, facts, logo, legacy):  # noqa: F811
    from unittest.mock import Mock

    from pydantic import SecretStr

    from social.ads.models import PostPromotion, PromotionRule
    from social.ads.promotions.creative_sources import from_studio_post
    from social.db import now
    from social.models import Account
    from social.studio.editing.clip_replace import source_job
    from social.studio.generation.runway import Runway
    from tests.ads.test_paid_platforms import line_for

    with TestClient(create_app(settings)) as client:
        token, source, original = held_video(db, settings, client, facts, logo)
        original.status, original.published_at = "published", now()
        db.commit()
        ad = from_studio_post(db, original, "tester", "reddit", settings=settings)
        ad.caption = "An evening under the pergola."
        ad.parts = [{"kind": "copy", "text": ad.caption}]
        transition(db, ad, "held", "Review the soundtrack")
        line = line_for(db, "reddit", "t2_123", "123")
        db.add(PromotionRule(platform="reddit", line_id=line.id, daily_cents=1000, selection="published",
                             caption_mode="optimize", copy_brief="", enabled=True, revision=1, since=now()))
        db.flush()
        promotion = PostPromotion(platform="reddit", source_id=original.id, source_digest="source", variant="optimized",
                                  line_id=line.id, post_id=ad.id, revision=1, status="held")
        db.add(promotion)
        db.flush()
        ad.style_tags = ad.style_tags | {"automatic_promotion": promotion.id}
        db.commit()
        queued = client.post(f"/forms/posts/{ad.id}/change-media",
                             data={"csrf": token, "change_request": "Change just the music to a quiet instrumental."})
        assert queued.status_code == 200
        redo = db.scalars(select(MediaJob).where(MediaJob.platform == "reddit")).one()
        assert redo.stage == "audio" and redo.brief["platforms"] == ["instagram"]
        if legacy:
            redo.brief = {k: v for k, v in redo.brief.items() if k != "render_platform"} | {
                "platforms": ["reddit"], "replaces": {k: v for k, v in redo.brief["replaces"].items() if k != "asset_id"}}
            redo.state, redo.error = "failed", "Select distinct supported platforms"
            db.commit()
            assert client.post(f"/forms/media-jobs/{redo.id}/resume", data={"csrf": token}).status_code == 200

    db.get(Account, "reddit").paused = True
    db.commit()
    process_jobs(db, settings)
    db.refresh(redo)
    assert redo.state == "queued" and not redo.task_history
    db.get(Account, "reddit").paused = False
    db.commit()
    if legacy:
        # Exercise the paid provider path against a test double. The resumed job submits only music.
        provider = Mock(spec=Runway)
        provider.submit.return_value = "replacement-music"
        redo.brief = redo.brief | {"execution_mode": "live"}
        db.commit()
        live = settings.model_copy(update={"ai_mode": "live", "runway_api_key": SecretStr("test")})
        process_jobs(db, live, provider)
        db.refresh(redo)
        assert redo.state == "running", redo.error
        provider.submit.assert_called_once()
        endpoint, payload = provider.submit.call_args.args
        assert endpoint == "text_to_music" and payload["duration"] == source.brief["duration"]
        provider.task.return_value = {"status": "SUCCEEDED", "output": ["test-audio"]}
        old_music = next(db.get(Asset, key) for key in source.source_asset_ids
                         if db.get(Asset, key).media["mime"].startswith("audio/"))
        provider.download.return_value = storage(settings).read(old_music.storage_key)
        redo.brief = redo.brief | {"execution_mode": "fixture"}
        db.commit()
        process_jobs(db, settings, provider)
        provider.task.assert_called_once_with("replacement-music")
    run(db, settings, redo)
    db.refresh(original)
    db.refresh(promotion)
    revised = db.get(Post, redo.post_id)
    assert redo.brief["platforms"] == ["instagram"] and redo.platform == revised.platform == "reddit"
    assert [item["stage"] for item in redo.task_history] == ["audio"]
    assert redo.brief["video_segments"] == source.brief["video_segments"]
    assert original.status == "published" and original.asset_ids == [source.output_asset_id]
    assert revised.asset_ids == [redo.output_asset_id] and revised.asset_ids != original.asset_ids
    assert revised.ad_only and revised.human_review_required and not revised.human_approved_digest
    assert revised.caption == ad.caption and revised.parts == ad.parts and revised.status == "generated"
    assert revised.style_tags["source_post_id"] == original.id and "automatic_promotion" not in revised.style_tags
    assert promotion.status == "held" and promotion.post_id == ad.id and not promotion.creative_id
    assert source_job(db, revised).id == redo.id


def test_clip_regeneration_needs_a_held_multi_clip_post(db, settings, facts, logo):  # noqa: F811
    with TestClient(create_app(settings)) as client:
        token, job, post = held_video(db, settings, client, facts, logo)
        transition(db, post, "failed", "Rejected by internal user")
        db.commit()
        assert 'id="fix-clip"' not in client.get(f"/posts/{post.id}").text
        refused = client.post(f"/forms/posts/{post.id}/clips/0/regenerate", data={"csrf": token})
        assert (
            refused.status_code == 400
            and "Stop scheduled delivery before changing the media" in refused.text
        )
        long = client.post(
            f"/forms/posts/{post.id}/clips/0/regenerate", data={"csrf": token, "prompt": "x" * 1001}
        )
        assert long.status_code == 400
    assert len(db.scalars(select(MediaJob)).all()) == 1


def test_fix_one_clip_in_browser(db, settings, facts, logo, tmp_path, browser_binary):  # noqa: F811
    from tests.web.test_studio_ui import serve_studio_request

    playwright = pytest.importorskip("playwright.async_api")
    capture = Path(os.getenv("UI_CAPTURE_DIR") or tmp_path)
    capture.mkdir(parents=True, exist_ok=True)

    async def exercise(client, post):
        async with playwright.async_playwright() as driver:
            browser = await driver.chromium.launch(
                executable_path=browser_binary, headless=True
            )
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            page.set_default_timeout(5000)
            errors, dialogs = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def accept(dialog):
                dialogs.append(dialog.message)
                await dialog.accept()

            page.on("dialog", accept)
            await page.route("**/*", lambda route: serve_studio_request(route, client))
            await page.goto(f"http://studio.test/posts/{post.id}")
            section = page.locator("#fix-clip")
            await playwright.expect(section.get_by_text("What the visual check found")).to_be_visible()
            flagged = section.locator("details[open]")
            await playwright.expect(flagged).to_have_count(1)
            await playwright.expect(flagged.locator("summary")).to_contain_text("Clip 3")
            await playwright.expect(flagged.get_by_label("Prompt for this clip")).to_have_value(
                re.compile(re.escape(FIXES["text"]) + "$")
            )
            await section.scroll_into_view_if_needed()
            await page.screenshot(path=str(capture / "fix-clip-desktop.png"), full_page=True)
            await page.set_viewport_size({"width": 390, "height": 844})
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.screenshot(path=str(capture / "fix-clip-mobile.png"), full_page=True)
            await page.set_viewport_size({"width": 1440, "height": 1000})
            async with page.expect_navigation():
                await flagged.get_by_role("button", name="Regenerate clip 3").click()
            assert dialogs == ["Regenerate clip 3? This makes one new 7-second simulated clip."]
            queue = page.locator("#media-queue")
            await playwright.expect(queue).to_contain_text("Regenerating clip 3 of a held post")
            await playwright.expect(queue).to_contain_text("Video clips saved: 3 / 4")
            await page.screenshot(path=str(capture / "fix-clip-progress.png"), full_page=True)
            assert not errors
            await browser.close()

    with TestClient(create_app(settings), base_url="http://studio.test") as client:
        _, _, post = held_video(db, settings, client, facts, logo)
        asyncio.run(exercise(client, post))
    assert len(db.scalars(select(MediaJob)).all()) == 2


def test_fix_button_opens_the_part_in_browser(db, settings, facts, logo, tmp_path, browser_binary):  # noqa: F811
    from tests.web.test_studio_ui import serve_studio_request

    playwright = pytest.importorskip("playwright.async_api")
    capture = Path(os.getenv("UI_CAPTURE_DIR") or tmp_path)
    capture.mkdir(parents=True, exist_ok=True)

    def held_by_vision(post, details, run_id):
        transition(db, post, "generated", "Requested automated recheck")
        db.add(
            CheckResult(post_id=post.id, run_id=run_id, name="vision_review", passed=False, details=details)
        )
        transition(db, post, "held", "vision_review")
        db.commit()

    async def exercise(client, post):
        async with playwright.async_playwright() as driver:
            browser = await driver.chromium.launch(
                executable_path=browser_binary, headless=True
            )
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.route("**/*", lambda route: serve_studio_request(route, client))

            # The check placed the problem by frame time only: the button names that clip and opens it,
            # even after it was closed.
            held_by_vision(
                post,
                {"passed": False, "reasons": ["Garbled lettering on a sign."], "problem_seconds": [8.0]},
                "frames",
            )
            await page.goto(f"http://studio.test/posts/{post.id}")
            clip = page.locator("#part-1")
            await clip.locator("summary").click()
            await playwright.expect(clip).not_to_have_attribute("open", "")
            await page.locator("#post-held").get_by_role("link", name="Fix clip 2").click()
            await playwright.expect(clip).to_have_attribute("open", "")
            await playwright.expect(clip.get_by_role("button", name="Regenerate clip 2")).to_be_in_viewport()
            await page.screenshot(path=str(capture / "fix-button-desktop.png"))
            await page.set_viewport_size({"width": 390, "height": 844})
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.screenshot(path=str(capture / "fix-button-mobile.png"))
            await page.set_viewport_size({"width": 1440, "height": 900})

            # The check didn't say where: the button asks for a choice and the list says why.
            held_by_vision(post, {"passed": False, "reasons": ["Garbled lettering on a sign."]}, "no-times")
            await page.goto(f"http://studio.test/posts/{post.id}")
            section = page.locator("#fix-clip")
            await playwright.expect(section.locator("details[open]")).to_have_count(0)
            await page.locator("#post-held").get_by_role("link", name="Choose the clip to fix").click()
            assert await page.evaluate("location.hash") == "#fix-clip"
            await playwright.expect(
                section.get_by_text("The check didn't say which clip shows this.")
            ).to_be_in_viewport()
            await page.screenshot(path=str(capture / "choose-clip-desktop.png"))
            assert not errors
            await browser.close()

    with TestClient(create_app(settings), base_url="http://studio.test") as client:
        _, _, post = held_video(db, settings, client, facts, logo)
        asyncio.run(exercise(client, post))
