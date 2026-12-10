import csv
import io
import json
import re
from datetime import date, datetime, time, timedelta
from unittest.mock import patch

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select, text

from social.ads import authorization
from social.ads.data import LeadBatch, LineInput, import_leads, policy, register
from social.ads.demo import seed, seed_ad_results
from social.ads.models import AdAccountSync, AdCreative, AdLead, AdLine, PlatformAd, PlatformAdDay
from social.ads.providers import AdsAPI
from social.ads.reporting import ad_reports, ad_results
from social.app import create_app
from social.db import make_engine, now, sessions
from social.models import Account, MediaCampaign
from social.publishing.pipeline import bootstrap, draft
from social.security import Vault

DAY = date(2026, 11, 22)
REPORTED = dict(spend=1234, impressions=45, clicks=2, conversions=1.0)
# Interactions each platform reports for an ad: engagements, reactions, comments, shares, saves, video views.
INTERACTIONS = {
    "facebook": (9, 4, 2, 1, 0, 30),
    "linkedin": (9, 4, 2, 1, None, 30),
    "x": (9, 4, 2, 1, None, 30),
    "tiktok": (None, 4, 2, 1, None, 30),
    "pinterest": (9, None, None, None, 3, None),
    "google": (9, None, None, None, None, None),
    "reddit": (None, None, None, None, None, None),
}
ACCOUNTS = {"google": "1234567890", "reddit": "a2_a"}
# Clicks that opened the website: Meta outbound clicks (its link clicks also count lead forms and Messenger),
# LinkedIn landing page clicks, X link clicks, Pinterest outbound clicks, every TikTok click, and Google clicks
# other than calls and directions. Reddit doesn't say which clicks did.
WEBSITE = {"facebook": 1, "linkedin": 1, "x": 1, "tiktok": 2, "pinterest": 1, "google": 1, "reddit": None}


def line_for(db, settings, platform, account="100", report_id="9"):
    campaign = MediaCampaign(name="Ad results", brief={})
    db.add(campaign)
    db.flush()
    line = register(db, LineInput(campaign_ids=[campaign.id], platform=platform, account=account, report_id=report_id,
                                  budget_id=report_id, daily_cents=2500, currency="USD"), "tester")
    if line.network == "meta":
        db.get(Account, platform).credentials = Vault(settings).encrypt({"system_token": "organic-only"})
        settings.meta_ads_token = SecretStr("mock-meta")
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


def platform(name, req):
    """Each platform's answers for one ad: its daily results, and its place in the list of current ads."""
    path, params = req.url.path, req.url.params
    if name == "facebook":
        if path.endswith("/insights"):
            assert path.endswith("/act_100/insights") and params["level"] == "ad"
            assert "outbound_clicks" in params["fields"].split(",")
            if params.get("after") != "page-2":
                return {"data": [], "paging": {"next": "https://graph.example/next", "cursors": {"after": "page-2"}}}
            actions = {"lead": 1, "link_click": 2, "post_engagement": 9, "post_reaction": 4, "comment": 2, "post": 1,
                       "video_view": 30}
            return {"data": [{"date_start": str(DAY), "account_id": "100", "account_currency": "USD", "ad_id": "77",
                              "ad_name": "Studio ad", "adset_id": "9", "adset_name": "Prospecting", "spend": "12.34",
                              "impressions": "45", "clicks": "2",
                              "outbound_clicks": [{"action_type": "outbound_click", "value": "1"}],
                              "actions": [{"action_type": k, "value": str(v)} for k, v in actions.items()]}]}
        if path.endswith("/act_100/ads"):
            assert json.loads(params["effective_status"]) == ad_reports.META_CURRENT
            return {"data": [{"id": "77", "name": "Studio ad", "adset_id": "9", "adset": {"name": "Prospecting"},
                              "effective_status": "ACTIVE", "creative": {
                                  "body": "Built to spec", "thumbnail_url": "https://img.example/t.jpg",
                                  "effective_object_story_id": "page_555", "url_tags": "utm_content=c1",
                                  "object_story_spec": {"link_data": {"link": "https://example.com/"}}}}], "paging": {}}
        return {"currency": "USD"}
    if name == "linkedin":
        if path.endswith("/adAnalytics"):
            assert params["pivot"] == "CREATIVE" and params["accounts"] == "List(urn:li:sponsoredAccount:100)"
            # Checking decoded params alone misses the malformed requests LinkedIn rejects.
            assert req.headers["X-RestLi-Method"] == "FINDER"
            assert b"accounts=List(urn%3Ali%3AsponsoredAccount%3A100)" in req.url.query
            assert b"dateRange=(start:(year:2026,month:11,day:22),end:(year:2026,month:11,day:22))" in req.url.query
            assert b"fields=dateRange,pivotValues,costInLocalCurrency,impressions,clicks," in req.url.query
            assert "landingPageClicks" in params["fields"]
            full = "totalEngagements" in params["fields"]
            return {"elements": [{"dateRange": {"start": {"year": DAY.year, "month": DAY.month, "day": DAY.day}},
                                  "pivotValues": ["urn:li:sponsoredCreative:77"], "costInLocalCurrency": "12.34",
                                  "impressions": 45, "clicks": 2, "externalWebsiteConversions": 1,
                                  "landingPageClicks": 1}
                                 | ({"totalEngagements": 9, "likes": 4, "comments": 2, "shares": 1, "videoViews": 30}
                                    if full else {})]}
        if path.endswith("/creatives"):
            assert req.headers["X-RestLi-Method"] == "FINDER"
            if "intendedStatuses" in params:
                assert b"intendedStatuses=List(ACTIVE)" in req.url.query
                if "pageToken" not in params:
                    return {"elements": [], "metadata": {"nextPageToken": "a+/b="}}
                assert b"pageToken=a%2B%2Fb%3D" in req.url.query
            else:
                assert b"creatives=List(urn%3Ali%3AsponsoredCreative%3A77)" in req.url.query
            return {"elements": [{"id": "urn:li:sponsoredCreative:77", "campaign": "urn:li:sponsoredCampaign:9",
                                  "intendedStatus": "ACTIVE", "isServing": True, "review": {"status": "APPROVED"},
                                  "content": {"reference": "urn:li:share:555"}, "name": "Studio ad"}], "metadata": {}}
        return {"currency": "USD"}
    if name == "x":
        if path.endswith("/active_entities"):
            assert params["entity"] == "PROMOTED_TWEET"
            return {"data": [{"entity_id": "77"}]}
        if "/stats/" in path:
            assert params["entity"] == "PROMOTED_TWEET" and params["entity_ids"] == "77"
            metrics = {"billed_charge_local_micro": [12340000], "impressions": [45], "clicks": [2],
                       "engagements": [9], "likes": [4], "replies": [2], "retweets": [1], "url_clicks": [1],
                       "video_total_views": [30], "conversion_sign_ups": {"post_engagement": [1]}}
            return {"data": [{"id": "77", "id_data": [{"metrics": metrics}]}]}
        if path.endswith("/promoted_tweets"):
            return {"data": [{"id": "77", "line_item_id": "9", "tweet_id": "555", "entity_status": "ACTIVE",
                              "approval_status": "ACCEPTED"}], "next_cursor": None}
        if path.endswith("/line_items"):
            return {"data": [{"id": "9", "campaign_id": "5", "entity_status": "ACTIVE", "name": "Prospecting"}]}
        if path.endswith("/campaigns"):
            return {"data": [{"id": "5", "entity_status": "ACTIVE", "servable": True}]}
        if path.endswith("/tweets"):
            assert params["tweet_ids"] == "555"
            return {"data": [{"id_str": "555", "full_text": "Built to spec",
                              "entities": {"media": [{"media_url_https": "https://img.example/t.jpg"}]}}]}
        return {"data": {"currency": "USD", "timezone": "America/New_York"}}
    if name == "tiktok":
        if "/report/" in path:
            assert params["data_level"] == "AUCTION_AD" and "filtering" not in params
            metrics = {"ad_name": "Studio ad", "adgroup_id": "9", "spend": "12.34", "impressions": "45",
                       "clicks": "2", "conversion": "1", "likes": "4", "comments": "2", "shares": "1",
                       "video_play_actions": "30"}
            data = {"list": [{"dimensions": {"ad_id": "77", "stat_time_day": f"{DAY} 00:00:00"}, "metrics": metrics}],
                    "page_info": {"total_page": 1}}
        elif path.endswith("/ad/get/"):
            data = {"list": [{"ad_id": "77", "ad_name": "Studio ad", "adgroup_id": "9", "adgroup_name": "Prospecting",
                              "secondary_status": "AD_STATUS_DELIVERY_OK", "ad_text": "Built to spec",
                              "tiktok_item_id": "555", "landing_page_url": "https://example.com/?utm_content=c1"}],
                    "page_info": {"total_page": 1}}
        else:
            data = {"list": [{"advertiser_id": "100", "currency": "USD"}]}
        return {"code": 0, "data": data}
    if name == "pinterest":
        if "metrics_ready" in path:
            return {"conversion_metrics_ready": True, "non_conversion_metrics_ready": True}
        if path.endswith("/ads/analytics"):
            assert params["ad_ids"] == "77"
            return [{"AD_ID": "77", "DATE": str(DAY), "SPEND_IN_MICRO_DOLLAR": 12340000, "IMPRESSION_1": 45,
                     "CLICKTHROUGH_1": 2, "TOTAL_CONVERSIONS": 1, "OUTBOUND_CLICK_1": 1, "ENGAGEMENT_1": 9,
                     "REPIN_1": 3}]
        if path.endswith("/ads"):
            assert params["entity_statuses"] == "ACTIVE,PAUSED,ARCHIVED"  # Archived ads can have delivered.
            return {"items": [{"id": "77", "ad_group_id": "9", "name": "Studio ad", "status": "ACTIVE",
                               "review_status": "APPROVED", "pin_id": "555"}], "bookmark": None}
        if path.endswith("/ad_groups"):
            return {"items": [{"id": "9", "campaign_id": "5", "status": "ACTIVE", "name": "Prospecting"}]}
        if path.endswith("/campaigns"):
            return {"items": [{"id": "5", "status": "ACTIVE"}]}
        if "/pins/" in path:
            return {"title": "Built to spec", "media": {"images": {"400x300": {"url": "https://img.example/t.jpg"}}}}
        return {"currency": "USD"}
    body = json.loads(req.content or b"{}")
    if name == "google":
        query = body["query"]
        if "FROM customer" in query:
            return {"results": [{"customer": {"id": "1234567890", "currencyCode": "USD"}}]}
        if "segments.click_type" in query:
            # One of the ad's two clicks was a tap on its phone number, which doesn't open the website.
            return {"results": [
                {"adGroupAd": {"ad": {"id": "77"}}, "segments": {"date": str(DAY), "clickType": kind},
                 "metrics": {"clicks": "1"}} for kind in ("URL_CLICKS", "CALLS")]}
        if "segments.date" not in query:
            return {"results": [{
                "adGroupAd": {"status": "ENABLED", "policySummary": {"approvalStatus": "APPROVED"}, "ad": {
                    "id": "77", "name": "Studio ad", "finalUrls": ["https://example.com/?utm_content=c1"],
                    "responsiveSearchAd": {"headlines": [{"text": "Built to spec"}], "descriptions": [{"text": "On time"}]}}},
                "campaign": {"id": "9", "name": "Search", "advertisingChannelType": "SEARCH"},
            }]}
        if body.get("pageToken") != "p2":
            return {"results": [], "nextPageToken": "p2"}
        return {"results": [{
            "adGroupAd": {"ad": {"id": "77", "name": "Studio ad", "finalUrls": ["https://example.com/?utm_content=c1"]}},
            "campaign": {"id": "9", "name": "Search", "advertisingChannelType": "SEARCH"},
            "segments": {"date": str(DAY)},
            "metrics": {"costMicros": "12340000", "impressions": "45", "clicks": "2", "conversions": 1,
                        "interactions": "9"},
        }]}
    if req.method == "GET":
        if path.endswith("/ads"):
            return {"data": [{"id": "77", "name": "Studio ad", "ad_group_id": "9", "effective_status": "ACTIVE",
                              "post_id": "t3_555"}], "pagination": {}}
        return {"data": {"id": "a2_a", "currency": "USD"}}
    assert body["data"]["breakdowns"] == ["AD_ID", "DATE"] and "filter" not in body["data"]
    return {"data": {"metrics": [{"date": str(DAY), "ad_id": "77", "spend": 12340000, "impressions": 45,
                                  "clicks": 2, "conversion_lead_clicks": 1}]}}


def mock(name, reply=None):
    reply = reply or (lambda req: httpx.Response(200, json=platform(name, req)))
    return httpx.Client(transport=httpx.MockTransport(reply))


@pytest.mark.parametrize("name", list(INTERACTIONS))
def test_each_platform_reports_every_ad_in_the_account(db, settings, name, connect_x_ads):
    if name == "x":
        connect_x_ads()
    line = line_for(db, settings, name, ACCOUNTS.get(name, "100"))
    with mock(name) as c:
        [row] = ad_reports.results(AdsAPI(db, settings, line, c), DAY, DAY)
    assert row["remote_id"] == ("urn:li:sponsoredCreative:77" if name == "linkedin" else "77")
    assert str(row["day"]) == str(DAY)
    assert {k: row[k] for k in REPORTED} == REPORTED
    assert row["website_clicks"] == WEBSITE[name]
    assert tuple(row[k] for k in ad_results.METRICS[5:]) == INTERACTIONS[name]
    # The ad set, campaign or ad group places the ad in its registered line, when the platform says it.
    assert row["group_id"] == ("" if name in {"x", "reddit"} else "9")
    if name == "google":
        assert row["url"].endswith("utm_content=c1")


@pytest.mark.parametrize("name", list(INTERACTIONS))
def test_each_platform_lists_the_accounts_current_ads_with_their_content(db, settings, name, connect_x_ads):
    if name == "x":
        connect_x_ads()
    line = line_for(db, settings, name, ACCOUNTS.get(name, "100"))
    with mock(name) as c:
        [ad] = ad_reports.inventory(AdsAPI(db, settings, line, c))
    assert ad["remote_id"] == ("urn:li:sponsoredCreative:77" if name == "linkedin" else "77")
    assert ad["state"] == "active" and ad["group_id"] == "9"
    assert ad["text"] == {"linkedin": "", "reddit": "", "google": "Built to spec — On time"}.get(name, "Built to spec")
    if name in {"facebook", "x", "pinterest"}:
        assert ad["preview_url"] == "https://img.example/t.jpg"
    refs = {"facebook": ["page_555"], "linkedin": ["urn:li:share:555"], "reddit": ["t3_555"], "google": []}
    assert ad["post_refs"] == refs.get(name, ["555"])
    if name in {"facebook", "tiktok", "google"}:
        assert "utm_content=c1" in ad["url"]


@pytest.mark.parametrize("name", ["linkedin", "tiktok"])
def test_a_refused_interaction_field_falls_back_to_the_line_level_fields(db, settings, name):
    line = line_for(db, settings, name)

    def reply(req):
        asked = req.url.params.get("fields", "") + req.url.params.get("metrics", "")
        if name == "linkedin" and "totalEngagements" in asked:
            return httpx.Response(400, json={})
        if name == "tiktok" and "likes" in asked:
            return httpx.Response(200, json={"code": 40002, "message": "invalid metric"})
        return httpx.Response(200, json=platform(name, req))

    with mock(name, reply) as c:
        [row] = ad_reports.results(AdsAPI(db, settings, line, c), DAY, DAY)
    assert row["spend"] == 1234 and all(row[k] is None for k in ad_results.METRICS[5:])
    assert row["website_clicks"] == WEBSITE[name]  # A core figure: the fallback keeps it.


@pytest.mark.parametrize("name", ["linkedin", "pinterest"])
def test_line_reporting_reads_on_when_website_clicks_are_refused(db, settings, name):
    line = line_for(db, settings, name)

    def reply(req):
        asked = req.url.params.get("fields", "") + req.url.params.get("columns", "")
        if "landingPageClicks" in asked or "OUTBOUND_CLICK_1" in asked:
            return httpx.Response(400, json={})
        if name == "linkedin" and req.url.path.endswith("/adAnalytics"):
            return httpx.Response(200, json={"elements": [{
                "dateRange": {"start": {"year": DAY.year, "month": DAY.month, "day": DAY.day}},
                "costInLocalCurrency": "12.34", "impressions": 45, "clicks": 2, "externalWebsiteConversions": 1}]})
        if name == "pinterest" and req.url.path.endswith("/analytics"):
            return httpx.Response(200, json=[{"DATE": str(DAY), "SPEND_IN_MICRO_DOLLAR": 12340000, "IMPRESSION_1": 45,
                                              "CLICKTHROUGH_1": 2, "TOTAL_CONVERSIONS": 1}])
        if name == "linkedin" and "/adCampaigns/" in req.url.path:
            return httpx.Response(200, json={"status": "ACTIVE"})
        return httpx.Response(200, json=platform(name, req))

    with mock(name, reply) as c:
        [stat] = AdsAPI(db, settings, line, c).report(DAY, DAY)
    assert stat["spend"] == 1234 and stat["clicks"] == 2 and stat["website_clicks"] is None


def test_google_website_clicks_are_unknown_when_click_types_are_refused(db, settings):
    line = line_for(db, settings, "google", ACCOUNTS["google"])

    def reply(req):
        if "segments.click_type" in json.loads(req.content or b"{}").get("query", ""):
            return httpx.Response(400, json={})
        return httpx.Response(200, json=platform("google", req))

    with mock("google", reply) as c:
        [row] = ad_reports.results(AdsAPI(db, settings, line, c), DAY, DAY)
    # Without the click types, a tap on the ad's phone number can't be told from a visit to the website.
    assert row["spend"] == 1234 and row["clicks"] == 2 and row["website_clicks"] is None


def test_paused_line_items_and_ad_groups_stop_their_ads(db, settings, connect_x_ads):
    connect_x_ads()
    x = line_for(db, settings, "x")

    def paused(req):
        if req.url.path.endswith("/line_items"):
            return httpx.Response(200, json={"data": [{"id": "9", "campaign_id": "5", "entity_status": "PAUSED"}]})
        return httpx.Response(200, json=platform("x", req))

    with mock("x", paused) as c:
        [ad] = ad_reports.inventory(AdsAPI(db, settings, x, c))
    assert (ad["status"], ad["state"]) == ("LINE_ITEM_PAUSED", "paused")
    pin = line_for(db, settings, "pinterest", "200", "8")

    def archived(req):
        if req.url.path.endswith("/ad_groups"):
            return httpx.Response(200, json={"items": []})  # Pinterest leaves archived ad groups out.
        return httpx.Response(200, json=platform("pinterest", req))

    with mock("pinterest", archived) as c:
        [ad] = ad_reports.inventory(AdsAPI(db, settings, pin, c))
    assert (ad["status"], ad["state"], ad["preview_url"]) == ("AD_GROUP_ARCHIVED", "ended", "")


def test_only_accounts_with_ad_level_reporting_are_read(db, settings):
    meta = line_for(db, settings, "facebook")
    line_for(db, settings, "instagram", report_id="8")
    gone = line_for(db, settings, "facebook", "300", "7")
    gone.deleted_at = now()
    line_for(db, settings, "microsoft", "120", "42")
    assert list(ad_results.accounts(db)) == [("meta", meta.account)]
    assert len(ad_results.accounts(db)[("meta", meta.account)]) == 2  # Both lines share one read.
    with pytest.raises(ValueError, match="whole campaigns"):
        ad_reports.results(type("API", (), {"line": db.scalar(select(AdLine).where(AdLine.network == "microsoft"))})(),
                           DAY, DAY)


def day(remote, d, **extra):
    return dict(remote_id=remote, day=d, spend=100, impressions=10, clicks=1, conversions=0) | extra


def test_ads_are_matched_to_studio_posts_and_lines_and_windows_restated(db, settings, post):
    line = line_for(db, settings, "linkedin")
    others = [draft(db, "linkedin", "test", post.asset_ids, post.facts_id, commit=False) for _ in range(2)]
    by_id = AdCreative(id="c-provider", post_id=post.id, line_id=line.id, evidence={},
                       remote_id="urn:li:sponsoredCreative:11")
    by_name = AdCreative(id="c-name", post_id=others[0].id, line_id=line.id, evidence={})
    by_link = AdCreative(id="c-link", post_id=others[1].id, line_id=line.id, evidence={})
    db.add_all([by_id, by_name, by_link])
    db.flush()
    start, end = DAY - timedelta(days=2), DAY
    rows = [day("11", start, group_id="urn:li:sponsoredCampaign:9"), day("11", end, group_id="9"),
            day("12", end, name="Tudelu c-name", group_id="9"),
            day("13", end, url="https://example.com/?utm_content=c-link"), day("14", end, name="Made by hand", group_id="5")]
    ad_results.replace_ads(db, "linkedin", "100", start, end, rows)
    ads = {a.remote_id: a for a in db.scalars(select(PlatformAd))}
    assert {k: a.creative_id for k, a in ads.items()} == {"11": "c-provider", "12": "c-name", "13": "c-link", "14": None}
    assert {k: a.post_id for k, a in ads.items()} == {"11": post.id, "12": others[0].id, "13": others[1].id, "14": None}
    # An ad in a campaign Studio doesn't manage is kept, outside the registered lines.
    assert {k: a.line_id for k, a in ads.items()} == {"11": line.id, "12": line.id, "13": None, "14": None}
    assert ads["14"].name == "Made by hand" and ads["14"].group_id == "5"
    # A restated window replaces what was there: an ad missing from it had no delivery.
    ad_results.replace_ads(db, "linkedin", "100", start, end, [day("11", end, spend=250)])
    db.flush()
    assert db.execute(select(PlatformAdDay.ad_id, PlatformAdDay.day, PlatformAdDay.spend)).all() == [(ads["11"].id, end, 250)]
    with pytest.raises(ValueError, match="ambiguous"):
        ad_results.replace_ads(db, "linkedin", "100", start, end, [day("11", end), day("11", end)])
    with pytest.raises(ValueError, match="ambiguous"):
        ad_results.replace_ads(db, "linkedin", "100", start, end, [day("11", end + timedelta(days=1))])


def listing(remote, **extra):
    return {"remote_id": remote, "name": "", "group_id": "9", "group_name": "", "status": "ACTIVE", "state": "active",
            "text": "", "preview_url": "", "post_ref": "", "post_refs": [], "post_url": "", "url": "",
            "platform": ""} | extra


def test_current_ads_are_listed_with_their_content_and_the_studio_post_they_boost(db, settings, post):
    line = line_for(db, settings, "linkedin")
    post.status, post.remote_id = "published", "urn:li:share:555"
    seen = now()
    ad_results.apply_inventory(db, "linkedin", "100", [
        listing("urn:li:sponsoredCreative:21", text="Boosted from Campaign Manager", post_ref="urn:li:share:555",
                post_refs=["urn:li:share:555"], preview_url="https://img.example/a.jpg"),
        listing("urn:li:sponsoredCreative:22", status="PENDING", state="review", text="Still in review"),
    ], seen)
    ads = {a.remote_id: a for a in db.scalars(select(PlatformAd))}
    boost = ads["urn:li:sponsoredCreative:21"]
    assert (boost.post_id, boost.creative_id, boost.line_id, boost.state) == (post.id, None, line.id, "active")
    assert boost.text == "Boosted from Campaign Manager" and boost.platform == "linkedin" and boost.seen_at == seen
    db.commit()
    rows = {r["remote_id"]: r for g in ad_results.report(db, policy(db), DAY, 7)["content"] for r in g["ads"]}
    assert rows["urn:li:sponsoredCreative:21"]["made"] == "boost"
    assert rows["urn:li:sponsoredCreative:22"]["state"] == "review" and not rows["urn:li:sponsoredCreative:22"]["delivered"]
    # An ad the platform no longer lists has stopped. It stays in the period it delivered in, if any.
    ad_results.apply_inventory(db, "linkedin", "100", [listing("urn:li:sponsoredCreative:22")], now())
    assert db.get(PlatformAd, boost.id).state == "off"
    db.commit()
    shown = [r["remote_id"] for g in ad_results.report(db, policy(db), DAY, 7)["content"] for r in g["ads"]]
    assert shown == ["urn:li:sponsoredCreative:22"]


def test_daily_sync_reads_the_whole_account_and_records_failures(db, settings, monkeypatch):
    lines = [line_for(db, settings, "facebook"), line_for(db, settings, "instagram", report_id="8")]
    windows, listed = [], []

    def results(api, start, end):
        windows.append((start, end))
        return [day("77", start, group_id="8"), day("78", start, group_id="999")]

    def inventory(api):
        listed.append(api)
        return [listing("79", group_id="9", text="Running, no delivery yet")]

    monkeypatch.setattr(ad_reports, "results", results)
    monkeypatch.setattr(ad_reports, "inventory", inventory)
    monkeypatch.setattr("social.ads.providers.AdsAPI", lambda *args: "api")
    today = date(2026, 12, 7)
    ad_results.sync_account(db, settings, lines, None, today)
    # A first run reads the same 35 days the line-level sync keeps, seven days at a time.
    assert windows[0] == (date(2026, 11, 2), date(2026, 11, 8)) and windows[-1][1] == today - timedelta(days=1)
    sync = db.get(AdAccountSync, ("meta", "100"))
    assert len(windows) == 5 and sync.through == date(2026, 12, 6) and sync.listed_at and not sync.error
    ads = {a.remote_id: a for a in db.scalars(select(PlatformAd))}
    assert {k: a.line_id for k, a in ads.items()} == {"77": lines[1].id, "78": None, "79": lines[0].id}
    assert ads["79"].state == "active" and ads["77"].state == "off"
    windows.clear()
    ad_results.sync_account(db, settings, lines, None, today + timedelta(days=1))
    assert windows == [(date(2026, 11, 30), date(2026, 12, 6)), (date(2026, 12, 7), date(2026, 12, 7))]
    assert db.scalar(select(func.count()).select_from(PlatformAdDay)) == 12

    def unlisted(api):
        raise ValueError("meta ads returned HTTP 403.")

    monkeypatch.setattr(ad_reports, "inventory", unlisted)
    with pytest.raises(ValueError, match="current ads is unavailable"):
        ad_results.sync_account(db, settings, lines, None, today + timedelta(days=2))
    sync = db.get(AdAccountSync, ("meta", "100"))
    assert sync.through == date(2026, 12, 8) and sync.list_error == "meta ads returned HTTP 403." and not sync.error

    def failing(api, start, end):
        raise KeyError("data")

    monkeypatch.setattr(ad_reports, "results", failing)
    with pytest.raises(KeyError):
        ad_results.sync_account(db, settings, lines, None, today + timedelta(days=3))
    sync = db.get(AdAccountSync, ("meta", "100"))
    assert sync.through == date(2026, 12, 8) and "unexpected answer (KeyError)" in sync.error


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


def test_studio_ads_on_whole_campaign_platforms_are_listed_without_ad_figures(db, settings, post):
    line = line_for(db, settings, "microsoft", "120", "42")
    db.add(AdCreative(id="c-native", post_id=post.id, line_id=line.id, evidence={}, status="active", remote_id="5"))
    db.commit()
    [group] = ad_results.report(db, policy(db), DAY, 7)["content"]
    [row] = group["ads"]
    assert row["whole"] and not row["reported"] and row["network"] == "microsoft" and group["studio"]


@pytest.fixture
def promoted(db, settings):
    today = now().date()
    seed(db, settings, today)
    seed_ad_results(db, settings, today)
    return today


def test_each_platform_keeps_its_own_results_under_shared_content(db, promoted):
    result = ad_results.report(db, policy(db), promoted, 28)
    groups = {g["title"]: g for g in result["content"]}
    built, remodel = groups["Built to spec, on schedule"], groups["See a finished remodel up close"]
    assert [r["platform"] for r in built["ads"]] == ["facebook", "linkedin", "x"]
    assert [(r["platform"], r["made"]) for r in remodel["ads"]] == [
        ("facebook", "boost"), ("linkedin", "studio"), ("tiktok", "studio")]
    for g in (built, remodel):
        # Content shows its ads side by side. Nothing adds one platform's engagement to another's.
        assert not {"spend", "interactions", "impressions", "leads"} & set(g)
        assert len({r["network"] for r in g["ads"]}) == len(g["ads"])
        assert g["preview"]["url"].startswith(f"/posts/{g['post'].id}/media/")
    # Ads made in the ads managers are reported too: outside the registered lines, and before they deliver.
    outside = groups["Tour two finished homes this Saturday."]
    [ad] = outside["ads"]
    assert ad["line"] is None and ad["made"] == "ads manager" and ad["untracked"] and not outside["studio"]
    assert outside["preview"]["url"].startswith("data:image/png")
    [pending] = groups["A kitchen refresh in five days, start to finish."]["ads"]
    assert pending["state"] == "review" and not pending["delivered"]
    window = (result["start"], result["end"])
    rows = [r for g in result["content"] for r in g["ads"]]
    assert result["totals"]["spend"] == sum(r["spend"] for r in rows) == db.scalar(
        select(func.sum(PlatformAdDay.spend)).where(PlatformAdDay.day.between(*window)))
    for figures in result["platforms"]:
        mine = [r for r in rows if r["network"] == figures["network"]]
        assert figures["interactions"] == sum(r["interactions"] or 0 for r in mine)  # None: not reported yet.
        assert figures["ads"] == len(mine)
    assert result["totals"]["leads"] == db.scalar(select(func.count()).select_from(AdLead).where(
        AdLead.creative_id.is_not(None), AdLead.qualified.is_(True), AdLead.day.between(*window)))
    health = result["health"]
    assert [r["network"] for r in health["failed"]] == ["x"]
    assert health["outside_spend"] > 0 and health["ad_spend"] <= health["line_spend"]


def test_report_filters_by_platform_status_and_source(db, promoted):
    state = policy(db)

    def shown(**filters):
        return [(r["network"], r["state"], r["post"] is not None)
                for g in ad_results.report(db, state, promoted, 28, **filters)["content"] for r in g["ads"]]

    assert {n for n, _, _ in shown(network="meta")} == {"meta"}
    assert all(s in {"active", "review"} for _, s, _ in shown(status="running")) and shown(status="running")
    assert not any(studio for *_, studio in shown(source="other")) and all(studio for *_, studio in shown(source="studio"))
    every = ad_results.report(db, state, promoted, 28)
    assert every["content_count"] == len(every["content"]) <= ad_results.CONTENT_SHOWN


def test_content_by_platform_compares_each_platform_on_its_own(db, promoted):
    result = ad_results.report(db, policy(db), promoted, 28)
    grid = ad_results.content_matrix(result["content"], "website_clicks")
    assert [c["key"] for c in grid["columns"]] == ["facebook", "meta", "linkedin", "x", "tiktok"]
    rows = {row["group"]["title"]: row for row in grid["rows"]}
    built = rows["Built to spec, on schedule"]["cells"]
    assert set(built) == {"facebook", "linkedin", "x"}  # One cell per platform the content ran on.
    for key, cell in built.items():
        [ad] = cell["ads"]
        assert cell["value"] == ad["website_clicks"] and ad["platform"] == key
    # The same ad text made in several ads managers is one piece of content, each platform kept apart.
    [outside] = [row for title, row in rows.items() if title.startswith("Planning a remodel this spring?")]
    assert set(outside["cells"]) == {"meta", "linkedin", "tiktok"}
    assert all(len(cell["ads"]) == 1 for cell in outside["cells"].values())
    # Bars compare content within a platform's column; the largest fills it.
    for column in grid["columns"]:
        shares = [row["cells"][column["key"]]["share"] for row in grid["rows"] if column["key"] in row["cells"]]
        assert max(shares) in (0, 1)
    by_linkedin = ad_results.content_matrix(result["content"], "website_clicks", "linkedin")
    values = [row["cells"]["linkedin"]["value"] for row in by_linkedin["rows"] if "linkedin" in row["cells"]]
    assert values == sorted(values, reverse=True) and by_linkedin["sort"] == "linkedin"
    assert by_linkedin["columns"][2]["best"] == by_linkedin["rows"][0]["group"]["key"]
    # Leads count only for Studio ads; costs sort cheapest first.
    leads = ad_results.content_matrix(result["content"], "leads")
    cells = [cell for row in leads["rows"] for cell in row["cells"].values()]
    assert all(cell["value"] is None for cell in cells if cell["untracked"])
    assert any(cell["value"] for cell in cells if not cell["untracked"])
    cheap = ad_results.content_matrix(result["content"], "cost_per_website_click", "facebook")
    costs = [row["cells"]["facebook"]["value"] for row in cheap["rows"] if "facebook" in row["cells"]
             and row["cells"]["facebook"]["delivered"]]
    assert costs == sorted(costs)
    # Website clicks measure how well an ad does, so the grid opens on them.
    assert ad_results.content_matrix(result["content"], "nope", "nowhere")["metric"] == "website_clicks"


def test_pending_promotions_list_held_ones_first(db, promoted):
    from social.ads.promotions.promotion_content import recent_groups

    [group] = recent_groups(db)
    assert [job.status for job, *_ in group["pending"]] in (["held", "queued"], ["queued", "held"])
    assert group["held"] == 1 and group["title"] == "Basement finish, before and after"
    assert group["preview"]["url"].startswith(f"/posts/{group['post'].id}/media/")
    assert {p.platform for p in group["sources"].values()} == {"linkedin", "x"}


def test_promotions_and_pending_promotions_tabs(db, settings, promoted):
    with TestClient(create_app(settings)) as client:
        pending = client.get("/admin/ads?tab=pending").text
        for part in ('id="ads-pending"', "Basement finish, before and after", "Needs a correction", "Waiting to launch",
                     "Recheck after correction", 'class="content-thumb"'):
            assert part in pending, part
        assert 'id="ads-content"' not in pending
        # The side menu counts what's pending and says how many need a correction.
        assert re.search(r'tab=pending" aria-current=page>Pending promotions <span class="count">2<span class="visually-hidden">'
                         r' pending, 1 needs attention', pending)
        page = client.get("/admin/ads?tab=promotions").text
        assert 'href="/admin/ads?tab=pending">1 needs your attention</a>' in page and 'id="ads-pending"' not in page
        for part in ('id="ads-platforms"', 'id="ads-content"', 'id="ads-missing"',
                     "Built to spec, on schedule", "Studio post boosted in the ads manager",
                     "Made outside Studio", "Tour two finished homes this Saturday.", "not a registered line",
                     "In review", "No delivery in this period yet.", "Every figure for 3 ads", "Website clicks",
                     "Listing running ads failed: X ads returned HTTP 403.", "Download ad results CSV"):
            assert part in page, part
        assert 'class="content-thumb"' in page and "Facebook + Instagram" in page
        sorted_page = client.get("/admin/ads?tab=promotions&metric=website_clicks&sort=linkedin&expand=1").text
        assert 'aria-sort="descending"' in sorted_page and "<details open>" in sorted_page
        assert 'aria-current="true">Website clicks</a>' in sorted_page
        meta = client.get("/admin/ads?tab=promotions&platform=meta&source=other").text
        assert "Tour two finished homes this Saturday." in meta and "Built to spec, on schedule" not in meta
        assert "Clear filters" in meta
        assert client.get("/admin/ads?tab=promotions&platform=nope&status=x&source=y&metric=z").status_code == 200
        # The optimizer's own tabs keep to budgets, lines, experiments and the broad view.
        lines = client.get("/admin/ads?tab=lines").text
        assert 'id="ads-lines"' in lines and 'id="ads-content"' not in lines and 'id="ads-pending"' not in lines
        assert 'formaction="/api/ads/reports/ads.csv"' in client.get("/admin/ads?tab=downloads").text
        creative = client.get("/admin/ads?tab=automatic").text
        assert "Basement finish, before and after" not in creative and "tab=pending" in creative
        overview = client.get("/admin/ads?tab=overview&metric=website_clicks").text
        assert "Website clicks by platform" in overview and 'class="optimizer-tools"' in overview
        end = promoted - timedelta(days=1)
        start = end - timedelta(days=6)
        report = client.get("/api/ads/reports/ads.csv", params={"start": start, "end": end})
        assert report.status_code == 200
        rows = list(csv.DictReader(io.StringIO(report.text.lstrip("\ufeff"))))
        assert len(rows) == db.scalar(select(func.count()).select_from(PlatformAdDay).where(
            PlatformAdDay.day.between(start, end)))
        assert all(r["Website clicks"] != "" for r in rows if r["Network"] in {"meta", "linkedin", "x", "tiktok"})
        matched = [r for r in rows if r["Studio ad ID"]]
        assert matched and all(r["Studio post ID"] for r in matched)
        outside = [r for r in rows if r["Ad name"] == "Spring open house"]
        assert outside and all(not r["Advertising line ID"] and r["Ad set or campaign ID"] == "900" for r in outside)
        assert client.get("/api/ads/reports/ads.csv", params={"start": end, "end": promoted}).status_code == 422


def test_migration_keeps_per_ad_history_across_registrations(settings):
    cfg = Config("alembic.ini")
    engine = make_engine(settings.database_dsn)
    try:
        with patch("social.config.Settings", return_value=settings):
            command.upgrade(cfg, "6cfa642bdd36")
            with engine.begin() as conn, sessions(conn)() as db:
                bootstrap(db)
                c = MediaCampaign(name="Existing", brief={})
                db.add(c)
                db.flush()

                def line(key, deleted_at=None):
                    # Written as the table stood at that revision; the model has gained columns since.
                    conn.execute(text(
                        "INSERT INTO ad_lines (id,campaign_ids,platform,network,account,report_id,budget_id,"
                        "daily_cents,active,deleted_at,pool,location) VALUES (:id,:campaigns,'facebook','meta',"
                        "'100','9','9',900,true,:deleted_at,'core','')"
                    ), {"id": key, "campaigns": json.dumps([c.id]), "deleted_at": deleted_at})
                    return key

                # The same ad set, registered, deleted and registered again.
                old_id = line("line-old", "2026-11-01 00:00:00.000000")
                new_id = line("line-new")
                db.commit()
                for key, owner, remote in (("i-old", old_id, "77"), ("i-new", new_id, "77"), ("i-two", new_id, "78")):
                    conn.execute(text("INSERT INTO ad_items (id, line_id, remote_id, name) VALUES (:k, :l, :r, 'Ad')"),
                                 {"k": key, "l": owner, "r": remote})
                for key, d in (("i-old", "2026-11-01"), ("i-new", "2026-11-02"), ("i-two", "2026-11-02")):
                    conn.execute(text("INSERT INTO ad_item_days (item_id, day, spend, impressions, clicks, conversions)"
                                      " VALUES (:k, :d, 100, 10, 1, 0)"), {"k": key, "d": d})
                conn.execute(text("INSERT INTO ad_item_syncs (line_id, through) VALUES (:l, '2026-11-02')"),
                             {"l": new_id})
            command.upgrade(cfg, "head")
            command.check(cfg)
            with engine.connect() as conn:
                ads = conn.execute(text("SELECT remote_id, line_id, (SELECT COUNT(*) FROM platform_ad_days d"
                                        " WHERE d.ad_id = a.id) FROM platform_ads a ORDER BY remote_id")).all()
                assert ads == [("77", new_id, 2), ("78", new_id, 1)]
                assert conn.execute(text("SELECT network, account, through FROM ad_account_syncs")).one() == (
                    "meta", "100", "2026-11-02")
                assert not conn.exec_driver_sql("PRAGMA foreign_key_check").all()
            command.downgrade(cfg, "6cfa642bdd36")
            with engine.connect() as conn:
                assert conn.scalar(text("SELECT COUNT(*) FROM ad_item_days")) == 3
                assert conn.scalar(text("SELECT through FROM ad_item_syncs")) == "2026-11-02"
            command.upgrade(cfg, "head")
    finally:
        engine.dispose()
