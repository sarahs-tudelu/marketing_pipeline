"""Browser tests for uploading and recovering Studio media."""

import asyncio
import base64
import os
import time
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

from social.app import create_app
from tests.web.test_studio_ui import serve_studio_request  # noqa: F401


def test_drop_tulia_folder_uses_edition_and_keeps_only_direct_media(db, settings, browser_binary, tmp_path):
    playwright = pytest.importorskip("playwright.async_api")
    folder = tmp_path / "Widescreen"
    folder.mkdir()
    for name in ["01 - Make it a star.mp4", "02 - The hourglass.mp4", "Post copy.txt"]:
        (folder / name).write_bytes(b"fake file for selection only")
    (folder / "nested").mkdir()
    (folder / "nested" / "other.mp4").write_bytes(b"ignore me")

    async def exercise(client):
        async with playwright.async_playwright() as driver:
            browser = await driver.chromium.launch(executable_path=browser_binary, headless=True)
            page = await browser.new_page()
            await page.route("**/*", lambda route: serve_studio_request(route, client))
            await page.goto("http://studio.test/admin/assets?edition=Posts")
            await playwright.expect(page.get_by_text("Tulia Mini · Posts")).to_be_visible()
            session = await page.context.new_cdp_session(page)
            data = {"items": [], "files": [str(folder)], "dragOperationsMask": 1}
            for kind in ("dragEnter", "dragOver", "drop"):
                await session.send("Input.dispatchDragEvent", {"type": kind, "x": 360, "y": 250, "data": data})
            form = page.locator("form[data-library-upload]")
            await playwright.expect(form.locator("li")).to_have_count(2)
            await playwright.expect(form.locator('[name="series_edition"]')).to_have_value("Widescreen")
            await playwright.expect(page.get_by_text("Tulia Mini · Posts")).to_have_count(0)
            await playwright.expect(page.get_by_label("Usage rights for uploads", exact=True)).to_have_value("")
            await browser.close()

    with TestClient(create_app(settings), base_url="http://studio.test") as client:
        asyncio.run(exercise(client))


def test_library_drop_many_files_preserves_failed_queue(db, settings, assets, browser_binary, tmp_path):
    from sqlalchemy import select

    from social.models import Asset

    playwright = pytest.importorskip("playwright.async_api")
    data = (settings.media_dir / assets[0].storage_key).read_bytes()

    async def exercise(client):
        async with playwright.async_playwright() as driver:
            browser = await driver.chromium.launch(executable_path=browser_binary, headless=True)
            page = await browser.new_page()
            page.set_default_timeout(5000)
            errors, requests = [], []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            async def serve(route):
                if route.request.method == "POST":
                    requests.append(route.request.post_data_buffer)
                await serve_studio_request(route, client)

            async def drop(names):
                await page.evaluate("""([names, jpeg]) => {
                    const transfer = new DataTransfer();
                    const bytes = Uint8Array.from(atob(jpeg), c => c.charCodeAt(0));
                    for (const name of names) {
                        const file = new File([name.endsWith('.jpg') ? bytes : 'invalid'], name,
                                              {type: 'image/jpeg', lastModified: 1});
                        transfer.items.add(file);
                    }
                    for (const type of ['dragover','drop']) {
                        const event = new DragEvent(type, {dataTransfer: transfer, bubbles: true, cancelable: true});
                        document.querySelector('#library h2').dispatchEvent(event);
                        if (!event.defaultPrevented) throw Error('Browser would open the file');
                    }
                }""", [names, base64.b64encode(data).decode()])

            await page.route("**/*", serve)
            await page.goto("http://studio.test/admin/assets")
            form = page.locator("form[data-library-upload]")
            await drop(["first.jpg", "bad.txt"])
            await drop(["first.jpg", "last.jpg"])
            await playwright.expect(form.locator("li")).to_have_count(3)
            assert not requests
            await form.get_by_label("Usage rights").select_option("public")
            await page.get_by_label("File owner (optional)", exact=True).fill("Studio fixtures")
            await form.get_by_role("button", name="Upload 3 files").click()
            await playwright.expect(form.get_by_role("alert")).to_contain_text("1 of 3 saved. bad.txt")
            assert len(requests) == 2
            await playwright.expect(form.locator("li")).to_have_count(2)
            await form.get_by_role("button", name="Remove bad.txt").click()
            await playwright.expect(form.get_by_label("Usage rights")).to_have_value("public")
            await page.set_viewport_size({"width": 390, "height": 844})
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.screenshot(path=str(tmp_path / "library-drop.png"))
            await form.get_by_role("button", name="Ingest asset").click()
            await playwright.expect(page.locator(".library-table")).to_contain_text("last.jpg")
            assert len(requests) == 3 and all(b"Studio fixtures" in body for body in requests)
            assert not errors
            await browser.close()

    with TestClient(create_app(settings), base_url="http://studio.test") as client:
        asyncio.run(exercise(client))
    saved = db.scalars(select(Asset).where(Asset.owner == "Studio fixtures")).all()
    assert sorted(a.original_name for a in saved) == ["first.jpg", "last.jpg"]
    assert all(a.rights == "public" and a.checksum == assets[0].checksum for a in saved)


@pytest.mark.parametrize("session_state", ["missing", "expired", "replaced"])
def test_stale_upload_refreshes_session_before_one_submission(
    db, settings, assets, monkeypatch, session_state
):
    playwright = pytest.importorskip("playwright.async_api")
    media_bytes = (settings.media_dir / assets[0].storage_key).read_bytes()

    async def exercise(client):
        async with playwright.async_playwright() as driver:
            browser = await driver.chromium.launch(
                executable_path=os.environ["BROWSER_BINARY"], headless=True
            )
            page = await browser.new_page()
            requests, refreshes = [], []

            async def serve(route):
                response = await serve_studio_request(route, client)
                if urlsplit(route.request.url).path == "/api/session":
                    refreshes.append(response.json()["csrf"])
                if route.request.method == "POST":
                    requests.append((route.request, response.status_code))

            await page.route("**/*", serve)
            await page.goto("http://studio.test/admin/upload")
            form = page.locator('form[action="/forms/assets"]')
            old_token = await form.locator('[name="csrf"]').input_value()
            await form.locator('[name="rights"]').select_option("public")
            await form.locator('[name="owner"]').fill("Company-owned original")
            await form.locator('[name="file"]').set_input_files(
                {"name": "session-recovery.jpg", "mimeType": "image/jpeg", "buffer": media_bytes}
            )
            cookie = next(c for c in await page.context.cookies() if c["name"] == "session")
            if session_state == "missing":
                await page.context.clear_cookies()
                cookie_header = ""
            else:
                if session_state == "expired":
                    signer = TimestampSigner(settings.session_secret.get_secret_value())
                    payload = signer.unsign(cookie["value"])
                    with monkeypatch.context() as patch:
                        patch.setattr(TimestampSigner, "get_timestamp", lambda self: int(time.time()) - 3601)
                        cookie["value"] = signer.sign(payload).decode()
                else:
                    client.cookies.clear()
                    client.get("/api/session")
                    cookie["value"] = client.cookies.get("session")
                await page.context.add_cookies([cookie])
                cookie_header = f"session={cookie['value']}"
            # The unrefreshed token must still be rejected by the server.
            client.cookies.clear()
            rejected = client.post(
                "/forms/control",
                headers={"cookie": cookie_header},
                data={"csrf": old_token, "enabled": "true"},
            )
            assert rejected.status_code == 403
            async with page.expect_navigation():
                await form.get_by_role("button", name="Ingest asset").click()
            assert len(refreshes) == len(requests) == 1
            assert refreshes[0] != old_token
            request, status = requests[0]
            assert status == 200
            assert media_bytes in request.post_data_buffer
            assert refreshes[0].encode() in request.post_data_buffer
            assert b"Company-owned original" in request.post_data_buffer
            assert await page.get_by_role("heading", name="Asset library", exact=True).count() == 1
            assert await page.locator(".session-error").count() == 0
            await browser.close()

    with TestClient(create_app(settings), base_url="http://studio.test") as client:
        asyncio.run(exercise(client))


def test_storage_upload_failure_is_visible_and_form_can_retry(db, settings, assets, monkeypatch, tmp_path):
    from botocore.exceptions import ClientError

    from social.storage import LocalStore

    playwright = pytest.importorskip("playwright.async_api")
    original = LocalStore.put
    data = (settings.media_dir / assets[0].storage_key).read_bytes()

    def failed_put(*args, **kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "private-token"}}, "PutObject")

    monkeypatch.setattr(LocalStore, "put", failed_put)

    async def exercise(client):
        async with playwright.async_playwright() as driver:
            browser = await driver.chromium.launch(executable_path=os.environ["BROWSER_BINARY"], headless=True)
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            page.set_default_timeout(5000)
            await page.route("**/*", lambda route: serve_studio_request(route, client))
            await page.goto("http://studio.test/admin/upload")
            form = page.locator('form[action="/forms/assets"]')
            await form.locator('[name="rights"]').select_option("public")
            await form.locator('[name="owner"]').fill("Company-owned original")
            await form.locator('[name="file"]').set_input_files({
                "name": "original.jpg", "mimeType": "image/jpeg", "buffer": data,
            })
            async with page.expect_navigation():
                await form.get_by_role("button", name="Ingest asset").click()
            await playwright.expect(page.get_by_role("alert")).to_contain_text("bucket write permissions")
            await playwright.expect(form.locator('[name="rights"]')).to_have_value("public")
            await playwright.expect(form.locator('[name="owner"]')).to_have_value("Company-owned original")
            await playwright.expect(page.get_by_role("status")).to_contain_text("select the file again")
            assert "private-token" not in await page.content()
            await page.screenshot(path=str(tmp_path / "upload-error.png"), full_page=True)
            monkeypatch.setattr(LocalStore, "put", original)
            await form.locator('[name="file"]').set_input_files({
                "name": "original.jpg", "mimeType": "image/jpeg", "buffer": data,
            })
            async with page.expect_navigation():
                await form.get_by_role("button", name="Ingest asset").click()
            assert await page.get_by_role("alert").count() == 0
            assert await page.get_by_role("heading", name="Asset library", exact=True).count() == 1
            await browser.close()

    with TestClient(create_app(settings), base_url="http://studio.test") as client:
        asyncio.run(exercise(client))


@pytest.mark.parametrize("failure", ["network", "unauthorized", "invalid_token"])
def test_session_refresh_failure_keeps_entries_and_allows_retry(db, settings, assets, failure):
    playwright = pytest.importorskip("playwright.async_api")

    async def exercise(client):
        async with playwright.async_playwright() as driver:
            browser = await driver.chromium.launch(
                executable_path=os.environ["BROWSER_BINARY"], headless=True
            )
            page = await browser.new_page()
            requests = []
            fail_refresh = True

            async def serve(route):
                assert urlsplit(route.request.url).netloc == "studio.test"
                if fail_refresh and urlsplit(route.request.url).path == "/api/session":
                    if failure == "network":
                        await route.abort()
                    else:
                        await route.fulfill(
                            status=401 if failure == "unauthorized" else 200,
                            content_type="application/json",
                            body='{"csrf": null}',
                        )
                    return
                if route.request.method == "POST":
                    requests.append(route.request)
                await serve_studio_request(route, client)

            await page.route("**/*", serve)
            await page.goto("http://studio.test/admin/compose")
            form = page.locator('form[action="/forms/posts"]')
            await form.locator('[name="campaign"]').fill("Preserved campaign")
            await form.locator('[name="asset_ids"]').check()
            button = form.get_by_role("button", name="Create draft")
            await button.click()
            await playwright.expect(form.get_by_role("alert")).to_contain_text("Nothing was submitted")
            assert not requests
            assert await button.is_enabled()
            assert await form.locator('[name="campaign"]').input_value() == "Preserved campaign"
            assert await form.locator('[name="asset_ids"]').is_checked()
            assert await form.get_attribute("aria-busy") is None
            fail_refresh = False
            async with page.expect_navigation():
                await button.click()
            assert len(requests) == 1
            assert await page.get_by_role("heading", name="Preserved campaign", exact=True).count() == 1
            await browser.close()

    with TestClient(create_app(settings), base_url="http://studio.test") as client:
        asyncio.run(exercise(client))
