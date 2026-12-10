"""What the ads-only platforms target: Studio reads each registered campaign's or ad group's targeting (who,
where, where its ads show and when they run) and each ad account's audiences on Google Ads, Microsoft
Advertising, Reddit and ChatGPT Ads, and searches their places and interests."""

import csv
import gzip
import io
import json
from datetime import timedelta

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from social.ads import authorization, targeting
from social.ads.data import LineInput, policy, register
from social.ads.models import AdTarget
from social.db import now

WEEKDAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY")
READS = ("/googleAds:search", "/QueryByIds", "/QueryByCampaignId", "/Query", "/geolocations_validations",
         "geoTargetConstants:suggest")


class Platforms:
    """Google Ads, Microsoft Advertising, Reddit and ChatGPT Ads, as far as Studio reads targeting from them."""

    def __init__(self):
        self.sent = []
        self.refuse = set()

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.answer))

    def answer(self, request):
        path = request.url.path
        if request.method != "GET" and not path.endswith(READS):
            self.sent.append(request)
        if any(part in path for part in self.refuse):
            return httpx.Response(403, json={})
        body = json.loads(request.content) if request.content else {}
        found = {
            "googleads.googleapis.com": self.google, "campaign.api.bingads.microsoft.com": self.microsoft,
            "clientcenter.api.bingads.microsoft.com": self.microsoft, "ads-api.reddit.com": self.reddit,
            "api.ads.openai.com": self.chatgpt, "download.example.test": self.download,
        }[request.url.host](path, dict(request.url.params), body)
        return found if isinstance(found, httpx.Response) else httpx.Response(200, json=found) if found is not None \
            else httpx.Response(404)

    def google(self, path, query, body):
        if path == "/v26/geoTargetConstants:suggest":
            assert body["locationNames"] == {"names": ["chicago"]}
            return {"geoTargetConstantSuggestions": [{"geoTargetConstant": {
                "id": "1016367", "name": "Chicago", "canonicalName": "Chicago,Illinois,United States", "targetType": "City"}}]}
        assert path == "/v26/customers/1234567890/googleAds:search"
        text = body["query"]
        source = text.split(" FROM ")[1].split()[0]
        if source == "user_list":
            return {"results": [
                {"userList": {"id": "11", "name": "Quote requests", "type": "CRM_BASED", "sizeForSearch": "12000",
                              "sizeForDisplay": "9000", "eligibleForSearch": True, "accountUserListStatus": "ENABLED"}},
                {"userList": {"id": "12", "name": "Old visitors", "type": "RULE_BASED", "sizeForSearch": "0",
                              "eligibleForSearch": False, "accountUserListStatus": "DISABLED"}}]}
        if source == "custom_audience":
            return {"results": [{"customAudience": {"id": "21", "name": "Searches for remodels", "type": "SEARCH",
                                                    "status": "ENABLED"}}]}
        if source == "combined_audience":
            return {}
        if source == "campaign" and "campaign.start_date," in text:
            return httpx.Response(400, json={})  # This version names the dates differently.
        if source == "campaign" and "start_date_time" in text:
            return {"results": [{"campaign": {"startDateTime": "2026-01-01 00:00:00", "endDateTime": "2027-02-28 23:59:59"}}]}
        if source == "campaign":
            return {"results": [{"customer": {"timeZone": "America/Chicago"}, "campaign": {
                "id": "42", "advertisingChannelType": "SEARCH",
                "networkSettings": {"targetGoogleSearch": True, "targetSearchNetwork": True, "targetContentNetwork": False},
                "geoTargetTypeSetting": {"positiveGeoTargetType": "PRESENCE_OR_INTEREST"}}}]}
        if source == "campaign_criterion":
            return {"results": [{"campaignCriterion": c} for c in [
                {"type": "LOCATION", "displayName": "Chicago", "location": {"geoTargetConstant": "geoTargetConstants/1016367"}},
                {"type": "LOCATION", "location": {"geoTargetConstant": "geoTargetConstants/21137"}},
                {"type": "PROXIMITY", "displayName": "123 Main St, Evanston", "proximity": {"radius": 10, "radiusUnits": "MILES"}},
                {"type": "LANGUAGE", "displayName": "English"},
                *[{"type": "AD_SCHEDULE", "adSchedule": {"dayOfWeek": day, "startHour": 8, "startMinute": "ZERO",
                                                         "endHour": 18, "endMinute": "ZERO"}} for day in WEEKDAYS],
                {"type": "DEVICE", "bidModifier": 0, "device": {"type": "TABLET"}},
                {"type": "DEVICE", "bidModifier": 1.2, "device": {"type": "MOBILE"}},
                {"type": "KEYWORD", "negative": True, "keyword": {"text": "free", "matchType": "BROAD"}},
            ]]}
        if source == "ad_group_criterion":
            observed = {"id": "7", "targetingSetting": {"targetRestrictions": [{"targetingDimension": "AUDIENCE",
                                                                                "bidOnly": True}]}}
            return {"results": [
                {"adGroup": {"id": "7"}, "adGroupCriterion": {"type": "KEYWORD", "keyword": {"text": "kitchen remodel",
                                                                                             "matchType": "PHRASE"}}},
                {"adGroup": {"id": "7"}, "adGroupCriterion": {"type": "KEYWORD", "keyword": {"text": "contractor near me",
                                                                                             "matchType": "EXACT"}}},
                {"adGroup": {"id": "7"}, "adGroupCriterion": {"type": "KEYWORD", "negative": True,
                                                              "keyword": {"text": "jobs", "matchType": "BROAD"}}},
                {"adGroup": observed, "adGroupCriterion": {"type": "USER_LIST", "displayName": "Quote requests"}},
                {"adGroup": {"id": "7"}, "adGroupCriterion": {"type": "AGE_RANGE", "negative": True,
                                                              "ageRange": {"type": "AGE_RANGE_18_24"}}}]}
        if source == "geo_target_constant":
            assert "IN (21137)" in text
            return {"results": [{"geoTargetConstant": {"id": "21137", "canonicalName": "Illinois,United States",
                                                       "targetType": "State"}}]}
        if source == "user_interest":
            assert "LIKE '%kitchen%'" in text
            return {"results": [{"userInterest": {"userInterestId": "80432", "name": "Home & Garden/Kitchen",
                                                  "taxonomyType": "IN_MARKET"}}]}
        return None

    def microsoft(self, path, query, body):
        path = path.removeprefix("/CampaignManagement/v13")
        if path == "/CustomerManagement/v13/Account/Query":
            return {"Account": {"Id": 120, "CurrencyCode": "USD", "ParentCustomerId": 9}}
        if path == "/Audiences/QueryByIds":
            return {"Audiences": {
                "RemarketingList": [{"Id": 301, "Name": "Site visitors 30 days", "SearchSize": 5200}],
                "CustomerList": [{"Id": 302, "Name": "Quote requests", "SearchSize": 120}],
            }.get(body["Type"], [])}
        if path == "/Campaigns/QueryByIds":
            assert body["CampaignIds"] == [42]
            return {"Campaigns": [{"Id": 42, "Languages": ["English"], "TimeZone": "CentralTimeUSCanada"}]}
        if path == "/CampaignCriterions/QueryByIds":
            def c(criterion, multiplier=None, negative=False):
                return {"Type": "NegativeCampaignCriterion" if negative else "BiddableCampaignCriterion",
                        "Criterion": criterion, "CriterionBid": {"Type": "BidMultiplier", "Multiplier": multiplier}}

            return {"CampaignCriterions": {
                "Location": [c({"LocationId": 190, "DisplayName": "United States"}), c({"LocationId": 5544}, negative=True)],
                "LocationIntent": [c({"IntentOption": "PeopleIn"})],
                "DayTime": [c({"Day": day.capitalize(), "FromHour": 8, "FromMinute": "Zero", "ToHour": 18,
                               "ToMinute": "Zero"}) for day in WEEKDAYS],
                "Device": [c({"DeviceName": "Computers"}, 0), c({"DeviceName": "Smartphones"}, 15),
                           c({"DeviceName": "Tablets"}, -100)],
                "Age": [c({"AgeRange": "EighteenToTwentyFour"}, -100)],
            }.get(body["CriterionType"], [])}
        if path == "/AdGroups/QueryByCampaignId":
            return {"AdGroups": [{"Id": 77, "Status": "Active", "Network": "OwnedAndOperatedAndSyndicatedSearch",
                                  "StartDate": {"Day": 1, "Month": 1, "Year": 2026}, "EndDate": None,
                                  "Settings": [{"Type": "TargetSetting", "Details": [
                                      {"CriterionTypeGroup": "Audience", "TargetAndBid": True}]}]}]}
        if path == "/AdGroupCriterions/QueryByIds":
            assert body["AdGroupId"] == 77
            return {"AdGroupCriterions": {
                "RemarketingList": [{"Type": "BiddableAdGroupCriterion", "Criterion": {"AudienceId": 301}}],
                "CustomerList": [{"Type": "NegativeAdGroupCriterion", "Criterion": {"AudienceId": 302}}],
            }.get(body["CriterionType"], [])}
        if path == "/GeoLocationsFileUrl/Query":
            return {"FileUrl": "https://download.example.test/geo.csv.gz"}
        return None

    def download(self, path, query, body):
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerows([["Location Id", "Bing Display Name", "Location Type", "Status"],
                          [190, "United States", "Country", "Active"],
                          [99999, "Chicago Heights|Illinois|United States", "City", "Active"],
                          [71996, "Chicago|Illinois|United States", "City", "Active"],
                          [12, "Old Chicago|Illinois|United States", "City", "Deprecated"]])
        return httpx.Response(200, content=gzip.compress(out.getvalue().encode()))

    def reddit(self, path, query, body):
        path = path.removeprefix("/api/v3")
        if path == "/ad_groups/13":
            return {"data": {
                "id": "13", "ad_account_id": "a2_test", "start_time": "2026-01-01T00:00:00Z", "end_time": None,
                "schedule": [{"start_day": day, "start_hour": 9, "end_day": day, "end_hour": 17} for day in range(1, 6)],
                "targeting": {"geolocations": ["US", "US-IL"], "excluded_geolocations": ["US-AK"],
                              "communities": ["HomeImprovement", "DIY"], "interests": ["home_v2"],
                              "keywords": ["kitchen remodel"], "custom_audience_ids": ["ca1"], "languages": ["en"],
                              "locations": ["FEED"], "platforms": ["MOBILE_NATIVE", "DESKTOP"], "expand_targeting": True}}}
        if path == "/targeting/geolocations_validations":
            assert sorted(body["data"]["geolocation_ids"]) == ["US", "US-AK", "US-IL"]
            return {"data": [{"geolocation": {"id": "US", "name": "United States", "country": "US"}},
                             {"geolocation": {"id": "US-IL", "name": "Illinois", "country": "US", "region": "IL"}},
                             {"geolocation": {"id": "US-AK", "name": "Alaska", "country": "US", "region": "AK"}}]}
        if path == "/targeting/interests":
            return {"data": [{"id": "home_v2", "name": "Home & Garden", "category": "Lifestyle"},
                             {"id": "cars_v2", "name": "Cars", "category": "Autos"}]}
        if path == "/ad_accounts/a2_test/custom_audiences":
            if query.get("page.token") != "2":
                return {"data": [{"id": "ca1", "name": "Site visitors", "type": "PIXEL_RETARGETING", "status": "VALID",
                                  "size_range_lower": 10000}],
                        "pagination": {"next_url": "https://ads-api.reddit.com/api/v3/ad_accounts/a2_test/custom_audiences"
                                                   "?page.token=2"}}
            return {"data": [{"id": "ca2", "name": "Upload", "type": "CUSTOMER_LIST", "status": "PENDING"}],
                    "pagination": {}}
        if path == "/targeting/communities/search":
            return {"data": [{"id": "t5_2r", "name": "HomeImprovement", "subscriber_count": 1500000}]}
        if path == "/targeting/geolocations":
            return {"data": [{"id": "US-IL-chicago", "name": "Chicago", "country": "US", "region": "IL"}]}
        return None

    def chatgpt(self, path, query, body):
        path = path.removeprefix("/v1")
        if path == "/campaigns/42":
            return {"id": "42", "status": "active", "start_time": 1767225600, "end_time": None, "targeting": {
                "locations": {"countries": ["US"], "include": [{"id": "geo_chi", "name": "Chicago"}]},
                "excluded_locations": {"include": [{"id": "geo_ak", "name": "Alaska"}]},
                "custom_audiences": {"ids": ["aud_1"]}, "platforms": {"included": ["ios_app", "web"]}}}
        if path == "/custom_audiences":
            return {"data": [{"id": "aud_1", "name": "Customers", "status": "ready",
                              "matched_user_count_range": {"lower_bound": 30000, "upper_bound": 40000}},
                             {"id": "aud_2", "name": "Newsletter", "status": "processing"}], "has_more": False}
        if path == "/geo_lookup/search":
            return {"results": [{"id": "geo_chi", "name": "Chicago", "canonical_name": "Chicago, Illinois, United States",
                                 "type": "city"}]}
        return None


@pytest.fixture
def ads(db, settings):
    settings.ads_enabled = True
    settings.openai_ads_api_key = SecretStr("advertiser-key")
    settings.microsoft_ads_developer_token = SecretStr("ms-developer-token")
    settings.reddit_ads_user_agent = "web:studio-tests:1.0 (by /u/fixture)"
    settings.app_base_url = "https://studio.example.test"
    for network in ("google", "microsoft", "reddit"):
        setattr(settings, network + "_ads_client_id", "test-client")
        setattr(settings, network + "_ads_client_secret", SecretStr("test-secret"))
        authorization.save_authorization(
            db, settings, {"access_token": "advertiser-key", "expires_in": 3600, "refresh_token": "renew"},
            network + "_ads")
    state = policy(db)
    state.started, state.mode = now().date() - timedelta(days=21), "managed"
    db.commit()

    def line(platform, account, report):
        made = register(db, LineInput(platform=platform, account=account, report_id=report, budget_id=report,
                                      daily_cents=1500, currency="USD"), "admin")
        db.commit()
        return made

    return line


def read(db, settings, api):
    with api.client() as client:
        return {key: targeting.sync_account(db, settings, lines, client) for key, lines in targeting.accounts(db).items()}


def held(db, network):
    return {t.name: t for t in db.scalars(select(AdTarget).where(AdTarget.network == network,
                                                                  AdTarget.kind.in_(targeting.ACCOUNT_KINDS)))}


def test_reads_a_google_campaigns_targeting_schedule_and_the_accounts_audiences(db, settings, ads):
    line = ads("google", "1234567890", "42")
    api = Platforms()
    assert read(db, settings, api) == {("google", "1234567890"): []} and not api.sent
    db.refresh(line)
    seen = line.targeting
    assert seen["places"] == ["Chicago", "Illinois,United States", "Within 10 miles of 123 Main St, Evanston"]
    assert seen["who"] == ["Ages: not 18–24", "Languages: English",
                           "Keywords: “kitchen remodel”, [contractor near me]",
                           "Excludes searches with 2 negative keywords",
                           "Observes audiences (bids only): Quote requests"]
    assert seen["placements"] == ["Google Search", "Google search partners", "not on tablets"]
    assert seen["schedule"] == ["Until 2027-02-28", "Runs Mon–Fri 08:00–18:00 (America/Chicago)"]
    assert seen["notes"] == ["Also reaches people searching for or interested in these places, not only people in them.",
                             "Bid adjustments: +20% on phones."]
    audiences = held(db, "google")
    assert audiences["Quote requests"].usable and audiences["Quote requests"].size == 12000
    assert audiences["Quote requests"].remote_id == "userLists/11"
    assert not audiences["Old visitors"].usable
    assert audiences["Searches for remodels"].detail == "Custom segment"
    learned = db.scalar(select(AdTarget).where(AdTarget.network == "google", AdTarget.remote_id == "21137"))
    assert learned.name == "Illinois,United States" and learned.account == ""


def test_reads_a_microsoft_campaigns_targeting_and_the_accounts_audiences(db, settings, ads):
    line = ads("microsoft", "120", "42")
    api = Platforms()
    assert read(db, settings, api) == {("microsoft", "120"): []} and not api.sent
    db.refresh(line)
    seen = line.targeting
    assert seen["places"] == ["United States"]
    assert seen["who"] == ["Ages: not 18–24", "Languages: English", "Audiences: Site visitors 30 days",
                           "not audiences: Quote requests", "not in Location 5544"]
    assert seen["placements"] == ["Microsoft Bing, Yahoo and AOL search, and search partners", "not on tablets"]
    assert seen["schedule"] == ["Runs Mon–Fri 08:00–18:00 (Central Time US & Canada)"]
    assert seen["notes"][0] == "Bid adjustments: +15% on smartphones."
    audiences = held(db, "microsoft")
    assert audiences["Site visitors 30 days"].usable and audiences["Site visitors 30 days"].size == 5200
    assert not audiences["Quote requests"].usable  # Customer lists serve from 300 people.


def test_reads_a_reddit_ad_groups_targeting_schedule_and_every_page_of_audiences(db, settings, ads):
    line = ads("reddit", "a2_test", "13")
    api = Platforms()
    assert read(db, settings, api) == {("reddit", "a2_test"): []} and not api.sent
    db.refresh(line)
    seen = line.targeting
    assert seen["places"] == ["United States", "Illinois"]
    assert seen["who"] == ["Languages: EN", "Communities: r/HomeImprovement, r/DIY", "Interests: Home & Garden",
                           "Keywords: kitchen remodel", "Audiences: Site visitors", "not in Alaska"]
    assert seen["placements"] == ["Reddit feeds", "on the Reddit apps, desktop"]
    assert seen["schedule"] == ["Runs Mon–Fri 09:00–17:00 (the ad account's time)"]
    assert "targeting expansion is on" in seen["notes"][0]
    audiences = held(db, "reddit")
    assert audiences["Site visitors"].usable and audiences["Site visitors"].detail == "Website visitors"
    assert not audiences["Upload"].usable


def test_reads_a_chatgpt_campaigns_targeting_and_its_customer_lists(db, settings, ads):
    line = ads("chatgpt", "adacct_1", "42")
    api = Platforms()
    assert read(db, settings, api) == {("chatgpt", "adacct_1"): []} and not api.sent
    db.refresh(line)
    seen = line.targeting
    assert seen["places"] == ["US", "Chicago"]
    assert seen["who"] == ["Audiences: Customers", "not in Alaska"]
    assert seen["placements"] == ["the ChatGPT iPhone app", "ChatGPT on the web"]
    audiences = held(db, "chatgpt")
    assert audiences["Customers"].usable and audiences["Customers"].size == 30000
    assert not audiences["Newsletter"].usable


def test_an_account_that_wont_share_audiences_still_has_its_lines_read(db, settings, ads):
    line = ads("reddit", "a2_test", "13")
    api = Platforms()
    api.refuse = {"/custom_audiences"}
    problems = read(db, settings, api)[("reddit", "a2_test")]
    assert len(problems) == 1 and problems[0].startswith("Custom audiences: Reddit Ads rejected GET")
    db.refresh(line)
    assert line.targeting["places"] == ["United States", "Illinois"]


def test_searches_places_communities_and_interests_on_the_ads_only_platforms(db, settings, ads):
    ads("google", "1234567890", "42")
    ads("microsoft", "120", "42")
    ads("reddit", "a2_test", "13")
    ads("chatgpt", "adacct_1", "42")
    api = Platforms()

    def found(platform, kind, query):
        with api.client() as client:
            return [(t.kind, t.remote_id, t.name, t.detail)
                    for t in targeting.search(db, settings, client, platform, kind, query)]

    assert found("google", "location", "chicago") == [("location", "1016367", "Chicago,Illinois,United States", "City")]
    assert found("youtube", "interest", "kitchen") == [("interest", "80432", "Home & Garden/Kitchen", "In market")]
    assert found("microsoft", "location", "chicago") == [
        ("location", "71996", "Chicago, Illinois, United States", "City"),
        ("location", "99999", "Chicago Heights, Illinois, United States", "City")]
    assert found("reddit", "community", "kitchen") == [("community", "HomeImprovement", "r/HomeImprovement",
                                                         "1,500,000 members")]
    assert found("reddit", "location", "chicago") == [("location", "US-IL-chicago", "Chicago", "IL, US")]
    assert found("reddit", "interest", "garden") == [("interest", "home_v2", "Home & Garden", "Lifestyle")]
    assert found("chatgpt", "location", "chicago") == [("location", "geo_chi", "Chicago, Illinois, United States", "City")]
    assert not api.sent
    with pytest.raises(ValueError, match="Microsoft Advertising: location"):
        found("microsoft", "interest", "kitchen")
