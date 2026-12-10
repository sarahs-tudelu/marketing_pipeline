"""YouTube: one public video per post on the connected channel, through the YouTube Data API v3.

YouTube is also an ad destination placed through Google Ads. A social post and an ad-only draft share the
platform name and keep their own rules.
"""

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import select

from social.adapters import ADAPTERS
from social.adapters.base import Deferred, PublishError, error_for
from social.ads.platforms import AD_PLATFORMS, PAID_ONLY
from social.ads.promotions import creative
from social.app import create_app
from social.campaigns import import_campaigns
from social.config import PLATFORMS, VIDEO_ONLY, platform_name, platform_profile, profiles
from social.connections import OAuthStateError, begin, callback, refresh_all
from social.db import now
from social.facts import Facts, load_facts, render, title_and_body, title_problems
from social.models import Account, Alert, Asset, CheckResult, FactSheet, MediaCampaign, RequestRecord
from social.publishing.availability import _lookup
from social.publishing.gate import run_gate
from social.publishing.lifecycle import transition
from social.publishing.pipeline import draft, generate, publish_due
from social.publishing.post_actions import compose_post
from social.publishing.scheduler import schedule
from social.reporting.analytics import fetch, reach
from social.security import Vault
from social.seed import seed_media
from social.storage import ingest
from social.studio.generation.video_shape import requested_shapes, shape_note
from social.studio.media_studio import CreativeBrief
from social.studio.shared_media import render_platform
from tests.ads.test_paid_platforms import line_for
from tests.studio.test_video_rules import HOUSE_TAGS, house_video

CHANNEL = "UC" + "a" * 22
SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status&upload_id=SESSION-SECRET"
VIDEO = "dQw4w9WgXcQ"


@pytest.fixture(scope="module")
def video_bytes():
    return house_video()


def configured(settings, **extra):
    return settings.model_copy(
        update={
            "app_base_url": "https://social.example.org",
            "media_base_url": "https://media.example.org",
            "youtube_client_id": "yt-client",
            "youtube_client_secret": SecretStr("yt-secret"),
        }
        | extra
    )


def connect(db, settings):
    account = db.get(Account, "youtube")
    account.external_id, account.validated_at = CHANNEL, now()
    account.credentials = Vault(settings).encrypt(
        {"access_token": "ya29-SECRET", "refresh_token": "1//refresh", "scope": SCOPES}
    )
    db.commit()
    return account


def video_post(db, settings, data, *, ai=False):
    asset = ingest(db, settings, data, "film.mp4", rights="Company owned", tags=HOUSE_TAGS)
    if ai:
        asset.source, asset.generator, asset.prompt = "ai_generated", "fixture-model", "fixture-prompt"
    facts = load_facts(db, settings.facts_path)
    post = draft(db, "youtube", "YouTube test", [asset.id], facts.id, product="demo", human_review_required=False)
    generate(db, settings, post)
    return post


def claimed(db, settings, data, *, ai=False):
    post = video_post(db, settings, data, ai=ai)
    run_gate(db, settings, post)
    assert post.status == "approved", [
        (c.name, c.details) for c in db.scalars(select(CheckResult).where(CheckResult.post_id == post.id))
        if not c.passed
    ]
    schedule(db, settings, post)
    transition(db, post, "publishing", "Test worker claim")
    db.commit()
    return post


def test_youtube_is_a_video_platform_with_its_own_profile(settings):
    assert "youtube" in PLATFORMS and "youtube" in VIDEO_ONLY and platform_name("youtube") == "YouTube"
    profile = profiles(settings)["youtube"]
    assert profile.title_length == 100 and profile.max_length == 5000 and profile.max_assets == 1
    assert not profile.image_formats
    # Vertical by default, like the other short-video platforms: YouTube shows it as a Short.
    assert (profile.video_width, profile.video_height) == (720, 1280)
    # Only YouTube has a title, and it is the only platform whose profile may set one.
    assert all(not p.title_length for name, p in profiles(settings).items() if name != "youtube")


def test_youtube_keeps_its_ad_rules_for_ad_drafts(settings):
    # YouTube Ads go through Google Ads with a short headline and description; the channel's posts don't.
    assert AD_PLATFORMS.count("youtube") == 1 and "youtube" in PAID_ONLY
    assert platform_profile(settings, "youtube").max_length == 5000
    ad = platform_profile(settings, "youtube", paid=True)
    assert ad.max_length == 90 and ad.ad_headline_length == 30 and not ad.title_length
    # Destinations that are only ever ads don't change with the flag.
    assert platform_profile(settings, "reddit").max_length == platform_profile(settings, "reddit", paid=True).max_length


def test_title_is_the_captions_first_paragraph():
    assert title_and_body("Pergola shade on a terrace\n\nA slow afternoon.\n\n#Tudelu") == (
        "Pergola shade on a terrace", "A slow afternoon.\n\n#Tudelu",
    )
    assert title_and_body("Only a title") == ("Only a title", "")
    assert not title_problems("A title\n\nA description.", 100)
    assert "101 characters" in title_problems("x" * 101 + "\n\nBody", 100)[0]
    assert "single line" in title_problems("Two\nlines\n\nBody", 100)[0]
    assert "< and >" in title_problems("A title\n\n<b>Body</b>", 100)[0]
    assert title_problems("", 100)


def test_gate_holds_a_caption_whose_title_does_not_fit(db, settings, video_bytes):
    post = video_post(db, settings, video_bytes)
    assert len(title_and_body(post.caption)[0]) <= 100
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    post.parts = [{"kind": "copy", "text": "A title that runs on " + "and on " * 20, "fact_ids": []}, *post.parts]
    post.caption = render(post.parts, platform_profile(settings, "youtube"), facts, "youtube", settings)
    db.commit()
    run_gate(db, settings, post)
    assert post.status == "held"
    check = db.scalar(select(CheckResult).where(CheckResult.post_id == post.id, CheckResult.name == "title"))
    assert not check.passed and "the limit is 100" in check.details["reasons"][0]


def test_youtube_posts_are_one_video(db, settings, assets):
    facts = load_facts(db, settings.facts_path)
    post = draft(db, "youtube", "Stills", [assets[0].id], facts.id, product="demo", human_review_required=False)
    generate(db, settings, post)
    run_gate(db, settings, post)
    media = db.scalar(select(CheckResult).where(CheckResult.post_id == post.id, CheckResult.name == "media"))
    assert post.status == "held" and "YouTube posts are one video" in media.details["errors"]
    with pytest.raises(ValidationError, match="YouTube requires video"):
        CreativeBrief(campaign="Stills", prompt="A terrace", operation="image", platforms=["youtube"],
                      facts_id=facts.id, rights="public")


@pytest.mark.parametrize("ai", [False, True])
def test_dry_youtube_publish_records_requests(db, settings, video_bytes, ai):
    post = claimed(db, settings, video_bytes, ai=ai)

    def network_forbidden(request):
        pytest.fail("Dry-run attempted network access")

    a = ADAPTERS["youtube"](settings, db, post, httpx.Client(transport=httpx.MockTransport(network_forbidden)))
    result = a.publish(post, post.idempotency_key)
    assert result.status == "published" and not result.url and result.platform_post_id.startswith("dry-youtube-")
    records = {r.step: r for r in db.scalars(select(RequestRecord).where(RequestRecord.post_id == post.id))}
    assert sorted(records) == ["processing", "publish", "upload-session"]
    video = records["upload-session"].request["json"]
    title, description = title_and_body(post.caption)
    assert video["snippet"] == {"title": title, "description": description} and title and description
    # The platform's own altered-content setting carries the AI label; the caption says nothing about it.
    assert video["status"] == {
        "privacyStatus": "public", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": ai,
    }
    assert post.ai_disclosure == ai and "AI-generated" not in post.caption
    assert records["publish"].irreversible and records["publish"].request["binary"]["bytes"] > 0


def test_live_youtube_upload_waits_for_processing(db, settings, video_bytes):
    settings = configured(settings, youtube_category_id="26")
    post = claimed(db, settings, video_bytes)
    connect(db, settings)
    seen, states = [], ["uploaded", "processed"]

    def handler(request):
        seen.append(request)
        assert request.url.host == "www.googleapis.com"
        assert request.headers["authorization"] == "Bearer ya29-SECRET"
        path = request.url.path
        if path == "/upload/youtube/v3/videos" and request.method == "POST":
            assert request.url.params["uploadType"] == "resumable"
            assert request.url.params["part"] == "snippet,status"
            assert request.headers["x-upload-content-type"] == "video/mp4"
            assert int(request.headers["x-upload-content-length"]) == len(video_bytes)
            return httpx.Response(200, headers={"Location": SESSION})
        if path == "/upload/youtube/v3/videos" and request.method == "PUT":
            assert request.url.params["upload_id"] == "SESSION-SECRET"
            assert request.headers["content-type"] == "video/mp4" and request.read() == video_bytes
            return httpx.Response(201, json={"id": VIDEO, "status": {"uploadStatus": "uploaded"}})
        if path == "/youtube/v3/videos" and request.method == "GET":
            assert request.url.params["id"] == VIDEO and request.url.params["part"] == "status"
            status = {"uploadStatus": states.pop(0), "privacyStatus": "public"}
            return httpx.Response(200, json={"items": [{"id": VIDEO, "status": status}]})
        pytest.fail(f"Unexpected API request {request.method} {request.url}")

    a = ADAPTERS["youtube"](settings, db, post, httpx.Client(transport=httpx.MockTransport(handler)))
    assert a.connected()
    a.dry = False
    # YouTube is still processing the upload: the worker checks again later without uploading twice.
    with pytest.raises(Deferred):
        a.publish(post, post.idempotency_key)
    result = a.publish(post, post.idempotency_key)
    assert result.platform_post_id == VIDEO and result.status == "published"
    assert result.url == "https://www.youtube.com/watch?v=" + VIDEO
    assert [r.method for r in seen] == ["POST", "PUT", "GET", "GET"]
    sent = json.loads(seen[0].content)
    assert sent["snippet"]["categoryId"] == "26" and sent["status"]["privacyStatus"] == "public"
    # The token and the upload address, which would let its holder upload to the channel, stay encrypted.
    for record in db.scalars(select(RequestRecord)):
        saved = str(record.request) + str(record.response) + str(record.response_headers)
        assert "ya29-SECRET" not in saved and "SESSION-SECRET" not in saved


def test_live_youtube_reports_a_rejected_upload(db, settings, video_bytes):
    settings = configured(settings)
    post = claimed(db, settings, video_bytes)
    connect(db, settings)
    uploads = []

    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": SESSION})
        if request.method == "PUT":
            uploads.append(request)
            return httpx.Response(201, json={"id": VIDEO})
        status = {"uploadStatus": "rejected", "rejectionReason": "duplicate", "privacyStatus": "public"}
        return httpx.Response(200, json={"items": [{"id": VIDEO, "status": status}]})

    a = ADAPTERS["youtube"](settings, db, post, httpx.Client(transport=httpx.MockTransport(handler)))
    a.dry = False
    for _ in range(2):
        with pytest.raises(PublishError, match="already on the channel") as failure:
            a.publish(post, post.idempotency_key)
        assert failure.value.kind == "validation"
    assert len(uploads) == 1


def test_upload_address_must_be_youtubes(db, settings, video_bytes):
    settings = configured(settings)
    post = claimed(db, settings, video_bytes)
    connect(db, settings)

    def handler(request):
        assert request.method == "POST", "The video must not be sent to another address"
        return httpx.Response(200, headers={"Location": "https://uploads.example.org/session?upload_id=1"})

    a = ADAPTERS["youtube"](settings, db, post, httpx.Client(transport=httpx.MockTransport(handler)))
    a.dry = False
    with pytest.raises(PublishError, match="upload address"):
        a.publish(post, post.idempotency_key)
    with pytest.raises(PublishError, match="outside official API hosts"):
        a._validate_host("https://www.googleapis.com/drive/v3/files", True)


@pytest.mark.parametrize("finishes", [True, False], ids=["publishes", "times-out"])
def test_worker_polls_youtube_processing(db, settings, video_bytes, monkeypatch, finishes):
    from social.adapters.platforms import YouTube

    post = claimed(db, settings, video_bytes)
    post.scheduled_at = now() - timedelta(hours=4)
    db.commit()
    monkeypatch.setattr("social.publishing.scheduler.permitted", lambda *args, **kwargs: True)
    states = iter(["uploaded", "uploaded", "processed" if finishes else "uploaded"])
    request = YouTube.request

    def processing(adapter, step, *args, **kwargs):
        if step == "processing":
            kwargs["fake"] = {"items": [{"id": "dry-youtube-" + post.id, "status": {"uploadStatus": next(states)}}]}
        return request(adapter, step, *args, **kwargs)

    monkeypatch.setattr(YouTube, "request", processing)
    publish_due(db, settings)
    poll = db.scalar(select(RequestRecord).where(RequestRecord.post_id == post.id, RequestRecord.step == "processing"))
    assert post.status == "publishing" and post.next_attempt_at
    publish_due(db, settings, at=poll.created_at + timedelta(minutes=29))
    assert post.status == "publishing"
    publish_due(db, settings, at=poll.created_at + timedelta(minutes=31))
    if finishes:
        assert post.status == "published" and post.remote_id == "dry-youtube-" + post.id
    else:
        assert post.status == "failed" and "30 minutes" in post.error
    # The video itself was sent once.
    uploads = db.scalars(select(RequestRecord).where(RequestRecord.post_id == post.id, RequestRecord.step == "publish")).all()
    assert len(uploads) == 1 and uploads[0].state == "done"


@pytest.mark.parametrize(
    "status,reason,kind",
    [
        (403, "quotaExceeded", "transient"),
        (403, "rateLimitExceeded", "transient"),
        (403, "forbidden", "policy"),
        (400, "invalidTitle", "validation"),
        (400, "uploadLimitExceeded", "validation"),
        (401, "authError", "auth"),
        (503, "backendError", "transient"),
    ],
)
def test_youtube_error_classification(status, reason, kind):
    body = {"error": {"code": status, "message": "Google's own wording", "errors": [{"reason": reason}]}}
    failure = error_for(httpx.Response(status, json=body), body, platform="youtube")
    assert failure.kind == kind
    if reason == "quotaExceeded":
        # Used-up quota is not a policy rejection, which would pause the account; it returns at midnight Pacific.
        assert 0 < failure.retry_after <= 24 * 3600 + 300 and "quota" in str(failure)
    if kind == "validation":
        assert reason in str(failure) and "Google's own wording" not in str(failure)
    # Other platforms keep their own reading of a 403.
    assert error_for(httpx.Response(403, json=body), body, platform="linkedin").kind == "policy"


def token_handler(channel=CHANNEL, **token):
    def handler(request):
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            assert form["client_id"] == ["yt-client"] and form["client_secret"] == ["yt-secret"]
            assert form["redirect_uri"] == ["https://social.example.org/oauth/youtube/callback"]
            return httpx.Response(200, json={
                "access_token": "ya29-new", "refresh_token": "1//new", "expires_in": 3599,
                "token_type": "Bearer", "scope": SCOPES,
            } | token)
        if request.url.path == "/youtube/v3/channels":
            assert request.url.params["mine"] == "true" and request.headers["authorization"] == "Bearer ya29-new"
            return httpx.Response(200, json={"items": [{"id": channel}] if channel else []})
        pytest.fail(f"Unexpected request {request.url}")

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_youtube_oauth_connects_the_chosen_channel(db, settings):
    settings = configured(settings)
    url = begin(db, settings, "youtube", "browser")
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    params = parse_qs(urlparse(url).query)
    # Its own consent with its own scopes and redirect address; the Google Ads grant only carries adwords.
    assert params["scope"] == [SCOPES] and "adwords" not in url
    assert params["redirect_uri"] == ["https://social.example.org/oauth/youtube/callback"]
    assert params["access_type"] == ["offline"] and params["prompt"] == ["consent"]
    assert params["client_id"] == ["yt-client"]

    account = callback(db, settings, "youtube", params["state"][0], "code", "browser", token_handler())
    assert account.platform == "youtube" and account.external_id == CHANNEL and account.validated_at
    assert Vault(settings).decrypt(account.credentials)["refresh_token"] == "1//new"
    assert ADAPTERS["youtube"](settings, db, None).connected()


def test_youtube_oauth_refuses_the_wrong_channel_or_a_short_lived_grant(db, settings):
    other = "UC" + "b" * 22
    settings = configured(settings, youtube_channel_id=other)

    def state():
        return parse_qs(urlparse(begin(db, settings, "youtube", "browser")).query)["state"][0]

    with pytest.raises(OAuthStateError, match="different channel"):
        callback(db, settings, "youtube", state(), "code", "browser", token_handler())
    with pytest.raises(OAuthStateError, match="no YouTube channel"):
        callback(db, settings, "youtube", state(), "code", "browser", token_handler(channel=""))
    with pytest.raises(ValueError, match="refresh token"):
        callback(db, settings, "youtube", state(), "code", "browser", token_handler(refresh_token=""))
    with pytest.raises(ValueError, match="scopes were not granted"):
        callback(db, settings, "youtube", state(), "code", "browser",
                 token_handler(scope="https://www.googleapis.com/auth/youtube.readonly"))
    db.rollback()
    account = db.get(Account, "youtube")
    db.refresh(account)
    assert not account.credentials and not account.validated_at and not account.external_id

    callback(db, settings, "youtube", state(), "code", "browser", token_handler(channel=other))
    assert db.get(Account, "youtube").external_id == other


def test_hourly_youtube_tokens_are_not_an_expiring_authorization(db, settings):
    settings = configured(settings)
    account = connect(db, settings)
    account.expires_at = now() + timedelta(minutes=50)
    db.commit()
    refresh_all(db, settings)
    assert not db.scalar(select(Alert).where(Alert.kind == "auth_expiry"))
    # A consent screen left in Testing gives refresh tokens that end after a week; that is worth an alert.
    account.refresh_expires_at = now() + timedelta(days=3)
    db.commit()
    refresh_all(db, settings)
    assert db.scalar(select(Alert).where(Alert.kind == "auth_expiry")).message.startswith("youtube:")


def test_youtube_availability_reads_the_video_list():
    post = SimpleNamespace(platform="youtube", remote_id=VIDEO)

    def lookup(items):
        return _lookup(SimpleNamespace(get_status=lambda remote: {"items": items}), post, [])

    public = {"id": VIDEO, "status": {"uploadStatus": "processed", "privacyStatus": "public"}}
    assert lookup([public]).state == "available"
    # A removed video comes back as an empty list, and a private one is no longer a public post.
    assert lookup([]).state == "unavailable"
    assert lookup([public | {"status": {"uploadStatus": "processed", "privacyStatus": "private"}}]).state == "unavailable"
    assert lookup([public | {"status": {"uploadStatus": "rejected", "privacyStatus": "public"}}]).state == "unavailable"
    assert _lookup(SimpleNamespace(get_status=lambda remote: {}), post, []).state == "unknown"


def test_youtube_metrics_are_views_likes_and_comments(db, settings, video_bytes):
    settings = configured(settings)
    post = claimed(db, settings, video_bytes)
    connect(db, settings)
    post.dry_run, post.remote_id = False, VIDEO
    db.commit()
    counts = {"viewCount": "120", "likeCount": "7", "favoriteCount": "0", "commentCount": "2"}

    def handler(request):
        assert request.url.path == "/youtube/v3/videos" and request.url.params["part"] == "statistics"
        return httpx.Response(200, json={"items": [{"id": VIDEO, "statistics": counts}] if counts else []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    metrics = fetch(db, settings, post, client)
    assert metrics == {"views": 120, "likeCount": 7, "commentCount": 2} and reach(metrics) == (120, 9)
    # A channel that hides likes leaves the count out.
    del counts["likeCount"]
    assert reach(fetch(db, settings, post, client)) == (120, 2)
    counts.clear()
    assert fetch(db, settings, post, client)["unavailable"]


def test_an_idea_can_ask_for_a_landscape_youtube_video(settings):
    assert requested_shapes("A 15-second reel, 9:16 for Instagram and 16:9 for YouTube") == {
        "instagram": "vertical", "youtube": "landscape",
    }
    assert "YouTube" in shape_note({"youtube": "landscape"})
    platform_profiles = profiles(settings)
    campaign = ["linkedin", "instagram", "tiktok", "youtube"]
    # Joining a short vertical campaign doesn't turn its shared video landscape.
    assert render_platform(campaign, platform_profiles, video=True) == "instagram"
    assert render_platform(campaign[:3], platform_profiles, video=True) == "instagram"
    # A longer film for the channel asks for 16:9.
    shapes = requested_shapes("A 16:9 landscape film of one completed installation")
    assert shapes == {"": "landscape"}


def test_ad_from_a_youtube_post_is_a_console_ad(db, settings, video_bytes):
    post = video_post(db, settings, video_bytes)
    line = line_for(db, "youtube", "1234567890", "42")
    # A video on the channel is not boosted in place: YouTube Ads take a reviewed ad draft.
    with pytest.raises(ValueError, match="Create an ad from this post first"):
        creative.propose(db, line, post, "tester")
    db.rollback()
    ad = creative.from_studio_post(db, post, "tester", "youtube", settings=settings)
    assert ad.ad_only and ad.platform == "youtube" and ad.id != post.id
    assert ad.style_tags["source_post_id"] == post.id and ad.style_tags["source_platform"] == "youtube"
    generate(db, settings, ad)
    run_gate(db, settings, ad)
    assert ad.status == "awaiting_review", ad.error
    # The ad follows the 90-character ad format and has no video title to check.
    checks = {c.name: c for c in db.scalars(select(CheckResult).where(CheckResult.post_id == ad.id))}
    assert checks["length"].details["limit"] == 90 and "title" not in checks
    assert "console_ad_format" in checks
    db.refresh(post)
    assert not post.ad_only and post.status == "generated"


def test_ad_only_media_is_not_generated_for_youtube_ads(db, settings):
    facts = load_facts(db, settings.facts_path)
    brief = {"campaign": "Film", "prompt": "A terrace at dusk", "operation": "video", "platforms": ["youtube"],
             "facts_id": facts.id, "rights": "public"}
    assert CreativeBrief(**brief).platforms == ["youtube"]
    # As before YouTube was a place to post: its ads are made from a post, not from an ad-only brief.
    with pytest.raises(ValidationError, match="YouTube Ads are made from a post with Create ad"):
        CreativeBrief(**brief, ad_only=True)
    assert CreativeBrief(**brief | {"platforms": ["instagram"]}, ad_only=True).ad_only


def test_library_video_becomes_a_youtube_post(db, settings, house_logo):
    raw = ingest(db, settings, seed_media(duration=6)[1], "raw.mp4", rights="Company owned", tags={"product": "demo"})
    facts = load_facts(db, settings.facts_path)
    db.commit()
    values = {"platform": "youtube", "campaign": "Library", "asset_ids": [raw.id], "facts_id": facts.id,
              "product": "demo", "kind": "promotional"}
    post = compose_post(db, settings, values)
    # The channel's video gets sound and the logo ending in a linked copy, like every other platform's.
    assert post.platform == "youtube" and not post.ad_only and post.asset_ids != [raw.id]
    finished = db.get(Asset, post.asset_ids[0])
    assert finished.tags["end_card"] and finished.media["audio_codecs"]
    # A YouTube ad placed through Google Ads keeps the media as it is, like the other console ads.
    ad = compose_post(db, settings, values | {"ad_only": True})
    assert ad.ad_only and ad.platform == "youtube" and ad.asset_ids == [raw.id]


def test_youtube_shows_as_an_account_and_once_as_an_ad_destination(db, settings, video_bytes):
    post = video_post(db, settings, video_bytes)
    with TestClient(create_app(settings)) as browser:
        connections = browser.get("/admin/connections").text
        assert "Connect YouTube" in connections and "Youtube" not in connections
        page = browser.get(f"/posts/{post.id}").text
        assert page.count('<option value="youtube">') == 1 and "YouTube Ads" in page
        assert "first paragraph as the video's title" in page
        # Campaigns and new ideas offer it by name, with the note that it takes video only.
        studio = browser.get("/admin/media-studio").text
        assert 'name="platforms" value="youtube"' in studio and "TikTok and YouTube take video only" in studio
        assert 'name="platforms" value="youtube"' in browser.get("/admin/create").text
        # The advertising line keeps the advertiser's name.
        line_for(db, "youtube", "1234567890", "42")
        ads = browser.get("/admin/ads?tab=reporting").text
        assert '<option value="youtube">YouTube Ads</option>' in ads and ads.count('<option value="youtube">') == 1


def test_import_adds_a_listed_platform_to_a_saved_campaign_once_it_is_live(db, settings, tmp_path, house_logo):
    load_facts(db, Path("config/facts.tudelu-2026-11-17-builder-v2.yaml"))
    db.commit()
    entry = {"campaign": "Shade", "prompt": "Pergolas at dusk", "operation": "video", "product": "pergolas",
             "platforms": ["instagram"], "duration": 15, "rights": "public"}
    path = tmp_path / "campaigns.yaml"

    def run(platforms, **options):
        path.write_text(yaml.safe_dump({"campaigns": [entry | {"platforms": platforms}]}), encoding="utf-8")
        [result] = import_campaigns(db, settings, path, **options)["campaigns"]
        return result

    def saved():
        db.expire_all()
        return db.scalar(select(MediaCampaign).where(MediaCampaign.name == "Shade"))

    assert run(["instagram"])["status"] == "created"
    saved().enabled = True
    db.commit()
    # Without the option a saved campaign is left exactly as it is.
    assert run(["instagram", "youtube"]) == {"campaign": "Shade", "status": "exists"}
    # A platform that isn't live yet would make the campaign wait for it, so it is left out and reported.
    waiting = run(["instagram", "youtube"], add_platforms=True)
    assert waiting["status"] == "exists" and "youtube" in waiting["not_added"]
    assert saved().brief["platforms"] == ["instagram"]

    settings = configured(settings)
    connect(db, settings).live_enabled = True
    db.commit()
    added = run(["youtube", "instagram"], add_platforms=True)
    assert added["status"] == "updated" and added["added_platforms"] == ["youtube"]
    campaign = saved()
    assert campaign.brief["platforms"] == ["instagram", "youtube"] and campaign.enabled
    assert campaign.brief["prompt"] == "Pergolas at dusk" and campaign.brief["duration"] == 15
    # Nothing is ever removed, and a second run has nothing left to add.
    assert run(["youtube"], add_platforms=True) == {"campaign": "Shade", "status": "exists"}
    assert saved().brief["platforms"] == ["instagram", "youtube"]
