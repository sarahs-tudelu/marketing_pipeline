"""What the other social ad platforms target: Studio reads each registered line's targeting (who, where,
where its ads show and when they run) and each ad account's audiences on Pinterest, X and TikTok, as it
does on Meta and LinkedIn. Google, Microsoft, Reddit and ChatGPT Ads are in test_campaign_targeting."""

import json
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from social.ads import targeting
from social.ads.data import LineInput, policy, register
from social.ads.models import AdAccountSync, AdTarget
from social.db import now


class Platforms:
    """The ad platforms' APIs, as far as Studio reads targeting from them."""

    def __init__(self):
        self.sent = []
        self.refuse = set()  # Paths that answer 403

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.answer))

    def answer(self, request):
        path = request.url.path
        if request.method != "GET" and not path.endswith(("/targeting/info/", "/targeting/search/")):
            self.sent.append(request)
        if any(part in path for part in self.refuse):
            return httpx.Response(403, json={})
        query = {key: values[0] for key, values in parse_qs(request.url.query.decode()).items()}
        if request.content:
            query |= json.loads(request.content)
        host = request.url.host
        if host == "api.pinterest.com":
            return self.pinterest(path.removeprefix("/v5"), query)
        if host == "ads-api.x.com":
            return self.x(path.removeprefix("/12"), query)
        if host == "business-api.tiktok.com":
            found = self.tiktok(path.removeprefix("/open_api/v1.3"), query)
            return httpx.Response(200, json={"code": 0, "data": found}) if found is not None else httpx.Response(404)
        return httpx.Response(404)

    def x(self, path, query):
        if path == "/accounts/18ce54/line_items/4n7q":
            return httpx.Response(200, json={"data": {
                "id": "4n7q", "campaign_id": "8f2k", "placements": ["TWITTER_TIMELINE", "TWITTER_SEARCH"],
                "start_time": "2026-01-01T00:00:00Z", "end_time": "2027-03-01T00:00:00Z", "audience_expansion": "EXPANDED"}})
        if path == "/accounts/18ce54/targeting_criteria":
            assert query["line_item_ids"] == "4n7q"

            def c(kind, name, value=None, operator="EQ", **extra):
                return {"line_item_id": "4n7q", "targeting_type": kind, "name": name, "targeting_value": value or name,
                        "operator_type": operator} | extra

            return httpx.Response(200, json={"data": [
                c("LOCATION", "United States", "96683cc9126741d1"), c("LOCATION", "Alaska", "a1", "NE"),
                c("GENDER", "Female", "2"), c("LANGUAGE", "English", "en"), c("INTEREST", "Home and garden", "1101"),
                c("PHRASE_KEYWORD", "kitchen remodel"), c("BROAD_KEYWORD", "contractor", operator="NE"),
                c("CUSTOM_AUDIENCE", "Site visitors", "1a"), c("PLATFORM", "iOS", "0"),
                c("INTEREST", "Cats", "1201", deleted=True)], "next_cursor": None})
        if path == "/accounts/18ce54/custom_audiences":
            return httpx.Response(200, json={"data": [
                {"id": "1a", "name": "Site visitors", "audience_type": "WEB", "audience_size": 51000, "targetable": True},
                {"id": "1b", "name": "CRM list", "audience_type": "CRM", "audience_size": None, "targetable": False},
                {"id": "1c", "name": "Old list", "audience_type": "CRM", "deleted": True}], "next_cursor": None})
        if path == "/targeting_criteria/locations":
            return httpx.Response(200, json={"data": [{"name": "Chicago, IL, USA", "country_code": "US",
                                                       "location_type": "CITIES", "targeting_value": "3e8d"}]})
        return httpx.Response(404)

    def tiktok(self, path, query):
        weekdays = "0" * 16 + "1" * 20 + "0" * 12  # 08:00 to 18:00
        if path == "/adgroup/get/":
            assert json.loads(query["filtering"]) == {"adgroup_ids": ["1790"]}
            return {"list": [{
                "adgroup_id": "1790", "campaign_id": "1780", "location_ids": ["6252001", "4887398"],
                "age_groups": ["AGE_25_34", "AGE_35_44"], "gender": "GENDER_UNLIMITED", "languages": ["en"],
                "interest_category_ids": ["15"], "interest_keyword_ids": ["99"], "audience_ids": ["555"],
                "placement_type": "PLACEMENT_TYPE_NORMAL", "placements": ["PLACEMENT_TIKTOK"],
                "search_result_enabled": True, "operating_systems": ["IOS"], "schedule_type": "SCHEDULE_START_END",
                "schedule_start_time": "2026-01-01 00:00:00", "schedule_end_time": "2027-06-30 23:59:59",
                "dayparting": weekdays * 5 + "0" * 96}]}
        if path == "/campaign/get/":
            return {"list": [{"campaign_id": "1780", "objective_type": "TRAFFIC"}]}
        if path == "/tool/targeting/info/":
            assert query["scene"] == "GEO" and query["objective_type"] == "TRAFFIC"
            return {"targeting_tag_list": [{"name": "United States", "geo": {"geo_id": "6252001", "geo_type": "COUNTRY"}},
                                           {"name": "Chicago", "geo": {"geo_id": "4887398", "geo_type": "CITY"}}]}
        if path == "/tool/interest_category/":
            return {"interest_categories": [{"interest_category_id": "15", "interest_category_name": "Home Improvement"}]}
        if path == "/tool/interest_keyword/get/":
            return {"keywords": [{"keyword_id": "99", "keyword": "kitchen ideas"}]}
        if path == "/dmp/custom_audience/list/":
            return {"list": [{"audience_id": "555", "name": "Site visitors", "audience_type": "Website Audience",
                              "cover_num": 42000, "is_valid": True},
                             {"audience_id": "556", "name": "Fresh upload", "audience_type": "Customer File Audience",
                              "cover_num": 0, "is_valid": False}], "page_info": {"page": 1, "total_page": 1}}
        if path == "/targeting/search/":
            return {"general_interest": {"search_result": {"kitchen": [{"id": "15", "name": "Home Improvement", "level": 2}]}}}
        if path == "/tool/targeting/search/":
            assert query["keywords"] == ["chicago"] and query["search_type"] == "FUZZY_SEARCH"
            return {"targeting_tag_list": [{"name": "Chicago", "geo": {"geo_id": "4887398", "geo_type": "CITY",
                                                                        "description": "Illinois, United States"}}]}
        return None

    def pinterest(self, path, query):
        if path == "/ad_accounts/549":
            return httpx.Response(200, json={"id": "549", "currency": "USD"})
        if path == "/ad_accounts/549/ad_groups/2680":
            return httpx.Response(200, json={
                "id": "2680", "ad_account_id": "549", "campaign_id": "626", "status": "ACTIVE",
                "budget_type": "DAILY", "budget_in_micro_currency": 15_000_000, "placement_group": "SEARCH",
                "auto_targeting_enabled": True, "start_time": 1767225600, "end_time": 1798761600,
                "targeting_spec": {"LOCATION": ["US", "602"], "GEO_EXCLUDE": ["US-AK"], "MINIMUM_AGE": ["25"],
                                   "MAXIMUM_AGE": ["54"], "GENDER": ["female"], "INTEREST": ["9284"],
                                   "AUDIENCE_INCLUDE": ["2542"], "APPTYPE": ["iphone", "android_mobile"],
                                   "LOCALE": ["en"]}})
        if path == "/ad_accounts/549/keywords":
            assert query["ad_group_id"] == "2680"
            return httpx.Response(200, json={"items": [
                {"value": "kitchen remodel", "match_type": "BROAD"},
                {"value": "contractor", "match_type": "EXACT"},
                {"value": "diy", "match_type": "BROAD_NEGATIVE"}], "bookmark": None})
        if path == "/ad_accounts/549/audiences":
            if not query.get("bookmark"):
                return httpx.Response(200, json={"items": [
                    {"id": "2542", "name": "Kitchen planners", "audience_type": "ENGAGEMENT", "size": 81000,
                     "status": "READY"}], "bookmark": "next"})
            return httpx.Response(200, json={"items": [
                {"id": "2543", "name": "Quote requests", "audience_type": "CUSTOMER_LIST", "size": 60,
                 "status": "TOO_SMALL"}], "bookmark": None})
        if path == "/resources/targeting/LOCATION":
            return httpx.Response(200, json=[{"US": "United States", "602": "U.S.: Chicago", "CA": "Canada"}])
        if path == "/resources/targeting/GEO":
            return httpx.Response(200, json=[{"US-AK": "Alaska", "US-IL": "Illinois"}])
        if path == "/resources/targeting/interests/9284":
            return httpx.Response(200, json={"id": "9284", "name": "Home renovation", "level": 2})
        return httpx.Response(404)


@pytest.fixture
def ads(db, settings, connect_x_ads):
    settings.ads_enabled = True
    settings.ads_pinterest_token = settings.ads_tiktok_token = SecretStr("test")
    connect_x_ads()
    state = policy(db)
    state.started, state.mode = now().date() - timedelta(days=21), "managed"
    db.commit()

    def line(platform, account, report, budget=None, **extra):
        return register(db, LineInput(platform=platform, account=account, report_id=report, budget_id=budget or report,
                                      daily_cents=1500, currency="USD", **extra), "admin")

    return line


def read(db, settings, api):
    with api.client() as client:
        return {key: targeting.sync_account(db, settings, lines, client) for key, lines in targeting.accounts(db).items()}


def held(db, network):
    return {t.name: t for t in db.scalars(select(AdTarget).where(AdTarget.network == network,
                                                                  AdTarget.kind.in_(targeting.ACCOUNT_KINDS)))}


def test_reads_a_pinterest_ad_groups_targeting_and_the_accounts_audiences(db, settings, ads):
    line = ads("pinterest", "549", "2680")
    db.commit()
    api = Platforms()
    problems = read(db, settings, api)
    assert problems == {("pinterest", "549"): []} and not api.sent  # Reading changes nothing.
    db.refresh(line)
    seen = line.targeting
    assert seen["places"] == ["United States", "U.S.: Chicago"]
    assert seen["who"] == ["Ages 25–54", "Women", "Languages: EN", "Interests: Home renovation",
                           "Keywords: kitchen remodel, contractor (exact)", "Audiences: Kitchen planners",
                           "not in Alaska"]
    assert seen["placements"] == ["Pinterest search results", "on iPhone, Android phones"]
    assert seen["schedule"] == ["Until 2027-01-01"] or seen["schedule"] == ["From 2026-01-01 to 2027-01-01"]
    assert "Performance+ targeting is on" in seen["notes"][0]
    assert seen["summary"].startswith("United States, U.S.: Chicago · Ages 25–54; and Women")
    audiences = held(db, "pinterest")
    assert audiences["Kitchen planners"].usable and audiences["Kitchen planners"].size == 81000
    assert audiences["Kitchen planners"].detail == "Engaged with your Pins"
    assert not audiences["Quote requests"].usable  # Too small to target yet
    # The names Studio learned are kept, so the next read doesn't ask again.
    options = {t.remote_id: t.name for t in db.scalars(select(AdTarget).where(AdTarget.network == "pinterest",
                                                                               AdTarget.account == ""))}
    assert options == {"US": "United States", "602": "U.S.: Chicago", "US-AK": "Alaska", "9284": "Home renovation"}
    assert db.get(AdAccountSync, ("pinterest", "549")).audiences_error == ""


def test_a_pinterest_account_that_wont_share_its_audiences_still_has_its_lines_read(db, settings, ads):
    line = ads("pinterest", "549", "2680")
    db.commit()
    api = Platforms()
    api.refuse = {"/audiences"}
    problems = read(db, settings, api)
    assert problems[("pinterest", "549")] == ["Audiences: pinterest ads returned HTTP 403."]
    db.refresh(line)
    assert line.targeting["places"] == ["United States", "U.S.: Chicago"]
    assert "Audiences: pinterest ads returned HTTP 403." in db.get(AdAccountSync, ("pinterest", "549")).audiences_error


def test_searches_pinterests_places_by_name(db, settings, ads):
    ads("pinterest", "549", "2680")
    db.commit()
    api = Platforms()
    with api.client() as client:
        found = targeting.search(db, settings, client, "pinterest", "location", "chicago")
    assert [(t.remote_id, t.name, t.detail) for t in found] == [("602", "U.S.: Chicago", "Location")]
    with api.client() as client, pytest.raises(ValueError, match="Pinterest: location"):
        targeting.search(db, settings, client, "pinterest", "interest", "kitchens")


def test_the_weekly_review_sees_pinterest_targeting_and_why_it_cant_create_a_line_yet(db, settings, ads):
    ads("pinterest", "549", "2680")
    db.commit()
    read(db, settings, Platforms())
    seen = targeting.overview(db, settings, "pinterest", now().date())
    assert seen["lines"][0]["targets"].startswith("United States, U.S.: Chicago")
    assert [a["name"] for a in seen["custom_audiences"]] == ["Kitchen planners", "Quote requests"]
    assert seen["search_kinds"] == ["location"] and not seen["can_create_lines"]
    assert seen["why_not"] == "Ad writes are off in this Studio." and json.dumps(seen)


def test_reads_an_x_line_items_targeting_and_the_accounts_audiences(db, settings, ads):
    line = ads("x", "18ce54", "4n7q", "8f2k")
    db.commit()
    api = Platforms()
    assert read(db, settings, api) == {("x", "18ce54"): []} and not api.sent
    db.refresh(line)
    seen = line.targeting
    assert seen["places"] == ["United States"]
    assert seen["who"] == ["Women", "Languages: English", "Interests: Home and garden", "Keywords: “kitchen remodel”",
                           "not keywords: contractor", "Audiences: Site visitors", "not in Alaska"]
    assert seen["placements"] == ["X home timelines", "X search results", "on iOS"]
    assert seen["schedule"] == ["Until 2027-03-01"]
    assert "audience expansion is on" in seen["notes"][0]
    audiences = held(db, "x")
    assert set(audiences) == {"Site visitors", "CRM list"}
    assert audiences["Site visitors"].usable and audiences["Site visitors"].size == 51000
    assert not audiences["CRM list"].usable


def test_an_x_app_without_audience_access_still_has_its_lines_read(db, settings, ads):
    line = ads("x", "18ce54", "4n7q", "8f2k")
    db.commit()
    api = Platforms()
    api.refuse = {"/custom_audiences"}
    problems = read(db, settings, api)[("x", "18ce54")]
    assert len(problems) == 1 and "Custom Audiences access" in problems[0]
    db.refresh(line)
    assert line.targeting["places"] == ["United States"]


def test_reads_a_tiktok_ad_groups_targeting_schedule_and_the_accounts_audiences(db, settings, ads):
    line = ads("tiktok", "7001", "1790")
    db.commit()
    api = Platforms()
    assert read(db, settings, api) == {("tiktok", "7001"): []} and not api.sent
    db.refresh(line)
    seen = line.targeting
    assert seen["places"] == ["United States", "Chicago"]
    assert seen["who"] == ["Ages 25–34, 35–44", "Languages: EN", "Interests: Home Improvement",
                           "Interest keywords: kitchen ideas", "Audiences: Site visitors"]
    assert seen["placements"] == ["TikTok", "TikTok search results", "iOS only"]
    assert seen["schedule"] == ["Until 2027-06-30", "Runs Mon–Fri 08:00–18:00"]
    audiences = held(db, "tiktok")
    assert audiences["Site visitors"].usable and audiences["Site visitors"].size == 42000
    assert not audiences["Fresh upload"].usable
    options = {(t.kind, t.remote_id): t.name for t in db.scalars(select(AdTarget).where(
        AdTarget.network == "tiktok", AdTarget.account == ""))}
    assert options == {("location", "6252001"): "United States", ("location", "4887398"): "Chicago",
                       ("interest", "15"): "Home Improvement", ("interest_keyword", "99"): "kitchen ideas"}


def test_searches_x_and_tiktok_places_and_interests(db, settings, ads):
    ads("x", "18ce54", "4n7q", "8f2k")
    ads("tiktok", "7001", "1790")
    db.commit()
    api = Platforms()
    with api.client() as client:
        x_places = targeting.search(db, settings, client, "x", "location", "chicago")
        tiktok_places = targeting.search(db, settings, client, "tiktok", "location", "chicago")
        tiktok_interests = targeting.search(db, settings, client, "tiktok", "interest", "kitchen")
    assert [(t.remote_id, t.name, t.detail) for t in x_places] == [("3e8d", "Chicago, IL, USA", "Cities · US")]
    assert [(t.remote_id, t.name, t.detail) for t in tiktok_places] == [
        ("4887398", "Chicago", "City · Illinois, United States")]
    assert [(t.kind, t.remote_id, t.name) for t in tiktok_interests] == [("interest", "15", "Home Improvement")]
    assert not api.sent
