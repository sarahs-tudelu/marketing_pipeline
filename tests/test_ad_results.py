import csv
import io
import json
from datetime import date, datetime, time, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select

from social.ads import ad_reports, ad_results, authorization
from social.ads.data import LeadBatch, LineInput, import_leads, register
from social.ads.demo import seed, seed_ad_results
from social.ads.models import AdCreative, AdItem, AdItemDay, AdItemSync, AdLead
from social.ads.providers import AdsAPI
from social.app import create_app
from social.db import now
from social.models import Account, MediaCampaign
from social.pipeline import draft
from social.security import Vault

DAY = date(2026, 11, 22)
REPORTED = dict(day=DAY, spend=1234, impressions=45, clicks=2, conversions=1.0)
# Interactions each platform reports for an ad: engagements, reactions, comments, shares, saves, video views.
INTERACTIONS = {
    "facebook": (9, 4, 2, 1, 0, 30),
    "linkedin": (9, 4, 2, 1, None, 30),
    "x": (9, 4, 2, 1, None, 30),
    "tiktok": (None, 4, 2, 1, None, 30),
    "pinterest": (9, None, None, None, 3, 30),
    "google": (9, None, None, None, None, None),
    "reddit": (None, None, None, None, None, None),
}


def line_for(db, settings, platform, account="100", report_id="9"):
    campaign = MediaCampaign(name="Ad results", brief={})
    db.add(campaign)
    db.flush()
    line = register(db, LineInput(campaign_ids=[campaign.id], platform=platform, account=account, report_id=report_id,
                                  budget_id=report_id, daily_cents=2500, currency="USD"), "tester")
    if line.network == "meta":
        db.get(Account, platform).credentials = Vault(settings).encrypt({"system_token": "organic-only"})
        settings.meta_ads_token = SecretStr("mock-meta")
    elif line.network == "x":
        for key in ["consumer_key", "consumer_secret", "access_token", "token_secret"]:
            setattr(settings, "ads_x_" + key, SecretStr("sample-" + key))
    elif line.network in {"google", "reddit"}:
        settings.reddit_ads_user_agent = "web:studio-tests:1.0 (by /u/fixture)"
        setattr(settings, line.network + "_ads_client_id", "test-client")
        setattr(settings, line.network + "_ads_client_secret", SecretStr("test-secret"))
        settings.app_base_url = "https://studio.example.test"
        authorization.save_authorization(
            db, settings, {"access_token": "advertiser-key", "expires_in": 3600, "refresh_token": "renew"},
            line.network + "_ads",
        )
    elif line.network in {"linkedin", "tiktok", "pinterest"}:
        setattr(settings, "ads_" + line.network + "_token", SecretStr("sample"))
    db.commit()
    return line


def ad_level(platform, req):
    """One ad's day, as each platform's ad-level reporting returns it."""
    path, params = req.url.path, req.url.params
    if platform == "facebook":
        if "insights" not in path:
            return {"currency": "USD"}
        assert params["level"] == "ad"
        if params.get("after") != "page-2":
            return {"data": [], "paging": {"next": "https://graph.example/next", "cursors": {"after": "page-2"}}}
        actions = {"lead": 1, "post_engagement": 9, "post_reaction": 4, "comment": 2, "post": 1, "video_view": 30}
        return {"data": [{"date_start": str(DAY), "account_id": "100", "account_currency": "USD", "ad_id": "77",
                          "ad_name": "Studio ad", "spend": "12.34", "impressions": "45", "clicks": "2",
                          "actions": [{"action_type": k, "value": str(v)} for k, v in actions.items()]}]}
    if platform == "linkedin":
        if path.endswith("/adAnalytics"):
            assert params["pivot"] == "CREATIVE"
            return {"elements": [{"dateRange": {"start": {"year": DAY.year, "month": DAY.month, "day": DAY.day}},
                                  "pivotValues": ["urn:li:sponsoredCreative:77"], "costInLocalCurrency": "12.34",
                                  "impressions": 45, "clicks": 2, "externalWebsiteConversions": 1,
                                  "totalEngagements": 9, "likes": 4, "comments": 2, "shares": 1, "videoViews": 30}]}
        return {"status": "ACTIVE"} if "adCampaigns" in path else {"currency": "USD"}
    if platform == "x":
        if "/stats/" in path:
            assert params["entity"] == "PROMOTED_TWEET" and params["entity_ids"] == "77"
            metrics = {"billed_charge_local_micro": [12340000], "impressions": [45], "clicks": [2],
                       "engagements": [9], "likes": [4], "replies": [2], "retweets": [1],
                       "video_total_views": [30], "conversion_sign_ups": {"post_engagement": [1]}}
            return {"data": [{"id": "77", "id_data": [{"metrics": metrics}]}]}
        if "promoted_tweets" in path:
            assert params["line_item_ids"] == "9"
            return {"data": [{"id": "77", "line_item_id": "9", "tweet_id": "555"}], "next_cursor": None}
        return {"data": {"currency": "USD", "timezone": "America/New_York"}}
    if platform == "tiktok":
        if "/report/" in path:
            assert params["data_level"] == "AUCTION_AD"
            metrics = {"ad_name": "Studio ad", "adgroup_id": "9", "spend": "12.34", "impressions": "45",
                       "clicks": "2", "conversion": "1", "likes": "4", "comments": "2", "shares": "1",
                       "video_play_actions": "30"}
            data = {"list": [{"dimensions": {"ad_id": "77", "stat_time_day": f"{DAY} 00:00:00"}, "metrics": metrics}],
                    "page_info": {"total_page": 1}}
        else:
            data = {"list": [{"advertiser_id": "100", "currency": "USD"}]}
        return {"code": 0, "data": data}
    if platform == "pinterest":
        if "metrics_ready" in path:
            return {"conversion_metrics_ready": True, "non_conversion_metrics_ready": True}
        if path.endswith("/ads/analytics"):
            assert params["ad_ids"] == "77"
            return [{"AD_ID": "77", "DATE": str(DAY), "SPEND_IN_MICRO_DOLLAR": 12340000, "IMPRESSION_1": 45,
                     "CLICKTHROUGH_1": 2, "TOTAL_CONVERSIONS": 1, "ENGAGEMENT_1": 9, "REPIN_1": 3,
                     "VIDEO_MRC_VIEWS_1": 30}]
        if path.endswith("/ads"):
            return {"items": [{"id": "77", "ad_group_id": "9", "name": "Studio ad"}], "bookmark": None}
        return {"currency": "USD"}
    body = json.loads(req.content or b"{}")
    if platform == "google":
        if "FROM ad_group_ad" not in body["query"]:
            return {"results": [{
                "customer": {"id": "1234567890", "currencyCode": "USD"},
                "campaign": {"id": "9", "advertisingChannelType": "SEARCH", "status": "ENABLED"},
            }]}
        if body.get("pageToken") != "p2":
            return {"results": [], "nextPageToken": "p2"}
        return {"results": [{
            "adGroupAd": {"ad": {"id": "77", "name": "Studio ad", "finalUrls": ["https://example.com/?utm_content=c1"]}},
            "segments": {"date": str(DAY)},
            "metrics": {"costMicros": "12340000", "impressions": "45", "clicks": "2", "conversions": 1,
                        "interactions": "9"},
        }]}
    if req.method == "GET":
        return {"data": {"id": "a2_a", "currency": "USD"} if "/ad_accounts/" in path
                else {"id": "9", "ad_account_id": "a2_a"}}
    assert body["data"]["breakdowns"] == ["AD_ID", "DATE"]
    return {"data": {"metrics": [{"date": str(DAY), "ad_id": "77", "spend": 12340000, "impressions": 45,
                                  "clicks": 2, "conversion_lead_clicks": 1}]}}


@pytest.mark.parametrize("platform", list(INTERACTIONS))
def test_each_platform_reports_results_for_single_ads(db, settings, platform):
    account = {"google": "1234567890", "reddit": "a2_a"}.get(platform, "100")
    line = line_for(db, settings, platform, account)
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=ad_level(platform, req)))) as c:
        [row] = ad_reports.ad_report(AdsAPI(db, settings, line, c), DAY, DAY)
    remote = "urn:li:sponsoredCreative:77" if platform == "linkedin" else "77"
    assert row["remote_id"] == remote
    assert str(row["day"]) == str(DAY)
    assert {k: row[k] for k in REPORTED if k != "day"} == {k: v for k, v in REPORTED.items() if k != "day"}
    assert tuple(row[k] for k in ad_results.METRICS[4:]) == INTERACTIONS[platform]
    assert row["name"] == {"x": "Post 555", "linkedin": "", "reddit": ""}.get(platform, "Studio ad")
    if platform == "google":
        assert row["url"].endswith("utm_content=c1")


def test_lines_without_ad_level_reporting_are_skipped(db, settings):
    line = line_for(db, settings, "microsoft", "120", "42")
    assert not ad_reports.supported(line)
    ad_results.sync_items(db, settings, line, None, DAY)  # Microsoft reports whole lines only.
    assert db.get(AdItemSync, line.id) is None


def test_ads_are_matched_to_studio_posts_and_windows_restated(db, settings, post):
    line = line_for(db, settings, "linkedin")
    others = [draft(db, "linkedin", "test", post.asset_ids, post.facts_id, commit=False) for _ in range(2)]
    by_id = AdCreative(id="c-provider", post_id=post.id, line_id=line.id, evidence={},
                       remote_id="urn:li:sponsoredCreative:11")
    by_name = AdCreative(id="c-name", post_id=others[0].id, line_id=line.id, evidence={})
    by_link = AdCreative(id="c-link", post_id=others[1].id, line_id=line.id, evidence={})
    db.add_all([by_id, by_name, by_link])
    db.flush()

    def day(remote, d, **extra):
        return dict(remote_id=remote, day=d, spend=100, impressions=10, clicks=1, conversions=0) | extra

    start, end = DAY - timedelta(days=2), DAY
    rows = [day("11", start), day("11", end), day("12", end, name="Studio c-name"),
            day("13", end, url="https://example.com/?utm_content=c-link"), day("14", end, name="Made by hand")]
    ad_results.replace_items(db, line, start, end, rows)
    items = {i.remote_id: i for i in db.scalars(select(AdItem))}
    assert {k: i.creative_id for k, i in items.items()} == {"11": "c-provider", "12": "c-name", "13": "c-link", "14": None}
    assert items["14"].name == "Made by hand" and db.get(AdItemSync, line.id).through == end
    # A restated window replaces what was there: an ad missing from it had no delivery.
    ad_results.replace_items(db, line, start, end, [day("11", end, spend=250)])
    db.flush()
    assert db.execute(select(AdItemDay.item_id, AdItemDay.day, AdItemDay.spend)).all() == [(items["11"].id, end, 250)]
    with pytest.raises(ValueError, match="ambiguous"):
        ad_results.replace_items(db, line, start, end, [day("11", end), day("11", end)])
    with pytest.raises(ValueError, match="ambiguous"):
        ad_results.replace_items(db, line, start, end, [day("11", end + timedelta(days=1))])


def test_daily_sync_backfills_then_restates_the_last_week(db, settings, monkeypatch):
    line = line_for(db, settings, "facebook")
    windows = []

    def report(api, start, end):
        windows.append((start, end))
        return [dict(remote_id="77", day=start, spend=10, impressions=5, clicks=1, conversions=0)]

    monkeypatch.setattr(ad_reports, "ad_report", report)
    monkeypatch.setattr("social.ads.providers.AdsAPI", lambda *args: None)
    today = date(2026, 12, 7)
    ad_results.sync_items(db, settings, line, None, today)
    # A first run reads the same 35 days the line-level sync keeps, seven days at a time.
    assert windows[0] == (date(2026, 11, 2), date(2026, 11, 8)) and windows[-1][1] == today - timedelta(days=1)
    assert len(windows) == 5 and db.get(AdItemSync, line.id).through == date(2026, 12, 6)
    windows.clear()
    ad_results.sync_items(db, settings, line, None, today + timedelta(days=1))
    assert windows == [(date(2026, 11, 30), date(2026, 12, 6)), (date(2026, 12, 7), date(2026, 12, 7))]
    assert db.scalar(select(func.count()).select_from(AdItemDay)) == 6


def test_leads_count_for_the_ad_named_in_their_tracking_link(db, settings, post):
    line = line_for(db, settings, "linkedin")
    other = line_for(db, settings, "x", report_id="8")
    mine = AdCreative(post_id=post.id, line_id=line.id, evidence={})
    elsewhere = AdCreative(post_id=post.id, line_id=other.id, evidence={})
    db.add_all([mine, elsewhere])
    db.flush()
    stamp = datetime.combine(DAY, time(12))

    def lead(key, content):
        return dict(id=key, day=DAY, qualified=True, updated_at=stamp, utm_medium="paid_social",
                    utm_source="linkedin", utm_campaign=line.id, utm_content=content)

    import_leads(db, LeadBatch(through=DAY, leads=[lead("a", mine.id), lead("b", elsewhere.id), lead("c", "")]), "t")
    assert {k: db.get(AdLead, k).creative_id for k in "abc"} == {"a": mine.id, "b": None, "c": None}
    # Leads imported before their ad was recorded pick it up on the next import of the same revision.
    db.get(AdLead, "a").creative_id = None
    assert import_leads(db, LeadBatch(through=DAY, leads=[lead("a", mine.id)]), "t") == 1
    assert db.get(AdLead, "a").creative_id == mine.id


@pytest.fixture
def promoted(db, settings):
    today = now().date()
    seed(db, settings, today)
    seed_ad_results(db, settings, today)
    return today


def test_results_group_each_posts_ads_across_platforms(db, promoted):
    from social.ads.data import policy

    result = ad_results.report(db, policy(db), promoted, 28)
    groups = result["content"]
    assert [g["title"] for g in groups] == ["Built to spec, on schedule", "See a finished remodel up close"]
    assert [[r["post"].platform for r in g["ads"]] for g in groups] == [
        ["linkedin", "facebook", "x"], ["linkedin", "facebook", "tiktok"]]
    for g in groups:
        assert g["spend"] == sum(r["spend"] for r in g["ads"]) > 0
        assert g["leads"] == sum(r["leads"] for r in g["ads"])
        assert g["preview"]["url"].startswith(f"/posts/{g['post'].id}/media/")
    assert [r["name"] for r in result["others"]] == ["Retargeting test (made in the ads manager)"] * 4
    assert all(r["untracked"] and r["creative"] is None for r in result["others"])
    window = (result["start"], result["end"])
    assert result["totals"]["spend"] == db.scalar(select(func.sum(AdItemDay.spend)).where(AdItemDay.day.between(*window)))
    assert result["totals"]["leads"] == db.scalar(select(func.count()).select_from(AdLead).where(
        AdLead.creative_id.is_not(None), AdLead.qualified.is_(True), AdLead.day.between(*window)))
    assert result["coverage"]["ad_spend"] == result["totals"]["spend"] <= result["coverage"]["line_spend"]
    assert result["totals"]["interactions"] == sum(
        r["interactions"] for r in [*result["others"], *(r for g in groups for r in g["ads"])])


def test_reporting_tab_shows_promoted_posts_and_downloads_each_ad(db, settings, promoted):
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=reporting").text
        assert 'id="ads-promoted"' in page and 'id="ads-other"' in page and 'id="ads-lines"' in page
        assert "Built to spec, on schedule" in page and "LinkedIn boosted post" in page
        assert "Ad-level results cover" in page and "Download ad results CSV" in page
        assert 'formaction="/api/ads/reports/ads.csv"' in page
        assert "Promoted posts" not in client.get("/admin/ads?tab=campaigns").text
        end = promoted - timedelta(days=1)
        start = end - timedelta(days=6)
        report = client.get("/api/ads/reports/ads.csv", params={"start": start, "end": end})
        assert report.status_code == 200
        rows = list(csv.DictReader(io.StringIO(report.text.lstrip("﻿"))))
        assert len(rows) == db.scalar(select(func.count()).select_from(AdItemDay).where(AdItemDay.day.between(start, end)))
        matched = [r for r in rows if r["Studio ad ID"]]
        assert matched and all(r["Studio post ID"] for r in matched)
        assert {r["Ad name"] for r in rows if not r["Studio ad ID"]} == {"Retargeting test (made in the ads manager)"}
        assert client.get("/api/ads/reports/ads.csv", params={"start": end, "end": promoted}).status_code == 422
