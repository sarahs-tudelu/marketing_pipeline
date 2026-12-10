import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from social.ads import crm
from social.ads.data import LineInput, delete_line, register
from social.ads.models import AdCreative, AdLine, PromotionRule
from social.ads.promotions import automatic
from social.ads.providers import AdsAPI
from social.app import create_app
from social.db import now
from tests.ads.test_native_promotions import launch, tick  # noqa: F401


def test_campaign_id_held_across_views_and_unsent_ad_can_move(db, settings, launch, monkeypatch):  # noqa: F811
    provider = launch("reddit")
    rule = db.get(PromotionRule, "reddit")
    # A pre-existing line used the campaign ID in both ad group fields.
    provider.line.report_id = provider.line.budget_id = "13"
    rule.destination_options = rule.destination_options | {"group_id": "13"}
    db.commit()

    def handle(request):
        path = request.url.path
        if path.endswith("/ad_groups/13"):
            return httpx.Response(404, json={"error": {"message": "Ad group not found."}})
        if path.endswith("/campaigns/13"):
            return httpx.Response(200, json={"data": {"id": "13", "ad_account_id": "a2_test", "is_max": True}})
        if path.endswith("/campaigns/14"):
            return httpx.Response(200, json={"data": {"id": "14", "ad_account_id": "a2_test",
                                                      "configured_status": "ACTIVE", "is_max": False,
                                                      "is_campaign_budget_optimization": True,
                                                      "goal_type": "DAILY_SPEND", "goal_value": 5_000_000}})
        response = provider.handle(request)
        if path.endswith("/ad_groups/42"):
            return httpx.Response(200, json={"data": response.json()["data"] | {"campaign_id": "14", "goal_value": None}})
        return response

    monkeypatch.setattr(crm, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle)))
    [job] = tick(db, settings)
    old = db.get(AdCreative, job.creative_id)
    assert job.status == "held" and old.status == "reviewed" and "13 identifies a Reddit Max campaign" in job.detail
    assert provider.uploads == 0 and not provider.writes
    with TestClient(create_app(settings), base_url="https://studio.example.test") as studio:
        studio.auth = ("tester", "test-password")
        csrf = studio.get("/api/session").json()["csrf"]
        for path in ("/admin/ads?tab=pending", "/admin/ads?tab=creative", "/admin/ads?tab=automatic",
                     f"/admin/ads?tab=campaigns&line={old.line_id}", "/admin/posts", "/", f"/posts/{job.post_id}"):
            page = studio.get(path)
            assert page.status_code == 200
            assert "Needs a correction" in page.text and job.detail in page.text, path
        payload = {"csrf": csrf, "tab": "automatic", "destination": f"reddit/{old.line_id}/500",
                   "caption_mode": "optimize", "selection": "all", "profile_id": "TestBrand"}
        assert job.detail in studio.post("/forms/ads/promotion_rule", data=payload).text
        assert job.detail in studio.post("/forms/ads/line", data={
            "csrf": csrf, "tab": "lines", "platform": "reddit", "account": "a2_test", "report_id": "13",
            "budget_id": "13", "currency": "USD", "daily_cents": "500", "all_campaigns": "on",
        }).text
        db.expire_all()
        assert rule.revision == 1 and len(db.scalars(select(AdLine)).all()) == 1

        delete_line(db, old.line_id, "tester")
        line = register(db, LineInput(platform="reddit", account="a2_test", report_id="42", budget_id="42",
                                      daily_cents=500, currency="USD"), "tester")
        db.commit()
        assert job.status == "cancelled" and not rule.enabled
        payload["destination"] = f"reddit/{line.id}/500"
        assert "Automatic promotion enabled" in studio.post("/forms/ads/promotion_rule", data=payload).text
        db.expire_all()
        assert "Move unsent promotion to Reddit ad group 42" in studio.get("/admin/ads?tab=pending").text
        for checkpoint in ({"media_in_progress": "reddit_post_job"}, {"prepared_media": {"reddit_post_job": "80"}}):
            old.evidence = old.evidence | checkpoint
            db.flush()
            with pytest.raises(ValueError, match="Only an unsent promotion"):
                automatic.move_reddit(db, settings, job, rule.revision, "tester")
            db.rollback()
        assert "Queued for the corrected Reddit ad group" in studio.post("/forms/ads/move_reddit_promotion", data={
            "csrf": csrf, "tab": "pending", "id": job.id, "revision": rule.revision,
        }).text
    [job] = tick(db, settings)
    assert job.line_id == line.id and old.status == "superseded"
    assert job.post_id == old.post_id and provider.uploads == 1
    job.next_attempt = now()
    db.commit()
    [job] = tick(db, settings)
    assert job.status == "launched" and len(provider.writes) == 1
    assert provider.writes[0]["data"]["ad_group_id"] == "42"


@pytest.mark.parametrize(("campaign_fields", "expected"), [
    ({"goal_value": 9_000_000}, "Reddit campaign budget is $9.00/day"),
    ({"goal_value": None}, "no daily spend goal on this campaign"),
    ({"goal_type": "LIFETIME_SPEND"}, "no daily spend goal on this campaign"),
    ({"configured_status": "PAUSED"}, "Activate the Reddit campaign and ad group"),
    ({"is_max": True}, "Max uses a shared creative template"),
    ({"use_catalog": True}, "campaign uses a product catalog"),
])
def test_reddit_rechecks_campaign_budget_before_submitting_media(
    db, settings, launch, monkeypatch, campaign_fields, expected,  # noqa: F811
):
    provider = launch("reddit")

    def handle(request):
        assert request.method == "GET"
        response = provider.handle(request)
        if request.url.path.endswith("/campaigns/13"):
            # Even a matching daily goal left on the group cannot override a campaign-level budget.
            campaign = response.json()["data"] | {"is_campaign_budget_optimization": True,
                                                  "goal_type": "DAILY_SPEND", "goal_value": 5_000_000}
            return httpx.Response(200, json={"data": campaign | campaign_fields})
        return response

    monkeypatch.setattr(crm, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle)))
    [job] = tick(db, settings)
    assert job.status == "held" and expected in job.detail
    assert not provider.uploads and not provider.writes


def test_reddit_line_reads_shared_budget_and_pauses_only_its_group(db, settings, launch):  # noqa: F811
    provider = launch("reddit")
    pauses = []

    def handle(request):
        if request.method == "PATCH":
            assert request.url.path.endswith("/ad_groups/42")
            assert json.loads(request.content) == {"data": {"configured_status": "PAUSED"}}
            pauses.append(request.url.path)
            return httpx.Response(200, json={"data": {}})
        assert request.method == "GET"
        response = provider.handle(request)
        data = response.json()["data"]
        if request.url.path.endswith("/campaigns/13"):
            return httpx.Response(200, json={"data": data | {"is_campaign_budget_optimization": True,
                                                              "goal_type": "DAILY_SPEND", "goal_value": 20_000_000}})
        if pauses and request.url.path.endswith("/ad_groups/42"):
            return httpx.Response(200, json={"data": data | {"configured_status": "PAUSED"}})
        return response

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        api = AdsAPI(db, settings, provider.line, client)
        assert api.budget(provider.line) == 2000
        with pytest.raises(ValueError, match="Manage this shared campaign budget in Reddit Ads Manager"):
            api.set_budget(provider.line, 1500)
        api.set_budget(provider.line, 0)
        assert len(pauses) == 1
        assert api.budget(provider.line) == 0 and api.budget(provider.line, include_paused=True) == 2000


@pytest.mark.parametrize("failure", ["validation", "processing"])
def test_reddit_failure_reports_stage_and_reason(db, settings, launch, monkeypatch, failure):  # noqa: F811
    provider = launch("reddit")

    def handle(request):
        if failure == "validation" and request.method == "POST":
            return httpx.Response(400, json={"error": {"message": "Invalid creative.", "fields": [
                {"field": "image.media", "message": "Could not read https://example.test/media?secret=value"},
            ]}})
        if request.method == "GET" and request.url.path.endswith("/structured_posts/jobs/80"):
            return httpx.Response(200, json={"data": {"id": "80", "status": "CLIENT_ERROR",
                                                      "error_message": "The image is too small."}})
        return provider.handle(request)

    monkeypatch.setattr(crm, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle)))
    [job] = tick(db, settings)
    assert job.status == "held"
    if failure == "validation":
        assert "POST /profiles/t2_actor/structured_posts/jobs (HTTP 400)" in job.detail
        assert "image.media Could not read [URL]" in job.detail and "secret" not in job.detail
    else:
        assert "CLIENT_ERROR" in job.detail and "The image is too small." in job.detail
    assert not provider.writes
    monkeypatch.setattr(crm, "client", lambda: httpx.Client(transport=httpx.MockTransport(provider.handle)))
    automatic.retry(db, job, "tester")
    db.commit()
    [job] = tick(db, settings)
    assert job.status == "queued" and "preparing the promoted post" in job.detail
    job.next_attempt = now()
    db.commit()
    [job] = tick(db, settings)
    assert job.status == "launched" and len(provider.writes) == 1
