"""Test lines on Google Ads, ChatGPT Ads and Reddit: Studio copies a registered campaign or ad group with who
or where replaced, creates it paused with its own daily budget, reads it back, registers it inactive and turns
it on while it holds no ads, as it does on Meta and LinkedIn."""

import json
import re

import httpx
import pytest
from sqlalchemy import select

from social.ads import line_status, targeting
from social.ads.data import policy
from social.ads.models import AdLine, AdLineRequest, AdTarget
from social.db import now
from tests.ads import test_campaign_targeting as reading

ads = reading.ads  # The fixture that connects the ads-only platforms and registers their lines
NAMES = {"1016367": "Chicago", "21132": "Alaska", "21137": "Illinois", "11": "Quote requests",
         "80432": "Home & Garden/Kitchen", "21": "Searches for remodels"}
TYPES = {"location": "LOCATION", "proximity": "PROXIMITY", "language": "LANGUAGE", "adSchedule": "AD_SCHEDULE",
         "keyword": "KEYWORD", "userList": "USER_LIST", "userInterest": "USER_INTEREST",
         "customAudience": "CUSTOM_AUDIENCE", "ageRange": "AGE_RANGE", "gender": "GENDER"}


def named(criterion):
    """A criterion as Google reports it: its type, and the name of what it targets."""
    field = next(k for k in TYPES if k in criterion)
    inner = criterion[field]
    key = str(next(iter(inner.values()))).rsplit("/", 1)[-1] if isinstance(inner, dict) else ""
    return criterion | {"type": TYPES[field], "displayName": NAMES.get(key, "")}


class Writable(reading.Platforms):
    """The ads-only platforms, remembering what Studio creates on them."""

    def __init__(self, *, shared_budget=False):
        super().__init__()
        self.shared_budget = shared_budget
        self.refuse_groups = False
        self.mutations = []
        self.google_made = {}
        self.chatgpt_made = {}
        self.reddit_made = {}

    def google(self, path, query, body):
        if path.endswith("/googleAds:mutate"):
            self.mutations.append(body["mutateOperations"])
            ops = body["mutateOperations"]
            budget = next(o["campaignBudgetOperation"]["create"] for o in ops if "campaignBudgetOperation" in o)
            groups = [o["adGroupOperation"]["create"] for o in ops if "adGroupOperation" in o]
            ids = {g["resourceName"]: str(70 + n) for n, g in enumerate(groups)}
            campaign = next(o["campaignOperation"]["create"] for o in ops if "campaignOperation" in o)
            self.google_made = {
                "status": "PAUSED", "amount": budget["amountMicros"], "networks": campaign["networkSettings"],
                "criteria": [named(o["campaignCriterionOperation"]["create"]) for o in ops if "campaignCriterionOperation" in o],
                "groups": {ids[g["resourceName"]]: g for g in groups},
                "grouped": [(ids[c["adGroup"]], named(c)) for o in ops if (c := o.get("adGroupCriterionOperation", {}).get("create"))],
            }
            return {"mutateOperationResponses": [{"campaignBudgetResult": {"resourceName": "customers/1234567890/campaignBudgets/5"}},
                                                 {"campaignResult": {"resourceName": "customers/1234567890/campaigns/99"}}]}
        if path.endswith("/campaigns:mutate"):
            self.google_made["status"] = body["operations"][0]["update"]["status"]
            return {"results": [{}]}
        if path.endswith("/googleAds:search"):
            text = body["query"]
            source = text.split(" FROM ")[1].split()[0]
            found = re.search(r"campaign\.id = (\d+)", text)
            campaign = found[1] if found else ""
            if source == "campaign" and "customer.currency_code" in text:
                made = campaign == "99"
                return {"results": [{"customer": {"id": "1234567890", "currencyCode": "USD"}, "campaign": {
                    "resourceName": f"customers/1234567890/campaigns/{campaign}", "id": campaign,
                    "status": self.google_made["status"] if made else "ENABLED", "advertisingChannelType": "SEARCH"},
                    "campaignBudget": {"resourceName": "customers/1234567890/campaignBudgets/5",
                                       "amountMicros": self.google_made["amount"] if made else "15000000",
                                       "referenceCount": "1", "period": "DAILY"}}]}
            if source == "campaign" and "bidding_strategy_type" in text:
                return {"results": [{"campaign": {
                    "id": "42", "name": "Search core", "advertisingChannelType": "SEARCH",
                    "biddingStrategyType": "MAXIMIZE_CONVERSIONS", "maximizeConversions": {"targetCpaMicros": "40000000"},
                    "networkSettings": {"targetGoogleSearch": True, "targetSearchNetwork": True},
                    "geoTargetTypeSetting": {"positiveGeoTargetType": "PRESENCE"}, "finalUrlSuffix": "utm_source=google",
                    "containsEuPoliticalAdvertising": "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING"}}]}
            if source == "ad_group" and campaign == "42":
                return {"results": [
                    {"adGroup": {"id": "7", "name": "Kitchens", "type": "SEARCH_STANDARD", "cpcBidMicros": "2500000",
                                 "targetingSetting": {"targetRestrictions": [{"targetingDimension": "AUDIENCE",
                                                                              "bidOnly": True}]}}},
                    {"adGroup": {"id": "8", "name": "Baths", "type": "SEARCH_STANDARD"}}]}
            if source == "campaign_shared_set":
                return {"results": [{"campaignSharedSet": {"sharedSet": "customers/1234567890/sharedSets/5"}}]}
            if source == "ad_group_ad":
                return {"results": []}
            if source == "geo_target_constant":
                wanted = re.findall(r"\d+", text.split(" IN ")[1])
                return {"results": [{"geoTargetConstant": {"id": i, "canonicalName": NAMES[i]}} for i in wanted]}
            if campaign == "99" and source == "campaign_criterion":
                return {"results": [{"campaignCriterion": c} for c in self.google_made["criteria"]]}
            if campaign == "99" and source == "ad_group_criterion":
                return {"results": [{"adGroup": {"id": key, **{k: v for k, v in self.google_made["groups"][key].items()
                                                                if k == "targetingSetting"}},
                                     "adGroupCriterion": c} for key, c in self.google_made["grouped"]]}
            if source == "campaign_criterion" and "language_constant" in text:
                return {"results": [{"campaignCriterion": named(c)} for c in [
                    {"location": {"geoTargetConstant": "geoTargetConstants/1016367"}},
                    {"location": {"geoTargetConstant": "geoTargetConstants/21137"}, "bidModifier": 1.1},
                    {"location": {"geoTargetConstant": "geoTargetConstants/21132"}, "negative": True},
                    {"proximity": {"geoPoint": {"latitudeInMicroDegrees": 42000000, "longitudeInMicroDegrees": -87000000},
                                   "radius": 10, "radiusUnits": "MILES"}},
                    {"language": {"languageConstant": "languageConstants/1000"}},
                    *[{"adSchedule": {"dayOfWeek": day, "startHour": 8, "startMinute": "ZERO", "endHour": 18,
                                      "endMinute": "ZERO"}} for day in reading.WEEKDAYS],
                    {"keyword": {"text": "free", "matchType": "BROAD"}, "negative": True},
                ]] + [{"campaignCriterion": {"type": "DEVICE", "bidModifier": 0, "device": {"type": "TABLET"}}}]}
            if source == "ad_group_criterion" and "user_interest_category" in text:
                return {"results": [{"adGroup": {"id": group}, "adGroupCriterion": named(c)} for group, c in [
                    ("7", {"keyword": {"text": "kitchen remodel", "matchType": "PHRASE"}, "cpcBidMicros": "3000000"}),
                    ("7", {"keyword": {"text": "jobs", "matchType": "BROAD"}, "negative": True}),
                    ("7", {"userList": {"userList": "customers/1234567890/userLists/11"}}),
                    ("7", {"ageRange": {"type": "AGE_RANGE_18_24"}, "negative": True}),
                    ("8", {"keyword": {"text": "bathroom remodel", "matchType": "EXACT"}}),
                    ("8", {"gender": {"type": "MALE"}, "bidModifier": 1.1}),
                ]]}
            if campaign == "99" and source == "campaign":
                return {"results": [{"customer": {"timeZone": "America/Chicago"}, "campaign": {
                    "id": "99", "advertisingChannelType": "SEARCH", "networkSettings": self.google_made["networks"]}}]}
        return super().google(path, query, body)

    def chatgpt(self, path, query, body):
        path = path.removeprefix("/v1")
        made = self.chatgpt_made
        if path == "/ad_account":
            return {"id": "adacct_1", "currency_code": "USD"}
        if path == "/campaigns" and body:
            made["campaign"] = body | {"id": "cmp_new"}
            return made["campaign"]
        if path == "/campaigns/cmp_new":
            return made["campaign"]
        if path == "/campaigns/cmp_new/activate":
            made["campaign"]["status"] = "active"
            return made["campaign"]
        if path == "/campaigns/cmp_new/pause":
            made["campaign"]["status"] = "paused"
            return made["campaign"]
        if path == "/campaigns/cmp_new/archive":
            made["campaign"]["status"] = "archived"
            return made["campaign"]
        if path == "/ad_groups" and body:
            if self.refuse_groups:
                return httpx.Response(400, json={"error": {"message": "context_hints is too long"}})
            made.setdefault("groups", []).append(body | {"id": f"ag_new{len(made.get('groups', []))}"})
            return made["groups"][-1]
        if path == "/ad_groups":
            groups = [{"id": "ag1", "name": "Kitchen chats", "status": "active", "context_hints": ["kitchen remodel"],
                       "bidding_config": {"billing_event_type": "click", "strategy": "maximize_clicks"}},
                      {"id": "ag0", "name": "Old", "status": "archived"}] if query["campaign_id"] == "42" \
                else made.get("groups", [])
            return {"data": groups, "has_more": False}
        if path == "/ads":
            return {"data": []}
        if path == "/campaigns/42":
            return super().chatgpt("/v1" + path, query, body) | {
                "name": "Chat core", "objective": "clicks", "bidding_type": "clicks", "billing_event_type": "click",
                "budget": {"daily_spend_limit_micros": 15000000}}
        return super().chatgpt("/v1" + path, query, body)

    def reddit(self, path, query, body):
        path = path.removeprefix("/api/v3")
        made = self.reddit_made
        if path == "/ad_accounts/a2_test" and not body:
            return {"data": {"id": "a2_test", "currency": "USD"}}
        if path == "/ad_groups/13":
            group = super().reddit("/api/v3" + path, query, body)["data"]
            return {"data": group | {
                "campaign_id": "301", "configured_status": "ACTIVE", "name": "Homeowners",
                "conversion_pixel_id": "px1", "optimization_goal": None, "view_through_conversion_type": None} | (
                {"goal_type": None, "goal_value": None, "bid_strategy": None, "bid_type": None} if self.shared_budget
                else {"goal_type": "DAILY_SPEND", "goal_value": 15000000, "bid_strategy": "MAXIMIZE_VOLUME",
                      "bid_type": "CPC"})}
        if path == "/campaigns/301":
            return {"data": {"id": "301", "ad_account_id": "a2_test", "objective": "CLICKS", "funding_instrument_id": "fi1",
                             "configured_status": "ACTIVE", "is_campaign_budget_optimization": self.shared_budget} | (
                {"goal_type": "DAILY_SPEND", "goal_value": 30000000, "bid_strategy": "MAXIMIZE_VOLUME", "bid_type": "CPC",
                 "conversion_pixel_id": "px1"} if self.shared_budget else {})}
        if path == "/ad_accounts/a2_test/campaigns" and body:
            made["campaign"] = body["data"] | {"id": "302", "ad_account_id": "a2_test"}
            return {"data": made["campaign"]}
        if path == "/campaigns/302":
            return {"data": made["campaign"]}
        if path == "/ad_accounts/a2_test/ad_groups" and body:
            made["group"] = body["data"] | {"id": "14", "ad_account_id": "a2_test"}
            return {"data": made["group"]}
        if path == "/ad_groups/14" and body:
            made["group"].update(body["data"])
            return {"data": made["group"]}
        if path == "/ad_groups/14":
            return {"data": made["group"]}
        if path == "/ad_accounts/a2_test/ads":
            assert query["ad_group_id"] == "14"
            return {"data": []}
        return super().reddit("/api/v3" + path, query, body)


@pytest.fixture
def writes(db, settings, ads):
    settings.ads_writes_enabled = True
    policy(db).monthly_cents = 1_000_000  # A 12% testing reserve allows $42 a day for each arm.
    db.commit()
    return ads


def ref(db, network, name):
    return db.scalar(select(AdTarget).where(AdTarget.network == network, AdTarget.name == name)).id


def create(db, settings, api, line, **spec):
    with api.client() as client:
        return targeting.create_line(db, settings, client, targeting.LineSpec(
            like_line=line.id, audience="homeowners", daily_cents=spec.pop("daily_cents", 2500),
            reason="Learn whether Chicago homeowners ask for quotes.", **spec), "weekly-agent", now().date())


def search(db, settings, api, network, kind, query):
    with api.client() as client:
        targeting.search(db, settings, client, network, kind, query)
    db.commit()


def turn_on(db, settings, api, line_id):
    with api.client() as client:
        targeting.turn_on(db, settings, client, line_id, "admin", now().date())
    return db.get(AdLine, line_id, populate_existing=True)


def off_and_on(db, settings, api, line):
    """Turn off and Turn on under Advertising lines pause the line and resume it at its budget."""
    with api.client() as client:
        assert not line_status.turn_off(db, settings, client, line.id, "admin").active
        assert line_status.turn_on(db, settings, client, line.id, "admin", now().date()) is True
    return db.get(AdLine, line.id, populate_existing=True).active


def test_copies_a_google_campaign_as_a_paused_line_with_its_own_budget_and_audience(db, settings, writes):
    model = writes("google", "1234567890", "42")
    api = Writable()
    reading.read(db, settings, api)
    search(db, settings, api, "google", "location", "chicago")
    search(db, settings, api, "google", "interest", "kitchen")
    made = create(db, settings, api, model, location="Chicago",
                  locations=[ref(db, "google", "Chicago,Illinois,United States")],
                  include=[[ref(db, "google", "Home & Garden/Kitchen")]], exclude=[ref(db, "google", "Quote requests")],
                  hours=[{"days": ["Mon", "Tue", "Wed", "Thu", "Fri"], "start": "07:30", "end": "19:00"}],
                  placements=["google_search"])
    assert made.state == "created", made.detail
    ops, = api.mutations  # One request, so Google creates all of it or none of it
    kinds = [next(iter(op)) for op in ops]
    assert kinds[:4] == ["campaignBudgetOperation", "campaignOperation", "adGroupOperation", "adGroupOperation"]
    budget, campaign = ops[0]["campaignBudgetOperation"]["create"], ops[1]["campaignOperation"]["create"]
    assert (budget["amountMicros"], budget["explicitlyShared"]) == ("25000000", False)
    assert (campaign["status"], campaign["campaignBudget"], campaign["maximizeConversions"]) == (
        "PAUSED", budget["resourceName"], {"targetCpaMicros": "40000000"})
    # Google Search only: the copied campaign also showed on search partners.
    assert campaign["networkSettings"] == {"targetGoogleSearch": True, "targetSearchNetwork": False,
                                           "targetContentNetwork": False}
    assert campaign["finalUrlSuffix"] == "utm_source=google" and campaign["name"].startswith("Studio test")
    groups = [op["adGroupOperation"]["create"] for op in ops if "adGroupOperation" in op]
    assert [(g["name"], g.get("cpcBidMicros")) for g in groups] == [("Kitchens", "2500000"), ("Baths", None)]
    # The new audiences narrow who sees the ads, rather than only observing them.
    assert all(g["targetingSetting"] == {"targetRestrictions": [{"targetingDimension": "AUDIENCE", "bidOnly": False}]}
               for g in groups)
    places = [c for c in api.google_made["criteria"] if c["type"] in ("LOCATION", "PROXIMITY")]
    assert [(c["displayName"], bool(c.get("negative"))) for c in places] == [("Alaska", True), ("Chicago", False)]
    assert {c["type"] for c in api.google_made["criteria"]} == {"LOCATION", "LANGUAGE", "AD_SCHEDULE", "KEYWORD"}
    # The line's hours replace the copied campaign's 08:00–18:00.
    assert [c["adSchedule"] for c in api.google_made["criteria"] if "adSchedule" in c] == [
        {"dayOfWeek": day, "startHour": 7, "endHour": 19, "startMinute": "THIRTY", "endMinute": "ZERO"}
        for day in reading.WEEKDAYS]
    grouped = {(key, c["type"], c["displayName"] or c.get("keyword", {}).get("text", ""), bool(c.get("negative")))
               for key, c in api.google_made["grouped"]}
    kitchens, baths = api.google_made["groups"].keys()
    assert grouped == {
        (kitchens, "KEYWORD", "kitchen remodel", False), (kitchens, "KEYWORD", "jobs", True),
        (kitchens, "AGE_RANGE", "", True), (baths, "KEYWORD", "bathroom remodel", False),
        *{(key, "USER_INTEREST", "Home & Garden/Kitchen", False) for key in (kitchens, baths)},
        *{(key, "USER_LIST", "Quote requests", True) for key in (kitchens, baths)},
    }
    assert ops[-1] == {"campaignSharedSetOperation": {"create": {
        "campaign": campaign["resourceName"], "sharedSet": "customers/1234567890/sharedSets/5"}}}
    line = db.get(AdLine, made.line_id)
    assert (line.report_id, line.budget_id, line.pool, line.active, line.location) == ("99", "99", "test", False, "Chicago")
    assert line.targeting["places"] == ["Chicago"] and not line.targeting.get("differs")
    assert line.targeting["placements"] == ["Google Search"]
    assert "Audiences: Home & Garden/Kitchen" in line.targeting["who"]
    assert "not audiences: Quote requests" in line.targeting["who"]
    assert "Not copied: age and gender bid adjustments, device bid adjustments." in line.targeting["notes"]
    line = turn_on(db, settings, api, line.id)
    assert line.active and api.google_made["status"] == "ENABLED"
    assert off_and_on(db, settings, api, line) and api.google_made["status"] == "ENABLED"


def test_google_demand_gen_lines_change_where_but_not_who(db, settings, writes):
    model = writes("google", "1234567890", "42")
    api = Writable()
    reading.read(db, settings, api)
    search(db, settings, api, "google", "interest", "kitchen")
    original = api.google

    def demand_gen(path, query, body):
        found = original(path, query, body)
        if "bidding_strategy_type" in (body or {}).get("query", ""):
            found["results"][0]["campaign"]["advertisingChannelType"] = "DEMAND_GEN"
        return found

    api.google = demand_gen
    with pytest.raises(ValueError, match="On Google Demand Gen, Studio changes where a line runs"):
        create(db, settings, api, model, include=[[ref(db, "google", "Home & Garden/Kitchen")]])
    assert not api.mutations and not db.scalars(select(AdLineRequest)).all()


def test_copies_a_chatgpt_campaign_and_its_ad_groups_as_a_paused_line(db, settings, writes):
    model = writes("chatgpt", "adacct_1", "42")
    api = Writable()
    reading.read(db, settings, api)
    search(db, settings, api, "chatgpt", "location", "chicago")
    made = create(db, settings, api, model, location="Chicago",
                  locations=[ref(db, "chatgpt", "Chicago, Illinois, United States")],
                  include=[[ref(db, "chatgpt", "Customers")]], placements=["web"])
    assert made.state == "created", made.detail
    campaign = api.chatgpt_made["campaign"]
    assert (campaign["budget"], campaign["objective"], campaign["bidding_type"]) == (
        {"daily_spend_limit_micros": 25000000}, "clicks", "clicks")
    assert campaign["targeting"] == {
        "locations": {"include": [{"id": "geo_chi", "name": "Chicago, Illinois, United States"}]},
        "excluded_locations": {"include": [{"id": "geo_ak", "name": "Alaska"}]},
        "custom_audiences": {"ids": ["aud_1"]}, "platforms": {"included": ["web"]}}
    assert "start_time" not in campaign  # The copied campaign started in the past.
    group, = api.chatgpt_made["groups"]  # The archived ad group isn't copied.
    assert (group["campaign_id"], group["name"], group["status"], group["context_hints"]) == (
        "cmp_new", "Kitchen chats", "active", ["kitchen remodel"])
    line = db.get(AdLine, made.line_id)
    assert (line.report_id, line.budget_id, line.active) == ("cmp_new", "cmp_new", False)
    assert line.targeting["places"] == ["Chicago, Illinois, United States"]
    assert line.targeting["placements"] == ["ChatGPT on the web"] and not line.targeting.get("differs")
    line = turn_on(db, settings, api, line.id)
    assert line.active and campaign["status"] == "active"
    assert off_and_on(db, settings, api, line) and campaign["status"] == "active"


def test_a_refused_chatgpt_ad_group_leaves_no_campaign_behind(db, settings, writes):
    model = writes("chatgpt", "adacct_1", "42")
    api = Writable()
    api.refuse_groups = True
    reading.read(db, settings, api)
    with pytest.raises(ValueError, match="ChatGPT Ads refused the line's ad groups: .*context_hints is too long"):
        create(db, settings, api, model)
    assert api.chatgpt_made["campaign"]["status"] == "archived"
    assert db.scalar(select(AdLineRequest)).state == "refused" and not db.scalars(
        select(AdLine).where(AdLine.pool == "test")).all()


def test_adds_a_paused_reddit_ad_group_with_its_own_budget(db, settings, writes):
    model = writes("reddit", "a2_test", "13")
    api = Writable()
    reading.read(db, settings, api)
    search(db, settings, api, "reddit", "location", "chicago")
    search(db, settings, api, "reddit", "community", "home")
    made = create(db, settings, api, model, location="Chicago", locations=[ref(db, "reddit", "Chicago")],
                  include=[[ref(db, "reddit", "r/HomeImprovement"), ref(db, "reddit", "Site visitors")]],
                  placements=["FEED", "COMMENTS_PAGE"], hours=[{"days": ["Sat", "Sun"], "start": "10:00", "end": "24:00"}])
    assert made.state == "created", made.detail
    group = api.reddit_made["group"]
    assert "campaign" not in api.reddit_made  # Its campaign gives each ad group its own budget.
    assert (group["campaign_id"], group["configured_status"], group["goal_type"], group["goal_value"]) == (
        "301", "PAUSED", "DAILY_SPEND", 25000000)
    assert (group["bid_strategy"], group["bid_type"], group["conversion_pixel_id"]) == ("MAXIMIZE_VOLUME", "CPC", "px1")
    # Saturday and Sunday from 10:00 until midnight, with Sunday as Reddit's day 0
    assert group["schedule"] == [{"start_day": 6, "start_hour": 10, "end_day": 0, "end_hour": 0},
                                 {"start_day": 0, "start_hour": 10, "end_day": 1, "end_hour": 0}]
    assert "start_time" not in group
    spec = group["targeting"]
    assert (spec["geolocations"], spec["excluded_geolocations"], spec["communities"], spec["custom_audience_ids"]) == (
        ["US-IL-chicago"], ["US-AK"], ["HomeImprovement"], ["ca1"])
    assert "interests" not in spec and "keywords" not in spec and spec["expand_targeting"] is False
    assert spec["locations"] == ["FEED", "COMMENTS_PAGE"] and spec["languages"] == ["en"]
    line = db.get(AdLine, made.line_id)
    assert (line.report_id, line.budget_id, line.active) == ("14", "14", False)
    assert "Communities: r/HomeImprovement" in line.targeting["who"] and not line.targeting.get("differs")
    assert line.targeting["schedule"] == ["Runs Sat, Sun 10:00–24:00 (the ad account's time)"]
    line = turn_on(db, settings, api, line.id)
    assert line.active and group["configured_status"] == "ACTIVE"
    assert off_and_on(db, settings, api, line) and group["configured_status"] == "ACTIVE"


def test_reddit_lines_run_in_whole_hours(db, settings, writes):
    model = writes("reddit", "a2_test", "13")
    api = Writable()
    reading.read(db, settings, api)
    with pytest.raises(ValueError, match="Reddit schedules ads in whole hours"):
        create(db, settings, api, model, hours=[{"days": ["Mon"], "start": "09:30", "end": "17:00"}])
    assert not api.reddit_made and not db.scalars(select(AdLineRequest)).all()


def test_a_reddit_campaign_with_one_shared_budget_gets_a_line_in_a_campaign_of_its_own(db, settings, writes):
    model = writes("reddit", "a2_test", "13")
    api = Writable(shared_budget=True)
    reading.read(db, settings, api)
    made = create(db, settings, api, model)
    assert made.state == "created", made.detail
    campaign, group = api.reddit_made["campaign"], api.reddit_made["group"]
    assert (campaign["objective"], campaign["funding_instrument_id"], campaign["is_campaign_budget_optimization"]) == (
        "CLICKS", "fi1", False)
    # The bidding the shared campaign held moves to the new ad group, which holds the line's budget.
    assert (group["campaign_id"], group["goal_value"], group["bid_strategy"], group["conversion_pixel_id"]) == (
        "302", 25000000, "MAXIMIZE_VOLUME", "px1")
    line = db.get(AdLine, made.line_id)
    assert any("new campaign of its own" in note for note in line.targeting["notes"])


def test_the_weekly_review_can_create_lines_on_the_ads_only_platforms(db, settings, writes):
    for args in (("google", "1234567890", "42"), ("chatgpt", "adacct_1", "42"), ("reddit", "a2_test", "13")):
        writes(*args)
    reading.read(db, settings, Writable())
    for platform in ("google", "chatgpt", "reddit"):
        seen = targeting.overview(db, settings, platform, now().date())
        assert seen["can_create_lines"], (platform, seen["why_not"])
        assert json.dumps(seen)
    assert targeting.overview(db, settings, "reddit", now().date())["placement_options"]["FEED"] == "Reddit feeds"
    assert list(targeting.overview(db, settings, "google", now().date())["placement_options"]) == [
        "google_search", "search_partners", "display_network"]
    assert [targeting.overview(db, settings, p, now().date())["can_set_hours"] for p in ("google", "chatgpt", "reddit")] \
        == [True, False, True]
