import asyncio
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func

from social.app import create_app
from social.attention import attention_query
from social.db import now
from social.models import CheckResult, MediaJob, Post, PostAvailability, PostRepost, PostRetry, Transition
from tests.web.test_studio_ui import serve_studio_request


def rendition(db, original, status="failed", **fields):
    row = Post(
        platform=original.platform,
        facts_id=original.facts_id,
        asset_ids=original.asset_ids,
        campaign=original.campaign,
        status=status,
        **fields,
    )
    db.add(row)
    db.flush()
    return row


def revision(db, source, successor=None, **fields):
    job = MediaJob(
        platform=source.platform,
        batch_key=str(uuid4()),
        brief={"replaces": {"post_id": source.id}},
        post_id=successor.id if successor else None,
        **fields,
    )
    db.add(job)
    db.flush()
    return job


def test_badge_and_queue_follow_latest_leaf_of_each_post(db, settings, post):
    post.status = "failed"
    first = rendition(db, post)
    retry = rendition(db, post)
    revision(db, post, retry, state="complete")  # The media job moved to the delivery retry.
    db.add(PostRetry(original_post_id=first.id, retry_post_id=retry.id, actor="admin"))
    sibling = rendition(db, post)
    revision(db, post, sibling, state="complete")
    current = rendition(db, post, error="Platform declined this rendition")
    revision(db, retry, current, state="complete")
    repair = revision(db, current, state="failed", error="The fascia is disconnected")
    revision(db, current, state="cancelled")  # An abandoned repair has no rendition.
    other = rendition(db, post, status="awaiting_review")
    other_platform = rendition(db, post, status="awaiting_manual")
    other_platform.platform = "tiktok"
    db.commit()
    expected = {current.id, other.id, other_platform.id}
    assert set(db.scalars(attention_query(Post.id))) == expected
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/attention-count").json() == {"count": 3}
        queue = client.get("/admin/queues").text
        assert "data-attention-count >3</span>" in queue
        assert "data-attention-count >3</span>" in client.get("/").text
        assert all(f"/posts/{pid}?" in queue for pid in expected)
        assert all(f"/posts/{old.id}?" not in queue for old in (post, first, retry, sibling))
        assert "Platform declined this rendition" in queue and f"#job-{repair.id}" in queue
    current.status = "scheduled"
    db.commit()
    assert set(db.scalars(attention_query(Post.id))) == {other.id, other_platform.id}


def test_closed_latest_and_deleted_repost(db, settings, post):
    post.status = "published"
    db.add(PostAvailability(post_id=post.id, state="unavailable", reason="Platform returned 404"))
    repost = rendition(db, post, status="deleted")
    db.add(PostRepost(original_post_id=post.id, repost_post_id=repost.id, actor="admin"))
    db.commit()
    assert db.scalars(attention_query(Post.id)).all() == [post.id]
    repost.status = "failed"
    db.add(
        MediaJob(
            platform=repost.platform,
            batch_key=str(uuid4()),
            brief={},
            post_id=repost.id,
            state="complete",
            dismissed_at=now(),
        )
    )
    db.commit()
    assert db.scalar(attention_query(func.count(Post.id))) == 0
    with TestClient(create_app(settings)) as client:
        queue = client.get("/admin/queues").text
        assert "No posts need attention" in queue and "data-attention-count hidden>0" in queue


def test_only_latest_checks_explain_a_held_rendition(db, settings, post):
    post.status = "held"
    db.add(
        Transition(
            post_id=post.id,
            from_status="generated",
            to_status="held",
            reason="Pre-publish checks: vision_review",
        )
    )
    db.flush()
    db.add(
        Transition(
            post_id=post.id, from_status="held", to_status="held", reason="Prepared MP4 disclosure for review"
        )
    )
    for run, reason in [
        ("old", "Old underside objection"),
        ("new", "Top rod appears thicker than the doorway"),
    ]:
        db.add(
            CheckResult(
                post_id=post.id, run_id=run, name="vision_review", passed=False, details={"reasons": [reason]}
            )
        )
    # More than the overview's normal history limit may wait for review.
    for i in range(201):
        rendition(db, post, status="awaiting_review", created_at=now() - timedelta(days=i))
    db.commit()
    with TestClient(create_app(settings)) as client:
        queue = client.get("/admin/queues").text
        assert "data-attention-count >202" in queue and f"/posts/{post.id}?" in queue
        assert "Top rod appears thicker than the doorway" in queue and "Old underside objection" not in queue


@pytest.mark.skipif(not os.getenv("BROWSER_BINARY"), reason="BROWSER_BINARY is not configured")
def test_attention_refresh_follows_a_replacement_even_when_count_is_unchanged(db, post, settings):
    playwright = pytest.importorskip("playwright.async_api")
    post.status = "held"
    db.commit()

    async def exercise(client):
        async with playwright.async_playwright() as driver:
            browser = await driver.chromium.launch(
                executable_path=os.environ["BROWSER_BINARY"], headless=True
            )
            page = await browser.new_page()
            await page.route("**/*", lambda route: serve_studio_request(route, client))
            await page.goto("http://studio.test/admin/queues")
            badge = page.locator("[data-attention-count]")
            await playwright.expect(badge).to_have_text("1")
            row = page.locator("#attention-panel tbody tr")
            await playwright.expect(row).to_have_count(1)
            successor = rendition(db, post, error="Latest delivery error")
            revision(db, post, successor, state="complete")
            db.commit()
            await page.evaluate("window.dispatchEvent(new Event('focus'))")
            await playwright.expect(row.get_by_role("link")).to_have_attribute(
                "href", f"/posts/{successor.id}?source=queues"
            )
            await playwright.expect(row).to_contain_text("Latest delivery error")
            await page.goto("http://studio.test/")
            successor.status = "published"
            db.commit()
            await page.evaluate("window.dispatchEvent(new Event('focus'))")
            await playwright.expect(badge).to_be_hidden()
            await browser.close()

    with TestClient(create_app(settings), base_url="http://studio.test") as client:
        asyncio.run(exercise(client))
