import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from social.ads.data import LineInput, register
from social.ads.promotions import console, creative
from social.app import create_app
from social.facts import content_digest, save_facts
from social.models import CheckResult, FactSheet, Post
from social.providers import Providers
from social.publishing.gate import run_gate
from social.publishing.human_review import approve
from social.publishing.pipeline import draft, generate
from social.storage import ingest, load_assets
from tests.studio.test_video_rules import HOUSE_TAGS, house_video


@pytest.mark.parametrize("platform", ["google", "microsoft", "youtube", "reddit", "chatgpt"])
def test_prepare_console_ad_from_post(db, settings, post, platform):
    if platform == "youtube":
        video = ingest(db, settings, house_video(), "source.mp4", rights="public", tags=HOUSE_TAGS)
        post.asset_ids = [video.id]
    if platform == "chatgpt":
        picture = io.BytesIO()
        Image.new("RGB", (720, 960)).save(picture, "JPEG")
        post.asset_ids = [ingest(db, settings, picture.getvalue(), "portrait.jpg", rights="public").id]
    db.commit()
    original = (post.status, post.caption, list(post.asset_ids))
    with TestClient(create_app(settings)) as client:
        csrf = client.get("/api/session").json()["csrf"]
        url = f"/forms/posts/{post.id}/create-ad"
        form = {"csrf": csrf, "ad_platform": platform}
        assert f'value="{platform}"' in client.get(f"/posts/{post.id}").text
        location = client.post(url, data=form, follow_redirects=False).headers["location"]
        assert client.post(url, data=form, follow_redirects=False).headers["location"] == location
        ad = db.get(Post, location.split("/")[-1])
        assert ad.platform == platform and ad.ad_only and ad.style_tags["source_post_id"] == post.id
        assert ad.facts_id == post.facts_id
        assets = load_assets(db, ad.asset_ids)
        if platform == "chatgpt":
            assert assets[0].media["width"] == assets[0].media["height"]
            assert assets[0].tags["source_asset_ids"] == post.asset_ids
        else:
            assert ad.asset_ids == post.asset_ids
        generate(db, settings, ad)
        run_gate(db, settings, ad)
        assert ad.status == "awaiting_review", ad.error
        page = client.get(location).text
        assert f'href="{console.CONSOLES[platform]}"' not in page
        if platform in console.SEARCH:
            assert page.count('name="search_headline"') == 4
            assert "Search description 2" in page
        approve(db, settings, ad, "tester", content_digest(ad, assets))
        assert ad.status == "approved" and "Internal preview" in client.get(location).text
        db.refresh(post)
        assert (post.status, post.caption, post.asset_ids) == original


def test_reviewed_google_copy_media_and_tracking(db, settings, post, monkeypatch):
    facts = db.get(FactSheet, post.facts_id)
    post.facts_id = save_facts(
        db,
        facts.document
        | {"version": "console-test", "demo_only": False, "canonical_urls": ["https://tudelu.com/"]},
    ).id
    db.commit()
    ad = creative.from_studio_post(db, post, "tester", "google", settings=settings)
    assert creative.from_studio_post(db, post, "tester", "microsoft", settings=settings).id != ad.id
    generate(db, settings, ad)
    run_gate(db, settings, ad)
    assets = load_assets(db, ad.asset_ids)
    fixture = Providers(settings.model_copy())
    monkeypatch.setattr("social.publishing.gate.Providers", lambda _: fixture)
    settings.ai_mode, settings.embedding_provider = "live", "openai"
    approve(db, settings, ad, "tester", content_digest(ad, assets))
    assert ad.status == "approved", list(
        db.execute(
            select(CheckResult.name, CheckResult.details).where(
                CheckResult.post_id == ad.id, CheckResult.passed.is_(False)
            )
        )
    )
    line = register(
        db,
        LineInput(
            platform="google",
            account="1234567890",
            report_id="123",
            budget_id="123",
            daily_cents=1200,
            currency="USD",
        ),
        "tester",
    )
    proposal = creative.propose(db, line, ad, "tester")
    creative.review(db, settings, proposal, "tester")
    with TestClient(create_app(settings)) as client:
        page = client.get(f"/posts/{ad.id}").text
        assert "Open Google Ads" in page and f'download="{assets[0].original_name}"' in page
        packet = client.get(f"/api/ads/creatives/{proposal.id}/packet").json()
        assert packet["delivery_status"] == "manual_placement" and packet["campaign_id"] == "123"
        assert len(packet["fields"]["Headlines"]) == 3 and len(packet["fields"]["Descriptions"]) == 2
        assert all(text.endswith("Internal demo.") for text in packet["fields"]["Descriptions"])
        assert f"utm_campaign={line.id}" in packet["final_url"]
        assert client.get(packet["assets"][0]["media_url"]).content.startswith(b"\xff\xd8")
        assert "Create paused promotion" not in client.get("/admin/ads?tab=creative").text
        csrf = client.get("/api/session").json()["csrf"]
        refused = client.post("/forms/ads/deliver", data={"csrf": csrf, "id": proposal.id, "tab": "creative"})
        assert "place it in the advertiser" in refused.text
        assets[0].rights = "not_public"
        db.commit()
        assert "Open Google Ads" not in client.get(f"/posts/{ad.id}").text


def test_ad_destinations_reject_incompatible_sources_and_organic_delivery(db, settings, post):
    with pytest.raises(ValueError, match="source video"):
        creative.from_studio_post(db, post, "tester", "youtube", settings=settings)
    with pytest.raises(ValueError, match="attached to this Studio post"):
        creative.from_studio_post(db, post, "tester", "reddit", asset_id="unrelated", settings=settings)
    with pytest.raises(ValueError, match="Invalid platform"):
        draft(db, "reddit", post.campaign, post.asset_ids, post.facts_id)
    ad = creative.from_studio_post(db, post, "tester", "reddit", settings=settings)
    original_caption = post.caption
    post.caption = "Updated after the ad draft was created."
    db.commit()
    assert ad.style_tags["source_caption"] == original_caption
    assert creative.from_studio_post(db, post, "tester", "reddit", settings=settings).id != ad.id


def test_select_one_video_from_an_image_and_video_post(db, settings, post):
    original_image = post.asset_ids[0]
    video = ingest(db, settings, house_video(), "source.mp4", rights="public", tags=HOUSE_TAGS)
    post.asset_ids = [original_image, video.id]
    db.commit()
    with TestClient(create_app(settings)) as client:
        csrf = client.get("/api/session").json()["csrf"]
        form = {"csrf": csrf, "ad_platform": "youtube", "source_asset_id": video.id}
        response = client.post(f"/forms/posts/{post.id}/create-ad", data=form, follow_redirects=False)
        ad = db.get(Post, response.headers["location"].split("/")[-1])
        assert ad.asset_ids == [video.id]
        assert ad.style_tags["source_asset_id"] == video.id
        assert post.asset_ids == [original_image, video.id]
