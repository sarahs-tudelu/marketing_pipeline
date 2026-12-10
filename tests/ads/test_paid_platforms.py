import csv
import io
import json
import zipfile
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from social import connections
from social.ads import authorization, crm, jobs
from social.ads.data import LineInput, register
from social.ads.models import AdDay, AdLine
from social.ads.platforms import AD_PLATFORMS, PAID_ONLY
from social.ads.providers import AdsAPI
from social.ads.reporting.insights import credentials_ready
from social.ads.reporting.report_providers import MicrosoftAds
from social.app import create_app
from social.db import now
from social.models import MediaCampaign

DAY = date(2026, 11, 22)


def line_for(db, platform, account, reporting):
    campaign = MediaCampaign(name="Paid campaign", brief={})
    db.add(campaign)
    db.flush()
    line = register(
        db,
        LineInput(
            campaign_ids=[campaign.id],
            platform=platform,
            account=account,
            report_id=reporting,
            budget_id=reporting,
            daily_cents=1000,
            currency="USD",
        ),
        "tester",
    )
    db.commit()
    return line


def authorize(db, settings, network):
    settings.openai_ads_api_key = SecretStr("advertiser-key")
    settings.microsoft_ads_developer_token = SecretStr("ms-developer-token")
    settings.reddit_ads_user_agent = "web:studio-tests:1.0 (by /u/fixture)"
    if network == "chatgpt":
        return
    platform = network + "_ads"
    setattr(settings, platform + "_client_id", "test-client")
    setattr(settings, platform + "_client_secret", SecretStr("test-secret"))
    settings.app_base_url = "https://studio.example.test"
    authorization.save_authorization(
        db,
        settings,
        {"access_token": "advertiser-key", "expires_in": 3600, "refresh_token": "renew-key"},
        platform,
    )


@pytest.mark.parametrize("network", ["google", "microsoft", "reddit"])
def test_consent_and_rotating_grant(db, settings, network):
    authorize(db, settings, network)
    platform = network + "_ads"
    url = connections.begin(db, settings, platform, "test-browser")
    query = parse_qs(urlsplit(url).query)
    assert query["redirect_uri"] == [settings.app_base_url + "/oauth/" + platform + "/callback"]
    assert query["scope"] == [connections.OAUTH[platform]["scope"]]
    if network == "google":
        assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
    if network == "reddit":
        assert query["duration"] == ["permanent"]
    calls = []

    def exchange(req):
        assert str(req.url) == connections.OAUTH[platform]["token"]
        values = parse_qs(req.content.decode())
        calls.append(values)
        if network == "reddit":
            assert req.headers["Authorization"].startswith("Basic ") and "client_secret" not in values
            assert req.headers["User-Agent"] == settings.reddit_ads_user_agent
        else:
            assert values["client_secret"] == ["test-secret"]
        scopes = "msads.manage" if network == "microsoft" else connections.OAUTH[platform]["scope"]
        return httpx.Response(
            200,
            json={
                "access_token": f"grant-{len(calls)}",
                "expires_in": 3600,
                "refresh_token": f"refresh-{len(calls)}",
                "scope": scopes,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(exchange)) as client:
        grant = connections.callback(
            db, settings, platform, query["state"][0], "code", "test-browser", client
        )
        assert grant.platform == platform and "refresh-1" not in grant.credentials
        grant.expires_at = now()
        db.commit()
        authorization.refresh(db, settings, client, platform)
        assert calls[-1]["refresh_token"] == ["refresh-1"]
        assert authorization.access_token(db, settings, platform) == "grant-2"
        assert credentials_ready(db, settings, network)


def test_registration_does_not_enable_organic_posting_or_duplicate_video(db, settings):
    line_for(db, "youtube", "123-456-7890", "42")
    with pytest.raises(ValueError, match="already registered"):
        line_for(db, "google", "1234567890", "42")
    db.rollback()
    with TestClient(create_app(settings)) as browser:
        page = browser.get("/admin/ads?tab=reporting")
        assert page.status_code == 200
        for platform, label in PAID_ONLY.items():
            assert f'<option value="{platform}">{label}</option>' in page.text
        assert all(
            label not in browser.get("/admin/connections").text for label in ("YouTube Ads", "ChatGPT Ads")
        )


def test_native_video_budget_refreshes_portfolio_without_writes(db, settings, monkeypatch):
    line = line_for(db, "youtube", "1234567890", "42")

    class VideoReport:
        effective_budget = 3200

        def report(self, start, end):
            return []

        def budget(self, line):
            return self.effective_budget

    api = VideoReport()
    monkeypatch.setattr(jobs, "AdsAPI", lambda *args: api)
    jobs.sync_line(db, settings, line, None, DAY)
    assert line.active and line.daily_cents == 3200
    api.effective_budget = 0
    jobs.sync_line(db, settings, line, None, DAY)
    assert not line.active and line.daily_cents == 0


def test_account_lookup_returns_registration_ids(db, settings, monkeypatch):
    authorize(db, settings, "chatgpt")

    def lookup(req):
        assert req.headers["Authorization"] == "Bearer advertiser-key"
        assert req.url.path == "/v1/ad_account"
        return httpx.Response(200, json={"id": "adacct_a", "name": "Studio", "currency_code": "USD"})

    monkeypatch.setattr(crm, "client", lambda: httpx.Client(transport=httpx.MockTransport(lookup)))
    with TestClient(create_app(settings)) as browser:
        resp = browser.get("/api/ads/advertisers/chatgpt")
        assert resp.status_code == 200 and [row["account"] for row in resp.json()] == ["adacct_a"]
        assert browser.get("/api/ads/advertisers/amazon").status_code == 404


def test_amazon_is_not_an_ad_platform(db):
    assert "amazon" not in AD_PLATFORMS and "amazon_ads" not in connections.OAUTH
    with pytest.raises(ValueError, match="Select a platform"):
        line_for(db, "amazon", "120", "42")


@pytest.mark.parametrize("platform", ["google", "youtube", "chatgpt", "reddit"])
def test_campaign_reporting_and_budget_units(db, settings, platform):
    account, rid = {
        "google": ("1234567890", "42"),
        "youtube": ("1234567890", "42"),
        "chatgpt": ("adacct_a", "cmpn_a"),
        "reddit": ("a2_a", "42"),
    }[platform]
    line = line_for(db, platform, account, rid)
    authorize(db, settings, line.network)
    budget = 10_000_000
    status = "active"
    shared = False
    wrong_owner = False

    def provider(req):
        nonlocal budget, status
        assert req.headers["Authorization"] == "Bearer advertiser-key"
        path = req.url.path
        body = json.loads(req.content or b"{}")
        if line.network == "google":
            if path.endswith("googleAds:search"):
                assert f"campaign.id = {rid}" in body["query"]
                if "segments.click_type" in body["query"]:
                    # A tap on the ad's phone number is a click that doesn't open the website.
                    rows = [{"segments": {"date": str(DAY), "clickType": kind}, "metrics": {"clicks": count}}
                            for kind, count in (("URL_CLICKS", "2"), ("CALLS", "1"))]
                elif "BETWEEN" in body["query"]:
                    rows = [
                        {
                            "segments": {"date": str(DAY)},
                            "metrics": {
                                "costMicros": "1250000",
                                "impressions": "50",
                                "clicks": "3",
                                "conversions": 1,
                            },
                        }
                    ]
                else:
                    rows = [
                        {
                            "customer": {"id": account, "currencyCode": "CAD" if wrong_owner else "USD"},
                            "campaign": {
                                "id": rid,
                                "resourceName": f"customers/{account}/campaigns/42",
                                "status": "ENABLED" if status == "active" else "PAUSED",
                                "advertisingChannelType": "VIDEO" if platform == "youtube" else "SEARCH",
                            },
                            "campaignBudget": {
                                "amountMicros": str(budget),
                                "period": "DAILY",
                                "resourceName": f"customers/{account}/campaignBudgets/11",
                                "explicitlyShared": shared,
                                "referenceCount": "1",
                            },
                        }
                    ]
                return httpx.Response(200, json={"results": rows})
            update = body["operations"][0]["update"]
            if path.endswith("campaignBudgets:mutate"):
                assert update["resourceName"].endswith("/campaignBudgets/11")
                budget = int(update["amountMicros"])
            else:
                assert update["status"] == "PAUSED"
                status = "paused"
        elif platform == "chatgpt":
            if path.endswith("/ad_account"):
                result = {"currency_code": "USD", "id": "another-account" if wrong_owner else account}
            elif path.endswith("/insights"):
                assert req.url.params.get_list("fields[]").count("campaign.spend") == 1
                result = {
                    "has_more": False,
                    "data": [
                        {
                            "campaign_id": rid,
                            "readable_time": str(DAY),
                            "spend": 1.25,
                            "clicks": 3,
                            "impressions": 50,
                            "conversions": 1,
                        }
                    ],
                }
            elif req.method == "GET":
                result = {"id": rid, "budget": {"daily_spend_limit_micros": budget}, "status": status}
            else:
                if path.endswith("/pause"):
                    status = "paused"
                else:
                    budget = body["budget"]["daily_spend_limit_micros"]
                result = {}
            return httpx.Response(200, json=result)
        else:
            assert req.headers["User-Agent"] == settings.reddit_ads_user_agent
            if req.method == "GET" and "/ad_accounts/" in path:
                result = {"id": account, "currency": "USD"}
            elif req.method == "GET" and path.endswith("/campaigns/13"):
                result = {"id": "13", "ad_account_id": account, "is_campaign_budget_optimization": False}
            elif req.method == "GET":
                result = {
                    "id": rid,
                    "campaign_id": "13",
                    "ad_account_id": "a2_other" if wrong_owner else account,
                    "goal_type": "DAILY_SPEND",
                    "goal_value": budget,
                    "configured_status": status.upper(),
                }
            elif path.endswith("/reports"):
                assert body["data"]["filter"] == "ad_group:id==" + rid
                result = {
                    "metrics": [
                        {
                            "date": str(DAY),
                            "ad_group_id": rid,
                            "spend": 1250000,
                            "impressions": 50,
                            "clicks": 3,
                            "conversion_lead_views": 1,
                        }
                    ]
                }
            else:
                assert req.method == "PATCH"
                if "goal_value" in body["data"]:
                    budget = body["data"]["goal_value"]
                else:
                    assert body["data"]["configured_status"] == "PAUSED"
                    status = "paused"
                result = {}
            return httpx.Response(200, json={"data": result})
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        api = AdsAPI(db, settings, line, client)
        rows = api.report(DAY, DAY)
        # Google and YouTube clicks other than calls and directions open the website. Reddit and ChatGPT
        # don't say which clicks did.
        website = 2 if platform in {"google", "youtube"} else None
        assert rows == [dict(day=str(DAY), spend=125, impressions=50, clicks=3, conversions=1.0, website_clicks=website)]
        assert api.budget(line) == 1000
        if platform == "youtube":
            with pytest.raises(ValueError, match="Video campaign"):
                api.set_budget(line, 900)
        else:
            api.set_budget(line, 950)
            assert api.budget(line) == 950
            api.set_budget(line, 0)
            assert api.budget(line) == 0 and api.budget(line, include_paused=True) == 950
        if platform == "google":
            shared = True
            with pytest.raises(ValueError, match="dedicated"):
                api.set_budget(line, 750)
        wrong_owner = True
        with pytest.raises(ValueError, match="different advertiser|USD"):
            api.report(DAY, DAY)


def test_async_report_survives_restart_and_verifies_download(db, settings):
    line = line_for(db, "microsoft", "120", "42")
    authorize(db, settings, "microsoft")
    budget, state, ready = 10, "active", False
    submissions = []
    columns = MicrosoftAds.columns
    buf = io.BytesIO()
    rows = io.StringIO()
    writer = csv.writer(rows)
    writer.writerows([columns, [str(DAY), "120", "42", "USD", "1.50", "30", "2", "1"]])
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("report.csv", rows.getvalue())

    def provider(req):
        nonlocal budget, state
        path = req.url.path
        body = json.loads(req.content or b"{}")
        if req.url.host == "download.example":
            assert "authorization" not in req.headers and "developertoken" not in req.headers
            return httpx.Response(200, content=buf.getvalue())
        assert req.headers["Authorization"] == "Bearer advertiser-key"
        assert req.headers["DeveloperToken"] == "ms-developer-token"
        if path.endswith("/Query"):
            result = {"Account": {"Id": 120, "CurrencyCode": "USD", "ParentCustomerId": 12}}
        elif path.endswith("/QueryByIds"):
            assert req.headers["CustomerId"] == "12" and body["CampaignIds"] == [42]
            result = {"Campaigns": [{"Id": 42, "DailyBudget": budget, "Status": state[0].upper() + state[1:]}]}
        elif path.endswith("/Submit"):
            assert body["ReportRequest"]["Scope"]["Campaigns"] == [{"AccountId": 120, "CampaignId": 42}]
            submissions.append(body)
            result = {"ReportRequestId": "42"}
        elif path.endswith("/Poll"):
            result = {
                "ReportRequestStatus": {
                    "Status": "Success" if ready else "Pending",
                    "ReportDownloadUrl": "https://download.example/file",
                }
            }
        else:
            assert req.method == "PUT"
            change = body["Campaigns"][0]
            budget = change.get("DailyBudget", budget)
            state = change.get("Status", state).lower()
            result = {"PartialErrors": []}
        return httpx.Response(200, json=result)

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        api = AdsAPI(db, settings, line, client)
        assert api.budget(line) == 1000
        api.set_budget(line, 975)
        assert api.budget(line) == 975
        state = "BudgetPaused"
        assert api.budget(line) == 975
        api.set_budget(line, 0)
        assert api.budget(line) == 0
        jobs.queue_report(db, line, DAY, DAY + timedelta(days=1))
        jobs.advance_report(db, api, line)
        key = line.id
        db.expunge_all()
        line = db.get(AdLine, key)
        assert line.pending_report["id"] == "42"
        api = AdsAPI(db, settings, line, client)
        assert not jobs.advance_report(db, api, line)
        assert line.through is None and not db.get(AdDay, (key, DAY))
        ready = True
        assert jobs.advance_report(db, api, line)
        assert len(submissions) == 1 and line.pending_report is None
        assert db.get(AdDay, (key, DAY)).spend == 150
        assert db.get(AdDay, (key, DAY + timedelta(days=1))).spend == 0
