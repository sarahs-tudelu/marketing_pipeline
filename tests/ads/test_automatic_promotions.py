from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from social.ads.data import LineInput, policy, register, set_line_campaigns, set_line_targeting
from social.ads.models import AdAudit, AdCreative, PostPromotion, PromotionRule
from social.ads.optimization import experiments
from social.ads.platforms import PAID_ONLY
from social.ads.promotions import automatic, creative, linkedin, trafficking
from social.ads.providers import AdsAPI
from social.app import create_app
from social.config import PLATFORMS
from social.db import now, sessions
from social.facts import content_digest
from social.models import (
    Account,
    CheckResult,
    Control,
    Engagement,
    FactSheet,
    MediaCampaign,
    Post,
    PostAvailability,
    RequestRecord,
)
from social.publishing import gate, pipeline


@pytest.fixture
def setup(db, settings, post, assets, monkeypatch, connect_x_ads):
    settings.ai_mode, settings.auth_mode = "live", "basic"
    settings.post_promotions_enabled = True
    for key in ("meta_ads_token", "ads_linkedin_token", "ads_pinterest_token", "ads_tiktok_token"):
        setattr(settings, key, SecretStr("test"))
    settings.ads_tiktok_identity_id = "1234"
    policy(db).monthly_cents = 10000
    sheet = db.get(FactSheet, post.facts_id)
    sheet.document = sheet.document | {"demo_only": False, "canonical_urls": ["https://tudelu.com"]}
    post.dry_run, post.status = False, "published"
    post.caption, post.fact_ids = "A corner of our showroom.", ["company.name"]
    campaign = MediaCampaign(name="Different destination campaign", brief={})
    db.add(campaign)
    db.flush()
    monkeypatch.setattr(creative, "evaluate", lambda *args, **kwargs: ([], assets))
    monkeypatch.setattr(gate, "evaluate", lambda *args, **kwargs: ([], assets))
    db.get(Account, "facebook").external_id = "12"
    db.get(Account, "instagram").external_id = "13"
    db.get(Account, "linkedin").external_id = "urn:li:organization:14"

    def setup_line(platform, mode="original", selection="published", campaign_ids=()):
        if platform == "x":
            connect_x_ads()
        # By default the destination runs every Studio campaign.
        line = register(db, LineInput(campaign_ids=list(campaign_ids), platform=platform, account="10",
                        report_id="20", budget_id="20", daily_cents=200, currency="USD"), "admin")
        post.platform = platform
        post.remote_id = "urn:li:share:43" if platform == "linkedin" else "43"
        if platform == "tiktok":
            db.add(PostAvailability(post_id=post.id, public_ids=["43"], state="available"))
        rule = automatic.configure(db, settings, line, 200, selection, mode, "Try a question.", "admin")
        post.published_at = now()
        post.approved_digest = content_digest(post, assets)
        db.commit()
        return line, rule

    setup_line.other_campaign = campaign
    return setup_line


class Advertiser:
    def __init__(self, platform):
        self.platform, self.writes, self.daily = platform, [], 200
        self.creatives = []
        self.lose_response = False

    def budget(self, line, **kwargs):
        return self.daily

    def create_linkedin(self, path, body):
        assert body["intendedStatus"] == "ACTIVE"
        self.writes.append(body)
        return "urn:li:sponsoredCreative:" + str(len(self.writes))

    def request(self, method, path, *, params=None, form=None, body=None):
        if method == "POST":
            if path.endswith("/adcreatives"):
                self.creatives.append(form)
                return {"id": "66"}
            self.writes.append(form or body or params)
            if self.lose_response:
                raise OSError("connection interrupted")
            return {"facebook": {"id": "99"}, "instagram": {"id": "99"},
                    "x": {"data": [{"id": "99", "entity_status": "ACTIVE"}]},
                    "pinterest": {"items": [{"data": {"id": "99"}}]}, "tiktok": {"ad_ids": ["99"]}}[self.platform]
        if params and params.get("fields") == "boost_eligibility_info":
            return {"boost_eligibility_info": {"eligible_for_boost": True}}
        if path.endswith("/ads"):
            return {"data": [dict(id="99", name=self.writes[0]["name"], account_id="10", adset_id="20",
                                  creative={"id": "66"}, status="ACTIVE", effective_status="PENDING_REVIEW")]}
        if self.platform == "x":
            return {"data": {"entity_status": "ACTIVE", "campaign_id": "20"}}
        if self.platform == "linkedin":
            return {"intendedStatus": "ACTIVE", "review": {"status": "PENDING"}}
        if self.platform == "tiktok":
            return {"list": [{"ad_id": "99", "operation_status": "ENABLE"}]}
        return {"status": "ACTIVE", "effective_status": "PENDING_REVIEW"}


def worker(db, settings, monkeypatch, api):
    monkeypatch.setattr(automatic, "AdsAPI", lambda *args: api)
    automatic.tick(sessions(db.get_bind()), settings)
    db.expire_all()
    return db.scalars(select(PostPromotion).order_by(PostPromotion.variant)).all()


@pytest.mark.parametrize("platform", [p for p in PLATFORMS if p not in PAID_ONLY])
def test_new_live_post_launches_on_its_own_platform_once(db, settings, post, setup, monkeypatch, platform):
    line, _ = setup(platform)
    api = Advertiser(platform)
    [job] = worker(db, settings, monkeypatch, api)
    assert (job.status, job.line_id, job.post_id, job.source_id) == ("launched", line.id, post.id, post.id), job.detail
    assert db.get(AdCreative, job.creative_id).status == "active"
    assert len(worker(db, settings, monkeypatch, api)) == len(api.writes) == 1
    payload = api.writes[0]
    if platform in {"instagram", "facebook"}:
        assert payload["status"] == "ACTIVE" and payload["adset_id"] == "20"
    elif platform == "pinterest":
        assert payload[0]["status"] == "ACTIVE" and payload[0]["pin_id"] == post.remote_id
    elif platform == "tiktok":
        assert payload["creatives"][0]["operation_status"] == "ENABLE"
    elif platform == "x":
        assert payload["tweet_ids"] == post.remote_id
    else:
        assert payload["content"]["reference"] == post.remote_id


def test_comparison_uses_own_ad_draft_and_reuses_published_media(db, settings, post, setup, monkeypatch):
    line, _ = setup("linkedin", "compare")
    source_caption = post.caption
    db.add(RequestRecord(post_id=post.id, step="publish", state="done", dry_run=False,
                         request={"json": {"content": {"media": {"id": "urn:li:image:asset"}}}}))
    db.commit()

    def caption(db, settings, paid, providers, *, previous_caption, revision_request):
        assert previous_caption == source_caption and "Try a question" in revision_request
        assert paid.ad_only and paid.asset_ids == post.asset_ids and paid.facts_id == post.facts_id
        return [{"kind": "claim", "text": "Tudelu.", "fact_ids": ["company.name"]}], "Planning your space? Explore Tudelu."

    monkeypatch.setattr(pipeline, "caption_proposal", caption)
    api = Advertiser("linkedin")
    optimized, original = worker(db, settings, monkeypatch, api)
    assert [optimized.status, original.status] == ["launched", "launched"], optimized.detail
    copy = db.get(Post, optimized.post_id)
    assert copy.caption != source_caption == post.caption and original.post_id == post.id
    assert copy.status == "approved" and copy.style_tags["source_post_id"] == post.id and not copy.human_approved_digest
    paid_payload = next(write["inlineContent"]["post"] for write in api.writes if "inlineContent" in write)
    assert paid_payload["commentary"].startswith(copy.caption) and paid_payload["distribution"]["feedDistribution"] == "NONE"
    assert paid_payload["content"]["media"]["id"] == "urn:li:image:asset"
    assert paid_payload["contentLandingPage"] in paid_payload["commentary"]
    assert paid_payload["contentCallToActionLabel"] == "LEARN_MORE"
    assert len(worker(db, settings, monkeypatch, api)) == len(api.writes) == 2


def test_an_existing_meta_budget_can_serve_both_source_platforms(db, settings, post, setup, monkeypatch):
    line, facebook = setup("facebook")
    with pytest.raises(ValueError, match="compatible"):
        automatic.configure(db, settings, line, 200, "all", "original", "", "admin", platform="x")
    instagram = automatic.configure(db, settings, line, 200, "all", "original", "", "admin", platform="instagram")
    post.platform = "instagram"
    db.commit()
    api = Advertiser("instagram")
    [job] = worker(db, settings, monkeypatch, api)
    assert facebook.line_id == instagram.line_id == job.line_id and job.status == "launched"
    assert api.creatives[0]["source_instagram_media_id"] == post.remote_id
    assert parse_qs(api.creatives[0]["url_tags"])["utm_source"] == ["facebook"]  # Registered CRM budget line.


def test_explicit_library_backfill_includes_older_unmeasured_posts(db, settings, post, setup, monkeypatch):
    line, _ = setup("linkedin")
    post.published_at = now() - timedelta(days=100)
    db.commit()
    api = Advertiser("linkedin")
    assert not worker(db, settings, monkeypatch, api)
    automatic.configure(db, settings, line, 200, "all", "original", "", "admin")
    db.commit()
    [job] = worker(db, settings, monkeypatch, api)
    assert job.status == "launched" and job.source_id == post.id
    automatic.configure(db, settings, line, 200, "all", "compare", "Use a new opening.", "admin")
    automatic.discover(db, settings)
    optimized, original = db.scalars(select(PostPromotion).order_by(PostPromotion.variant)).all()
    assert original.id == job.id and original.status == "launched" and optimized.status == "queued"


def test_measured_mode_and_manual_promotions(db, settings, post, setup):
    line, _ = setup("linkedin", selection="candidates")
    automatic.discover(db, settings)
    assert not db.scalar(select(PostPromotion))
    post.published_at, post.caption = now() - timedelta(days=4), "Explore the showroom."
    measurement = Engagement(post_id=post.id, simulated=True, metrics={"views": 42, "likeCount": 4})
    db.add(measurement)
    automatic.discover(db, settings)
    assert not db.scalar(select(PostPromotion))
    measurement.simulated = False
    manual = AdCreative(post_id=post.id, line_id=line.id, evidence={}, status="created_paused", remote_id="432")
    db.add(manual)
    automatic.discover(db, settings)
    assert not db.scalar(select(PostPromotion))
    db.delete(manual)
    automatic.discover(db, settings)
    assert db.scalar(select(PostPromotion)).source_id == post.id


def test_linkedin_routes_images_and_videos_to_their_own_campaign(db, settings, post, setup):
    from social.storage import ingest
    from tests.studio.test_video_rules import HOUSE_TAGS, house_video

    primary, _ = setup("linkedin")
    image = register(db, LineInput(platform="linkedin", account=primary.account, report_id="21", budget_id="21",
                                  daily_cents=300, currency="USD"), "admin")
    automatic.configure(db, settings, primary, 200, "all", "original", "", "admin",
                        image_destination=image.id + "/300")
    asset = ingest(db, settings, house_video(), "other.mp4", rights="public", tags=HOUSE_TAGS)
    video = pipeline.draft(db, "linkedin", post.campaign, [asset.id], post.facts_id, post.product)
    video.status, video.remote_id, video.published_at, video.dry_run = "published", "urn:li:share:200", now(), False
    video.caption, video.fact_ids = post.caption, post.fact_ids
    automatic.discover(db, settings)
    jobs = {j.source_id: j for j in db.scalars(select(PostPromotion))}
    assert jobs[post.id].line_id == image.id and jobs[video.id].line_id == primary.id
    automatic.authorize(db, settings, jobs[post.id], image)
    image.daily_cents += 1
    db.flush()
    with pytest.raises(ValueError, match="budget changed"):
        automatic.authorize(db, settings, jobs[post.id], image)


@pytest.mark.parametrize("cause", ["deleted", "unavailable", "previously deleted"])
def test_withdrawn_sources_leave_queue_and_keep_history(db, settings, post, setup, cause):
    from social.ads.promotions.promotion_content import promotion_queue
    from social.publishing import availability
    from social.publishing.lifecycle import transition

    line, rule = setup("linkedin", mode="compare", selection="all")
    automatic.discover(db, settings)
    jobs = db.scalars(select(PostPromotion).order_by(PostPromotion.variant)).all()
    jobs[0].status = "held"
    row = AdCreative(post_id=post.id, line_id=line.id, status="uncertain", evidence={"automatic_promotion": jobs[1].id})
    db.add(row)
    db.flush()
    jobs[1].creative_id = row.id
    if cause == "deleted":
        transition(db, post, "deleted", "Confirmed deletion", "tester")
    elif cause == "unavailable":
        availability.record(db, settings, post, availability.unknown("Token expired"), "tester")
        assert promotion_queue(db)["pending"] == 2
        availability.record(db, settings, post, availability.unavailable(), "tester")
    else:
        post.status = "deleted"
        rule.enabled = False
        automatic.discover(db, settings)
    assert promotion_queue(db)["pending"] == 0
    assert all(j.status == "cancelled" for j in jobs)
    assert row.status == "uncertain" and jobs[1].creative_id == row.id
    with pytest.raises(ValueError, match="Only a held promotion"):
        automatic.retry(db, jobs[0], "tester")


@pytest.mark.parametrize("block", ["disabled", "stopped", "budget", "removed", "changed", "campaigns"])
def test_pending_job_respects_current_content_and_authorization(db, settings, post, assets, setup, monkeypatch, block):
    line, rule = setup("linkedin")
    automatic.discover(db, settings)
    db.commit()
    api = Advertiser("linkedin")
    if block == "disabled":
        automatic.disable(db, rule, "admin")
    elif block == "stopped":
        db.get(Control, 1).killed = True
    elif block == "removed":
        assets[0].removed_at = now()
    elif block == "changed":
        post.caption += " Updated."
    elif block == "campaigns":
        set_line_campaigns(db, line.id, [setup.other_campaign.id], "admin")
    else:
        api.daily = 201
    db.commit()
    [job] = worker(db, settings, monkeypatch, api)
    assert job.detail and job.status != "launched" and not api.writes
    if block == "disabled":
        assert job.status == "cancelled"
    if block == "stopped":
        assert job.attempts == 0
    if block == "campaigns":
        assert job.status == "held" and "no longer runs" in job.detail


def test_destination_promotes_only_the_campaigns_its_line_runs(db, settings, post, setup):
    line, _ = setup("linkedin", campaign_ids=[setup.other_campaign.id])
    automatic.discover(db, settings)
    assert not db.scalar(select(PostPromotion))
    own = MediaCampaign(name=post.campaign, brief={})
    db.add(own)
    db.flush()
    set_line_campaigns(db, line.id, [setup.other_campaign.id, own.id], "admin")
    automatic.discover(db, settings)
    assert db.scalar(select(PostPromotion)).source_id == post.id


def test_worker_recovers_lost_meta_response_without_buying_another_ad(db, settings, setup, monkeypatch):
    setup("facebook")
    api = Advertiser("facebook")
    api.lose_response = True
    [job] = worker(db, settings, monkeypatch, api)
    assert db.get(AdCreative, job.creative_id).status == "uncertain" and len(api.writes) == 1
    job.next_attempt = now()
    db.commit()
    [job] = worker(db, settings, monkeypatch, api)
    assert job.status == "launched" and job.detail == "PENDING_REVIEW" and len(api.writes) == 1


def test_meta_budget_change_during_preparation_blocks_launch_and_can_resume(db, settings, setup, monkeypatch):
    setup("facebook")
    api = Advertiser("facebook")
    budgets = iter([200, 250])
    monkeypatch.setattr(api, "budget", lambda *args, **kwargs: next(budgets, 200))
    [job] = worker(db, settings, monkeypatch, api)
    row = db.get(AdCreative, job.creative_id)
    assert not api.writes and row.status == "reviewed" and row.evidence["meta_creative_id"] == "66"
    job.next_attempt = now()
    db.commit()
    [job] = worker(db, settings, monkeypatch, api)
    assert job.status == "launched" and len(api.writes) == 1


def test_automatic_launch_requires_current_native_destination(db, settings, setup):
    line, _ = setup("facebook")

    def graph(req):
        data = {"currency": "USD"} if req.url.path.endswith("act_10") else {
            "account_id": "10", "status": "ARCHIVED", "daily_budget": "200",
        }
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(graph)) as client:
        api = AdsAPI(db, settings, line, client)
        assert api.budget(line, include_paused=True) == 200
        assert api.budget(line, require_active=True) == 0


@pytest.mark.parametrize(("status", "amount", "expected"), [
    ("DRAFT", "2.00", "LinkedIn ad set 20 is DRAFT"),
    ("PAUSED", "2.00", "LinkedIn ad set 20 is PAUSED"),
    ("ACTIVE", "5.00", "Studio has $2.00/day and the destination has $5.00/day available"),
])
def test_linkedin_promotion_explains_why_delivery_stopped(db, settings, setup, monkeypatch, status, amount, expected):
    line, _ = setup("linkedin")
    requests = []

    def linkedin(req):
        requests.append((req.method, req.url.path))
        data = {"currency": "USD"} if req.url.path.endswith("/adAccounts/10") else {
            "status": status, "dailyBudget": {"currencyCode": "USD", "amount": amount},
        }
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(linkedin)) as client:
        [job] = worker(db, settings, monkeypatch, AdsAPI(db, settings, line, client))

    assert expected in job.detail
    assert job.status != "launched" and line.daily_cents == 200
    assert requests == [("GET", "/rest/adAccounts/10"), ("GET", "/rest/adAccounts/10/adCampaigns/20")]


@pytest.mark.parametrize(("ad_format", "response", "expected", "writes"), [
    ("SINGLE_VIDEO", 201, "Single image ad set", 0),
    ("STANDARD_UPDATE", 403, "LinkedIn rejected the ad (HTTP 403)", 1),
    ("STANDARD_UPDATE", 422, "LinkedIn rejected the ad (HTTP 422)", 1),
])
def test_linkedin_holds_a_known_placement_failure(db, settings, setup, monkeypatch, ad_format, response, expected, writes):
    line, _ = setup("linkedin")
    requests = []

    def advertiser(req):
        requests.append(req.method)
        if req.url.path.endswith("/10"):
            return httpx.Response(200, json={"currency": "USD"})
        if req.url.path.endswith("/20"):
            return httpx.Response(200, json={"status": "ACTIVE", "format": ad_format,
                                             "dailyBudget": {"currencyCode": "USD", "amount": "2"}})
        return httpx.Response(response)

    with httpx.Client(transport=httpx.MockTransport(advertiser)) as client:
        [job] = worker(db, settings, monkeypatch, AdsAPI(db, settings, line, client))
    assert job.status == "held" and expected in job.detail and requests.count("POST") == writes
    assert db.get(AdCreative, job.creative_id).status == "reviewed"


@pytest.mark.parametrize("found", [True, False])
def test_linkedin_lost_response_before_changing_destination(db, settings, post, setup, monkeypatch, found):
    line, _ = setup("linkedin", "optimize")
    db.add(RequestRecord(post_id=post.id, step="publish", state="done", dry_run=False,
                         request={"json": {"content": {"media": {"id": "urn:li:image:asset"}}}}))
    db.commit()
    monkeypatch.setattr(pipeline, "caption_proposal", lambda *args, **kwargs: (
        [{"kind": "claim", "text": "Tudelu.", "fact_ids": ["company.name"]}], "Planning your space? Explore Tudelu."))
    writes, searches = [], []

    def advertiser(req):
        if req.method == "POST":
            writes.append(req)
            return httpx.Response(503)
        if req.url.path.endswith("/10"):
            return httpx.Response(200, json={"currency": "USD"})
        if "/adCampaigns/" in req.url.path:
            return httpx.Response(200, json={"status": "ACTIVE", "format": "STANDARD_UPDATE",
                                             "dailyBudget": {"currencyCode": "USD", "amount": "2"}})
        if req.url.path.endswith("/creatives"):
            assert req.headers["X-RestLi-Method"] == "FINDER"
            assert req.url.params["campaigns"] == "List(urn:li:sponsoredCampaign:20)"
            searches.append(req)
            if not req.url.params.get("pageToken"):
                return httpx.Response(200, json={"elements": [], "metadata": {"nextPageToken": "a+/b"}})
            assert req.url.params["pageToken"] == "a+/b"
            item = {"name": job.creative_id if found else "someone else's ad", "id": "urn:li:sponsoredCreative:42",
                    "account": "urn:li:sponsoredAccount:10", "campaign": "urn:li:sponsoredCampaign:20"}
            return httpx.Response(200, json={"elements": [item], "metadata": {}})
        assert req.url.path.endswith("urn:li:sponsoredCreative:42")
        return httpx.Response(200, json={"intendedStatus": "ACTIVE", "review": {"status": "PENDING"}})

    with httpx.Client(transport=httpx.MockTransport(advertiser)) as client:
        api = AdsAPI(db, settings, line, client)
        [job] = worker(db, settings, monkeypatch, api)
        approved_draft = job.post_id
        old_row = db.get(AdCreative, job.creative_id)
        assert old_row.status == "uncertain" and not old_row.remote_id
        if found:
            job.status = "held"  # Some legacy submissions already exhausted their readback retries.
        new = register(db, LineInput(platform="linkedin", account="10", report_id="21", budget_id="21",
                                     daily_cents=200, currency="USD"), "admin")
        rule = automatic.configure(db, settings, new, 200, "published", "optimize", "Try a question.", "admin")
        db.commit()
        with pytest.raises(ValueError, match="Confirm in Campaign Manager"):
            automatic.move_linkedin(db, settings, job, rule.revision, False, "admin", client)
        if found:
            with pytest.raises(ValueError, match="already has ad"):
                automatic.move_linkedin(db, settings, job, rule.revision, True, "admin", client)
            automatic.retry(db, job, "admin")
            db.commit()
            [job] = worker(db, settings, monkeypatch, api)
            assert job.status == "launched" and job.line_id == line.id and old_row.remote_id.endswith(":42")
        else:
            settings.admin_username, settings.admin_password = "operator", SecretStr("test-password")
            db.rollback()
            with TestClient(create_app(settings)) as studio:
                studio.auth = ("operator", "test-password")
                page = studio.get("/admin/ads?tab=pending")
                assert "Move to LinkedIn ad set 21" in page.text and old_row.id in page.text
                page = studio.post("/forms/ads/move_linkedin_promotion", data={
                    "tab": "pending", "csrf": studio.get("/api/session").json()["csrf"],
                    "id": job.id, "revision": rule.revision, "checked_absent": "yes",
                })
                assert "Queued for the selected LinkedIn ad set" in page.text
            db.expire_all()
            assert job.status == "queued" and job.line_id == new.id and not job.creative_id
            assert old_row.status == "superseded"
            [job] = worker(db, settings, monkeypatch, Advertiser("linkedin"))
            assert job.status == "launched" and job.creative_id != old_row.id and job.post_id == approved_draft
        assert len(writes) == 1 and len(searches) >= 2


def test_linkedin_paid_captions_require_page_write_grant(db, settings, setup):
    setup("linkedin")
    settings.ads_linkedin_token = SecretStr("")
    payload = {"access_token": "paid", "expires_in": 86400, "scope": "r_ads rw_ads r_ads_reporting"}
    linkedin.save_authorization(db, settings, payload)
    with pytest.raises(linkedin.LinkedInPlacementError, match="Authorize sponsored posts"):
        linkedin.check_sponsored_scope(db, settings)
    linkedin.save_authorization(db, settings, payload | {"scope": payload["scope"] + ",w_organization_social"})
    linkedin.check_sponsored_scope(db, settings)


def test_held_rewrite_leaves_organic_source_and_budget_intact(db, settings, post, setup, monkeypatch):
    setup("facebook", "optimize")
    caption = post.caption
    monkeypatch.setattr(pipeline, "caption_proposal", lambda *args, **kwargs: ([], caption))
    api = Advertiser("facebook")
    [job] = worker(db, settings, monkeypatch, api)
    paid = db.get(Post, job.post_id)
    assert paid.id != post.id and post.status == "published" and post.caption == caption
    assert job.status == paid.status == "held" and job.attempts == 1 and not api.writes
    settings.admin_username, settings.admin_password = "operator", SecretStr("test-password")
    with TestClient(create_app(settings)) as client:
        client.auth = ("operator", "test-password")
        review_url = f"/posts/{paid.id}?source=media-queue"
        queue = client.get("/admin/ads?tab=pending").text
        assert f'href="{review_url}">Needs a correction</a>' in queue
        assert f'action="/forms/posts/{paid.id}/rewrite?source=media-queue"' in client.get(review_url).text


def test_a_paid_review_hold_says_why_in_the_queue_and_on_the_post(db, settings, post, assets, setup, monkeypatch):
    setup("facebook")
    similar = CheckResult(post_id=post.id, run_id="paid", name="duplicates", passed=False,
                          details={"maximum": 0.97, "cross_platform_identical": False})
    monkeypatch.setattr(creative, "evaluate", lambda *args, **kwargs: ([similar], assets))
    api = Advertiser("facebook")
    [job] = worker(db, settings, monkeypatch, api)
    assert job.status == "held" and not api.writes
    assert job.detail == ("The paid-use review held this ad. The caption is too similar to another recent post. "
                          "97% similar to a recent post.")
    held = job.detail
    settings.admin_username, settings.admin_password = "operator", SecretStr("test-password")
    with TestClient(create_app(settings)) as client:
        client.auth = ("operator", "test-password")
        assert held in client.get("/admin/ads?tab=pending").text
        page = client.get(f"/posts/{post.id}").text
        assert "Why the paid review held this ad" in page and "97% similar to a recent post." in page
        assert "Recheck after correction</a> in the promotion queue" in page
        # Rechecking queues the ad again: the old reason gives way to what happens next.
        page = client.post("/forms/ads/retry_post_promotion", data={
            "tab": "pending", "csrf": client.get("/api/session").json()["csrf"], "id": job.id}).text
        assert "Queued for a recheck." in page and automatic.RECHECK in page and held not in page
        db.expire_all()
        assert (job.status, job.attempts, job.detail) == ("queued", 0, automatic.RECHECK)
        retry = db.scalar(select(AdAudit).where(AdAudit.action == "post_promotion_retry"))
        assert retry.details == {"previous_detail": held}
        monkeypatch.setattr(creative, "evaluate", lambda *args, **kwargs: ([], assets))
        [job] = worker(db, settings, monkeypatch, api)
        assert job.status == "launched" and len(api.writes) == 1, job.detail
        assert "Why the paid review held this ad" not in client.get(f"/posts/{post.id}").text


def test_an_unexpected_error_says_what_stopped_the_promotion(db, settings, post, setup, monkeypatch):
    setup("facebook")

    def broken(*args, **kwargs):
        raise KeyError("digest")

    monkeypatch.setattr(creative, "review", broken)
    for _ in range(5):
        [job] = worker(db, settings, monkeypatch, Advertiser("facebook"))
        job.next_attempt = now()
        db.commit()
    assert job.status == "held" and job.detail.startswith("An unexpected error stopped the promotion (KeyError).")


def test_paid_caption_is_written_for_the_audience_its_line_targets(db, settings, post, setup, monkeypatch):
    line, _ = setup("linkedin", "optimize")
    db.add(RequestRecord(post_id=post.id, step="publish", state="done", dry_run=False,
                         request={"json": {"content": {"media": {"id": "urn:li:image:asset"}}}}))
    set_line_targeting(db, line.id, "trade", "Dallas", "admin")
    db.commit()
    seen = []

    def caption(db, settings, paid, providers, *, previous_caption, revision_request):
        seen.append((experiments.copy_style(db, paid), revision_request))
        return [{"kind": "claim", "text": "Tudelu.", "fact_ids": ["company.name"]}], "Specifying an entrance? Explore Tudelu."

    monkeypatch.setattr(pipeline, "caption_proposal", caption)
    [job] = worker(db, settings, monkeypatch, Advertiser("linkedin"))
    assert job.status == "launched", job.detail
    [(approach, request)] = seen
    assert (approach["audience"], approach["emphasis"]) == ("trade", "manufacturing")
    assert "architects, interior designers" in request and request.endswith("Try a question.")
    paid = db.get(Post, job.post_id)
    assert (paid.style_tags["audience"], paid.style_tags["emphasis"]) == ("trade", "manufacturing")
    assert post.caption == "A corner of our showroom." and "audience" not in (post.style_tags or {})
    # An ad that has launched keeps its wording when the line is relabelled.
    set_line_targeting(db, line.id, "business", "Dallas", "admin")
    db.commit()
    assert job.post_id == paid.id and db.get(AdCreative, job.creative_id).status == "active"


def test_relabelling_a_line_rewrites_the_paid_caption_still_waiting(db, settings, post, setup, monkeypatch):
    line, _ = setup("facebook", "optimize")
    organic, seen = post.caption, []

    def caption(db, settings, paid, providers, *, previous_caption, revision_request):
        seen.append(experiments.copy_style(db, paid))
        return [], organic  # Held: the paid caption repeats the published one.

    monkeypatch.setattr(pipeline, "caption_proposal", caption)
    api = Advertiser("facebook")
    [job] = worker(db, settings, monkeypatch, api)
    first = job.post_id
    assert job.status == "held" and (seen[0]["audience"], seen[0]["emphasis"]) == ("general", "balanced")
    set_line_targeting(db, line.id, "homeowners", "", "admin")
    db.commit()
    assert job.post_id is None
    automatic.retry(db, job, "admin")
    db.commit()
    [job] = worker(db, settings, monkeypatch, api)
    assert job.post_id != first and not api.writes
    assert (seen[1]["audience"], seen[1]["emphasis"]) == ("homeowners", "home improvement")


def test_tiktok_rewrite_uploads_reviewed_video_and_uses_ads_only_identity(db, settings, post, assets, setup):
    line, _ = setup("tiktok", "optimize")
    assets[0].media = assets[0].media | {"mime": "video/mp4"}
    settings.media_base_url = "https://media.example.org/media"
    calls = []

    class API:
        def request(self, method, path, *, multipart):
            calls.append((path, multipart))
            return [{"video_id": "video-123"}]

    media = trafficking.promotion_media(db, settings, API(), line, post, assets[0])
    assert calls[0][0] == "/file/video/ad/upload/" and calls[0][1]["advertiser_id"] == line.account
    assert calls[0][1]["video_url"].startswith(settings.media_base_url)
    post.style_tags = {"automatic_promotion": "job"}
    payload = trafficking.dark_payload(db, settings, API(), post, line, post, media_id=media)
    assert payload["video_id"] == media and payload["dark_post_status"] == "ON" and payload["identity_type"] == "TT_USER"


def test_missing_rule_and_private_posts_never_queue(db, settings, post, setup):
    setup("linkedin")
    for field in ("dry_run", "ad_only", "simulation_only"):
        setattr(post, field, True)
        automatic.discover(db, settings)
        assert not db.scalar(select(PostPromotion))
        setattr(post, field, False)
    post.platform = "x"
    automatic.discover(db, settings)
    assert not db.scalar(select(PostPromotion))


def test_configuration_from_studio_and_flag_scope(db, settings, setup):
    line, rule = setup("linkedin")
    automatic.disable(db, rule, "admin")
    db.commit()
    settings.admin_username, settings.admin_password = "operator", SecretStr("test-password")
    with TestClient(create_app(settings)) as client:
        client.auth = ("operator", "test-password")
        fields = dict(tab="creative", destination=f"linkedin/{line.id}/200", selection="published", caption_mode="compare")
        assert client.post("/forms/ads/promotion_rule", data=fields).status_code == 403
        fields["csrf"] = client.get("/api/session").json()["csrf"]
        page = client.post("/forms/ads/promotion_rule", data=fields)
        assert page.status_code == 200 and "Automatic promotion enabled for linkedin" in page.text
        db.refresh(rule)
        assert rule.enabled and rule.caption_mode == "compare"
        client.post("/forms/ads/disable_promotion_rule", data=fields | {"id": "linkedin"})
        db.refresh(rule)
        assert not rule.enabled
        settings.post_promotions_enabled, settings.meta_promotions_enabled = False, True
        page = client.post("/forms/ads/promotion_rule", data=fields)
        assert "Enable POST_PROMOTIONS_ENABLED" in page.text and not db.get(PromotionRule, "linkedin").enabled
