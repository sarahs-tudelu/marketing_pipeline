import asyncio
import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from social import crm_access
from social.adapters import adapter
from social.adapters.base import BaseAdapter
from social.adapters.published import change, supports
from social.app import create_app
from social.db import now
from social.facts import content_digest, save_facts
from social.models import Account, Asset, CheckResult, Post, PostAvailability, RequestRecord
from social.providers import FIXTURE_HOOKS, Providers
from social.publishing import published
from social.publishing.lifecycle import PostConflict
from social.storage import load_assets


@pytest.fixture
def published_post(db, post):
    post.status, post.published_at, post.remote_id = "published", now(), "dry-original"
    db.commit()
    return post


def changed_parts(post):
    parts = [p.copy() for p in post.parts]
    parts[0]["text"] = next(h for h in FIXTURE_HOOKS[post.platform] if h != parts[0]["text"])
    return parts


def test_manage_simulation_through_forms(db, settings, published_post):
    post = published_post
    original, asset_id = post.caption, post.asset_ids[0]
    with TestClient(create_app(settings)) as client:
        detail = client.get(f"/posts/{post.id}")
        form = {"csrf": detail.context["csrf"], "version": detail.context["edit_version"]}
        base = f"/forms/posts/{post.id}/published/"
        assert "Manage post" in client.get("/admin/published-posts").text
        assert client.post(base + "delete", data={"confirmed": "on"}).status_code == 403
        assert client.post(base + "delete", data=form).status_code == 400
        suggestion = client.post(base + "rewrite", data=form | {"instructions": "Try a different opening"})
        assert suggestion.status_code == 200 and suggestion.context["rewrite_ready"]
        parts = suggestion.context["edit_parts"]
        assert parts[0]["text"] != post.parts[0]["text"]
        payload = {"part_text": [p["text"] for p in parts]}
        for i, part in enumerate(parts):
            payload[f"citations_{i}"] = part["fact_ids"]
        # Manually remove the writer's CTA before previewing the final text.
        payload["part_text"][-1] = ""
        preview = client.post(base + "preview", data=form | payload)
        assert preview.status_code == 200, preview.context.get("error_message")
        final = preview.context["caption_preview"]
        assert final.startswith(parts[0]["text"]) and parts[-1]["text"] not in final
        assert "Internal demo." in final and "#Tudelu" in final
        entry = preview.context["prepared_step"]
        db.refresh(post)
        assert post.caption == original
        rejected = client.post(base + "preview", data=form | {"part_text": ["Unapproved claim"]})
        assert rejected.status_code == 400
        changed = client.post(base + "apply-caption", data=form | {"entry": entry, "caption": "tamper"})
        assert changed.status_code == 200
        db.refresh(post)
        assert post.caption == final and post.status == "published" and post.remote_id == "dry-original"
        assert client.post(base + "apply-caption", data=form | {"entry": entry}).status_code == 409
        assert client.post(base + "delete", data=form | {"confirmed": "on"}).status_code == 409
        form["version"] = changed.context["edit_version"]
        deleted = client.post(base + "delete", data=form | {"confirmed": "on"})
        assert deleted.status_code == 200 and post.id not in deleted.text
        assert client.get(f"/posts/{post.id}").status_code == 404
        db.refresh(post)
        assert post.status == "deleted" and db.get(Asset, asset_id) is not None


@pytest.mark.parametrize(
    ("platform", "remote", "step", "action", "method", "endpoint", "payload", "reply"),
    [
        (
            "linkedin",
            "urn:li:share:12",
            "",
            "caption",
            "POST",
            "/posts/urn%3Ali%3Ashare%3A12",
            {"patch": {"$set": {"commentary": "Edited"}}},
            None,
        ),
        (
            "linkedin",
            "urn:li:ugcPost:12",
            "",
            "delete",
            "DELETE",
            "/posts/urn%3Ali%3AugcPost%3A12",
            None,
            None,
        ),
        ("pinterest", "123", "", "caption", "PATCH", "/pins/123", {"description": "Edited"}, {"id": "123"}),
        ("pinterest", "123", "", "delete", "DELETE", "/pins/123", None, None),
        ("facebook", "88_12", "", "caption", "POST", "/88_12", {"message": "Edited"}, {"success": True}),
        ("facebook", "88_12", "", "delete", "DELETE", "/88_12", None, True),
        (
            "facebook",
            "12",
            "reel-start",
            "caption",
            "POST",
            "/12",
            {"description": "Edited"},
            {"success": True},
        ),
        (
            "x",
            "12",
            "publish",
            "caption",
            "POST",
            "/2/tweets",
            {
                "text": "Edited",
                "edit_options": {"previous_post_id": "12"},
                "media": {"media_ids": ["34"]},
                "made_with_ai": False,
            },
            {"data": {"id": "55"}},
        ),
        ("x", "12", "", "delete", "DELETE", "/2/tweets/12", None, {"data": {"deleted": True}}),
    ],
)
def test_platform_requests(
    db, settings, published_post, platform, remote, step, action, method, endpoint, payload, reply
):
    post = published_post
    post.platform, post.remote_id, post.dry_run = platform, remote, False
    if step:
        db.add(
            RequestRecord(
                post_id=post.id,
                step=step,
                state="done",
                dry_run=False,
                request={"json": {"media": {"media_ids": ["34"]}}},
            )
        )
    db.commit()

    def respond(request):
        assert request.method == method and request.url.raw_path.decode().endswith(endpoint)
        assert (json.loads(request.content) if request.content else None) == payload
        if platform == "linkedin":
            assert request.headers["X-RestLi-Method"] == (
                "PARTIAL_UPDATE" if action == "caption" else "DELETE"
            )
        return httpx.Response(204) if reply is None else httpx.Response(200, json=reply)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = change(adapter(settings, db, post, client), post, action, "Edited")
    assert result == ("55" if platform == "x" and action == "caption" else remote)


def test_unsupported_posts_require_native_confirmation(db, settings, published_post):
    post = published_post
    post.dry_run = False
    for platform, remote in (("instagram", "123"), ("tiktok", "inbox-id"), ("facebook", "99"), ("x", "12")):
        post.platform, post.remote_id = platform, remote
        assert not supports(db, post, "caption")
    post.platform, post.remote_id = "instagram", "123"
    db.commit()
    version = published.revision(db, post)
    with pytest.raises(ValueError, match="Complete the change"):
        published.apply(db, settings, post, "admin", version, "delete", confirmed=True)
    db.rollback()
    with pytest.raises(ValueError, match="Confirm deletion"):
        published.apply(db, settings, post, "admin", version, "delete", native=True)
    db.rollback()
    published.apply(db, settings, post, "admin", version, "delete", native=True, confirmed=True)
    entry = db.scalar(published.records(post))
    assert post.status == "deleted" and entry.response["native"]


@pytest.mark.parametrize("status", [403, 502, 200])
def test_live_errors_preserve_original_and_prevent_uncertain_replay(
    db, settings, published_post, monkeypatch, status
):
    post = published_post
    post.platform, post.remote_id, post.account_id, post.dry_run = "pinterest", "123", "owner", False
    account = db.get(Account, post.platform)
    account.external_id = "different-owner"
    account.live_enabled = True
    settings.auth_mode = "crm"
    monkeypatch.setattr(BaseAdapter, "connected", lambda self: True)
    db.commit()
    version = published.revision(db, post)
    requests = []

    def respond(req):
        requests.append(req)
        return httpx.Response(status, json={})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:

        def delete():
            published.apply(db, settings, post, "admin", version, "delete", confirmed=True, client=client)

        with pytest.raises(ValueError, match="Reconnect"):
            delete()
        db.rollback()
        assert not requests
        account.external_id = "owner"
        db.commit()
        with pytest.raises(ValueError):
            delete()
        assert len(requests) == 1 and post.status == "published"
        if status == 403:
            assert published.pending(db, post) is None
            assert db.scalar(published.records(post)).state == "rejected"
        else:
            entry = published.pending(db, post)
            assert entry.state == "uncertain"
            with pytest.raises(PostConflict):
                delete()
            db.rollback()
            assert len(requests) == 1
            published.reconcile(db, settings, post, "verifier", str(entry.id), "applied", "")
            assert post.status == "deleted" and entry.response["confirmed_by"] == "verifier"


def test_live_caption_updates_rollover_and_pause(db, settings, published_post, monkeypatch):
    post = published_post
    post.platform, post.account_id, post.remote_id, post.dry_run = "x", "author", "12", False
    account = db.get(Account, "x")
    settings.auth_mode = "crm"
    account.external_id, account.live_enabled, account.paused = "author", True, True
    db.add(PostAvailability(post_id=post.id, state="unavailable"))
    db.add(
        RequestRecord(
            post_id=post.id,
            step="publish",
            state="done",
            dry_run=False,
            request={"json": {"media": {"media_ids": ["34"]}}},
        )
    )
    db.commit()
    # Seed a checked proposal to isolate remote delivery from paid model reviews.
    version = published.revision(db, post)
    parts = changed_parts(post)
    candidate = Post(
        caption="Edited",
        parts=parts,
        facts_id=post.facts_id,
        platform="x",
        ai_disclosure=False,
        campaign=post.campaign,
        product=post.product,
    )
    entry = published.new_record(
        db,
        post,
        "caption",
        "admin",
        version,
        "prepared",
        caption="Edited",
        parts=parts,
        embedding=[0.2],
        embedding_model="test",
        content_digest=content_digest(candidate, load_assets(db, post.asset_ids)),
    )
    db.commit()
    monkeypatch.setattr(BaseAdapter, "connected", lambda self: True)
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": {"id": "67"}}))
    ) as client:
        args = (db, settings, post, "admin", version, "caption")
        with pytest.raises(ValueError, match="paused"):
            published.apply(*args, entry_id=entry.step, client=client)
        db.rollback()
        account.paused = False
        db.commit()
        with pytest.raises(PostConflict):
            published.apply(
                db, settings, post, "another", version, "caption", entry_id=entry.step, client=client
            )
        db.rollback()
        published.apply(*args, entry_id=entry.step, client=client)
    assert post.remote_id == "67" and post.live_url.endswith("/67") and post.caption == "Edited"
    assert db.get(PostAvailability, post.id) is None


@pytest.mark.parametrize("linked", [True, False])
def test_x_native_id_verified_before_delete(db, settings, published_post, monkeypatch, linked):
    post = published_post
    post.platform, post.account_id, post.remote_id, post.dry_run = "x", "author", "123", False
    account = db.get(Account, "x")
    account.external_id, account.live_enabled = "author", True
    settings.auth_mode = "crm"
    entry = published.new_record(db, post, "caption", "admin", "before", "done")
    entry.response = {"native": True, "remote_id": "456"}
    post.remote_id = "456"
    db.commit()
    monkeypatch.setattr(BaseAdapter, "connected", lambda self: True)
    calls = []

    def respond(req):
        calls.append(req.method)
        assert req.url.path == "/2/tweets/456"
        if req.method == "GET":
            chain = ["123", "456"] if linked else ["999", "456"]
            return httpx.Response(200, json={"data": {"id": "456", "edit_history_tweet_ids": chain}})
        return httpx.Response(200, json={"data": {"deleted": True}})

    version = published.revision(db, post)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        if linked:
            published.apply(db, settings, post, "admin", version, "delete", confirmed=True, client=client)
            assert calls == ["GET", "DELETE"] and post.status == "deleted"
        else:
            with pytest.raises(ValueError, match="verify"):
                published.apply(db, settings, post, "admin", version, "delete", confirmed=True, client=client)
            db.rollback()
            assert calls == ["GET"] and post.status == "published"


def test_native_caption_with_original_media_review(db, settings, published_post, monkeypatch):
    post = published_post
    original_caption = post.caption
    fixture = Providers(settings.model_copy())
    fixture_review, fixture_embedding = fixture.review, fixture.embedding
    evidence = {"reason": "Original media review"}
    db.add(
        CheckResult(post_id=post.id, name="vision_review", run_id="original", passed=True, details=evidence)
    )
    captured = []

    def review(self, context):
        captured.append(context)
        return fixture_review(context)

    monkeypatch.setattr(Providers, "review", review)
    monkeypatch.setattr(Providers, "embedding", lambda self, text: fixture_embedding(text))
    settings.ai_mode, settings.embedding_provider = "live", "openai"
    facts = published.facts_for(db, post).model_dump(mode="json") | {"version": "public", "demo_only": False}
    post.platform, post.dry_run, post.remote_id = "instagram", False, "987"
    post.facts_id = save_facts(db, facts).id
    db.commit()
    version = published.revision(db, post)
    entry = published.preview(db, settings, post, "admin", version, changed_parts(post))
    assert captured[0]["visual_review"] == {"passed": True, "details": evidence}
    assert captured[0]["review_scope"] == "published_caption"
    args = (db, settings, post, "admin", version, "caption")
    with pytest.raises(ValueError, match="Confirm that"):
        published.apply(*args, entry_id=entry.step, native=True)
    db.rollback()
    assert post.caption == original_caption
    published.apply(*args, entry_id=entry.step, native=True, confirmed=True)
    assert post.caption == entry.request["caption"] and post.remote_id == "987" and entry.response["native"]


def test_legacy_caption_opens_without_doubling_footer(db, settings, published_post):
    post = published_post
    post.parts = []
    db.commit()
    # The fixture's topical hashtags open as their own line after the caption body.
    row, tags = published.context(db, settings, post)["edit_parts"]
    assert row["fact_ids"] == post.fact_ids and "Internal demo." not in row["text"] and "#" not in row["text"]
    assert tags["text"].startswith("#") and not tags["fact_ids"]


def test_crm_editor_cannot_manage_published_post(db, settings, published_post, monkeypatch):
    async def editor(settings, cookie):
        return "crm:12", "Editor", "editor"

    monkeypatch.setattr(crm_access, "identity", editor)
    settings.auth_mode = "crm"
    settings.crm_access_url = "https://crm.example/access"
    with TestClient(create_app(settings)) as client:
        form = {"csrf": client.get("/api/session").json()["csrf"], "confirmed": "on"}
        for action in (
            "rewrite",
            "preview",
            "apply-caption",
            "delete",
            "record-delete",
            "record-caption",
            "resolve",
        ):
            assert (
                client.post(f"/forms/posts/{published_post.id}/published/{action}", data=form).status_code
                == 403
            )


@pytest.mark.skipif(not os.getenv("BROWSER_BINARY"), reason="BROWSER_BINARY is not configured")
def test_published_actions_in_browser(db, settings, published_post):
    from tests.web.test_studio_ui import serve_studio_request

    playwright = pytest.importorskip("playwright.async_api")
    post = published_post

    async def run(client):
        async with playwright.async_playwright() as driver:
            browser = await driver.chromium.launch(
                executable_path=os.environ["BROWSER_BINARY"], headless=True
            )
            page = await browser.new_page(viewport={"width": 390, "height": 844})
            await page.route("**/*", lambda route: serve_studio_request(route, client))

            async def submit(label):
                # Studio refreshes CSRF asynchronously before it submits each form.
                async with page.expect_navigation(wait_until="load"):
                    await page.get_by_role("button", name=label, exact=True).click()

            await page.goto("http://studio.test/admin/published-posts")
            await page.locator("#simulated-linkedin summary").click()
            await page.get_by_role("link", name="Manage post").click()
            await page.get_by_text("Edit caption", exact=True).click()
            await submit("Suggest an AI rewrite")
            await playwright.expect(
                page.get_by_text("The suggested rewrite is ready", exact=False)
            ).to_be_visible()
            await submit("Preview caption")
            await playwright.expect(page.get_by_role("button", name="Apply caption to simulation")).to_be_visible()
            await page.get_by_label("Paragraph 4", exact=True).fill("")
            await playwright.expect(
                page.get_by_role("button", name="Apply caption to simulation")
            ).to_be_hidden()
            await submit("Preview caption")
            await submit("Apply caption to simulation")
            await playwright.expect(
                page.get_by_text("Published caption updated.", exact=True)
            ).to_be_visible()
            await page.get_by_text("Delete published post", exact=True).click()
            await page.get_by_label("Delete this simulated post from Studio.").check()
            await submit("Delete simulated post")
            await playwright.expect(page.get_by_text("Published post deleted.", exact=True)).to_be_visible()
            await browser.close()

    with TestClient(create_app(settings)) as client:
        asyncio.run(run(client))
    db.refresh(post)
    assert post.status == "deleted"
