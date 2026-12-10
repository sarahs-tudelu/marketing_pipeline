"""Test lines on X, TikTok and Pinterest: Studio copies a registered line with who or where replaced, creates
it paused with its own daily budget, reads it back, registers it inactive, and turns it on while it holds no
ads, as it does on Meta and LinkedIn."""

import json

import httpx
import pytest
from sqlalchemy import select

from social.ads import targeting
from social.ads.data import policy
from social.ads.models import AdLine, AdTarget
from social.ads.targeting_providers.pinterest import NO_KEYWORDS
from social.db import now
from tests.ads.test_platform_targeting import Platforms, ads, held, read  # noqa: F401

NAMES = {"3e8d": "Chicago, IL, USA", "1a": "Site visitors", "a1": "Alaska", "en": "English", "2": "Female",
         "0": "iOS", "96683cc9126741d1": "United States"}


class Writable(Platforms):
    """The same platforms, remembering what Studio creates on them."""

    def __init__(self):
        super().__init__()
        self.x_campaigns = {"8f2k": {"id": "8f2k", "funding_instrument_id": "fi1", "entity_status": "ACTIVE",
                                     "daily_budget_amount_local_micro": 15_000_000}}
        self.x_items, self.x_criteria = {}, {}
        self.tiktok_groups = {}
        self.pinterest_groups = {}

    def answer(self, request):
        path, method = request.url.path, request.method
        query = dict(request.url.params)
        body = json.loads(request.content) if request.content else None
        if method != "GET":
            self.sent.append(request)

        def ok(found):
            return httpx.Response(200, json=found)

        if request.url.host == "ads-api.x.com":
            path = path.removeprefix("/12/accounts/18ce54").removeprefix("/12")
            if path == "":
                return ok({"data": {"id": "18ce54", "currency": "USD", "timezone": "America/Chicago"}})
            if method == "POST" and path == "/campaigns":
                self.x_campaigns["c9"] = query | {"id": "c9"}
                return ok({"data": {"id": "c9"}})
            if method == "POST" and path == "/line_items":
                self.x_items["li9"] = query | {"id": "li9", "placements": query["placements"].split(",")}
                return ok({"data": {"id": "li9"}})
            if method == "POST" and path == "/batch/accounts/18ce54/targeting_criteria":
                self.x_criteria.setdefault(body[0]["params"]["line_item_id"], []).extend(
                    op["params"] | {"name": NAMES.get(op["params"]["targeting_value"], "")} for op in body)
                return ok({"data": [op["params"] for op in body]})
            if method == "PUT" and path.startswith("/campaigns/"):
                self.x_campaigns[path.rsplit("/", 1)[1]].update(query)
                return ok({"data": {}})
            if path.startswith("/campaigns/"):
                return ok({"data": self.x_campaigns[path.rsplit("/", 1)[1]]})
            if path == "/line_items/li9":
                return ok({"data": self.x_items["li9"]})
            if path == "/line_items":
                return ok({"data": [{"id": i} for i, item in self.x_items.items()
                                    if item["campaign_id"] == query["campaign_ids"]], "next_cursor": None})
            if path == "/targeting_criteria" and query["line_item_ids"] in self.x_criteria:
                return ok({"data": self.x_criteria[query["line_item_ids"]], "next_cursor": None})
            if path == "/promoted_tweets":
                return ok({"data": []})
        if request.url.host == "business-api.tiktok.com":
            path = path.removeprefix("/open_api/v1.3")

            def tiktok(found):
                return ok({"code": 0, "data": found})

            if path == "/advertiser/info/":
                return tiktok({"list": [{"advertiser_id": "7001", "currency": "USD"}]})
            if path == "/adgroup/get/":
                wanted = json.loads(query["filtering"])["adgroup_ids"]
                source = self.tiktok(path, {"filtering": json.dumps({"adgroup_ids": ["1790"]})})["list"][0] | {
                    "budget_mode": "BUDGET_MODE_DAY", "budget": 15.0, "operation_status": "ENABLE",
                    "pacing": "PACING_MODE_SMOOTH", "billing_event": "CPC", "optimization_goal": "CLICK"}
                return tiktok({"list": [g for g in [source, *self.tiktok_groups.values()]
                                        if g["adgroup_id"] in wanted]})
            if path == "/adgroup/create/":
                self.tiktok_groups["1791"] = body | {"adgroup_id": "1791"}
                return tiktok({"adgroup_id": "1791"})
            if path == "/adgroup/status/update/":
                for key in body["adgroup_ids"]:
                    self.tiktok_groups[key]["operation_status"] = body["operation_status"]
                return tiktok({})
            if path == "/ad/get/":
                return tiktok({"list": []})
        if request.url.host == "api.pinterest.com":
            path = path.removeprefix("/v5")
            if method == "POST" and path == "/ad_accounts/549/ad_groups":
                self.pinterest_groups["2681"] = body[0] | {"id": "2681", "ad_account_id": "549"}
                return ok({"items": [{"data": self.pinterest_groups["2681"], "exceptions": []}]})
            if method == "PATCH" and path == "/ad_accounts/549/ad_groups":
                for change in body:
                    self.pinterest_groups[change["id"]].update(change)
                return ok({"items": [{"data": change} for change in body]})
            if path == "/ad_accounts/549/ad_groups/2681":
                return ok(self.pinterest_groups["2681"])
            if path == "/ad_accounts/549/ads":
                return ok({"items": [], "bookmark": None})
        self.sent = [r for r in self.sent if r is not request]
        return super().answer(request)


@pytest.fixture
def writes(db, settings, ads):  # noqa: F811  (the fixture imported above)
    settings.ads_writes_enabled = True
    state = policy(db)
    state.monthly_cents = 1_000_000  # A 12% testing reserve allows $42 a day for each arm.
    db.commit()
    return ads


def ref(db, network, name):
    return db.scalar(select(AdTarget).where(AdTarget.network == network, AdTarget.name == name)).id


def create(db, settings, api, line, **spec):
    with api.client() as client:
        return targeting.create_line(db, settings, client, targeting.LineSpec(
            like_line=line.id, audience="homeowners", daily_cents=spec.pop("daily_cents", 2500),
            reason="Learn whether Chicago homeowners ask for quotes.", **spec), "weekly-agent", now().date())


def turn_on(db, settings, api, line_id):
    with api.client() as client:
        targeting.turn_on(db, settings, client, line_id, "admin", now().date())
    return db.get(AdLine, line_id, populate_existing=True)


def test_creates_a_paused_x_line_item_in_a_campaign_of_its_own(db, settings, writes):
    model = writes("x", "18ce54", "4n7q", "8f2k")
    db.commit()
    api = Writable()
    read(db, settings, api)
    with api.client() as client:
        targeting.search(db, settings, client, "x", "location", "chicago")
    made = create(db, settings, api, model, location="Chicago", locations=[ref(db, "x", "Chicago, IL, USA")],
                  include=[[ref(db, "x", "Site visitors")]])
    assert made.state == "created", made.detail
    campaign, item = api.x_campaigns["c9"], api.x_items["li9"]
    assert (campaign["funding_instrument_id"], campaign["entity_status"], campaign["daily_budget_amount_local_micro"]) \
        == ("fi1", "PAUSED", "25000000")
    # The line item runs inside its paused campaign, so nothing is spent until the campaign is turned on.
    assert (item["campaign_id"], item["entity_status"], item["placements"]) == ("c9", "ACTIVE",
                                                                                ["TWITTER_TIMELINE", "TWITTER_SEARCH"])
    assert "audience_expansion" not in item
    sent = {(c["targeting_type"], c["targeting_value"], c["operator_type"]) for c in api.x_criteria["li9"]}
    # Where and who are replaced. Gender, language, devices and what the line leaves out are copied.
    assert sent == {("LOCATION", "3e8d", "EQ"), ("CUSTOM_AUDIENCE", "1a", "EQ"), ("LOCATION", "a1", "NE"),
                    ("BROAD_KEYWORD", "contractor", "NE"), ("GENDER", "2", "EQ"), ("LANGUAGE", "en", "EQ"),
                    ("PLATFORM", "0", "EQ")}
    line = db.get(AdLine, made.line_id)
    assert (line.report_id, line.budget_id, line.pool, line.active, line.location) == ("li9", "c9", "test", False,
                                                                                       "Chicago")
    assert line.targeting["places"] == ["Chicago, IL, USA"] and "Audiences: Site visitors" in line.targeting["who"]
    assert not line.targeting.get("differs")
    line = turn_on(db, settings, api, line.id)
    assert line.active and api.x_campaigns["c9"]["entity_status"] == "ACTIVE"


def test_creates_a_paused_tiktok_ad_group_with_its_own_budget(db, settings, writes):
    model = writes("tiktok", "7001", "1790")
    db.commit()
    api = Writable()
    read(db, settings, api)
    with api.client() as client:
        targeting.search(db, settings, client, "tiktok", "location", "chicago")
    chicago, visitors = ref(db, "tiktok", "Chicago"), ref(db, "tiktok", "Site visitors")
    with pytest.raises(ValueError, match=r"smallest daily budget for an ad group is \$20"):
        create(db, settings, api, model, daily_cents=1500, locations=[chicago])
    made = create(db, settings, api, model, location="Chicago", locations=[chicago], include=[[visitors]])
    assert made.state == "created", made.detail
    group = api.tiktok_groups["1791"]
    assert (group["operation_status"], group["budget_mode"], group["budget"]) == ("DISABLE", "BUDGET_MODE_DAY", 25.0)
    assert (group["location_ids"], group["zipcode_ids"], group["audience_ids"], group["interest_category_ids"]) == (
        ["4887398"], [], ["555"], [])
    # Everything else is copied: the campaign, bidding, placements, ages and day-and-hour schedule.
    assert (group["campaign_id"], group["placements"], group["age_groups"], group["billing_event"]) == (
        "1780", ["PLACEMENT_TIKTOK"], ["AGE_25_34", "AGE_35_44"], "CPC")
    assert group["dayparting"].startswith("0" * 16 + "1" * 20) and group["schedule_type"] == "SCHEDULE_START_END"
    line = db.get(AdLine, made.line_id)
    assert (line.report_id, line.budget_id, line.active) == ("1791", "1791", False)
    assert line.targeting["places"] == ["Chicago"] and "Audiences: Site visitors" in line.targeting["who"]
    line = turn_on(db, settings, api, line.id)
    assert line.active and api.tiktok_groups["1791"]["operation_status"] == "ENABLE"


def test_creates_a_paused_pinterest_ad_group_and_says_its_keywords_werent_copied(db, settings, writes):
    model = writes("pinterest", "549", "2680")
    db.commit()
    api = Writable()
    read(db, settings, api)
    with api.client() as client:
        targeting.search(db, settings, client, "pinterest", "location", "chicago")
    made = create(db, settings, api, model, location="Chicago", locations=[ref(db, "pinterest", "U.S.: Chicago")],
                  include=[[ref(db, "pinterest", "Kitchen planners")]], daily_cents=2000)
    assert made.state == "created", made.detail
    group = api.pinterest_groups["2681"]
    assert (group["status"], group["budget_type"], group["budget_in_micro_currency"], group["campaign_id"]) == (
        "PAUSED", "DAILY", 20_000_000, "626")
    assert group["auto_targeting_enabled"] is False and group["placement_group"] == "SEARCH"
    spec = group["targeting_spec"]
    assert (spec["LOCATION"], spec["AUDIENCE_INCLUDE"], spec["GEO_EXCLUDE"], spec["GENDER"]) == (
        ["602"], ["2542"], ["US-AK"], ["female"])
    line = db.get(AdLine, made.line_id)
    assert line.targeting["places"] == ["U.S.: Chicago"] and NO_KEYWORDS in line.targeting["notes"]
    line = turn_on(db, settings, api, line.id)
    assert line.active and api.pinterest_groups["2681"]["status"] == "ACTIVE"


def test_targeting_a_platform_cant_express_is_refused_before_anything_is_sent(db, settings, writes):
    x, tiktok = writes("x", "18ce54", "4n7q", "8f2k"), writes("tiktok", "7001", "1790")
    db.commit()
    api = Writable()
    read(db, settings, api)
    with api.client() as client:
        targeting.search(db, settings, client, "tiktok", "interest", "kitchen")
    visitors = ref(db, "x", "Site visitors")
    with pytest.raises(ValueError, match="give include as one group"):
        create(db, settings, api, x, include=[[visitors], [visitors]])
    with pytest.raises(ValueError, match="exclude custom audiences only"):
        create(db, settings, api, tiktok, exclude=[ref(db, "tiktok", "Home Improvement")])
    assert not api.sent and not api.x_campaigns.keys() - {"8f2k"} and not api.tiktok_groups
    assert policy(db).monthly_cents == 1_000_000


def test_a_test_line_can_show_its_ads_elsewhere_or_at_other_hours(db, settings, writes):
    tiktok, x = writes("tiktok", "7001", "1790"), writes("x", "18ce54", "4n7q", "8f2k")
    pinterest = writes("pinterest", "549", "2680")
    db.commit()
    api = Writable()
    read(db, settings, api)
    seen = targeting.overview(db, settings, "tiktok", now().date())
    assert seen["can_set_hours"] and seen["placement_options"]["PLACEMENT_PANGLE"] == "Pangle (partner apps)"
    seen = targeting.overview(db, settings, "x", now().date())
    assert not seen["can_set_hours"] and "TWITTER_SEARCH" in seen["placement_options"]
    weekdays = {"days": ["Mon", "Tue", "Wed", "Thu", "Fri"], "start": "09:00", "end": "17:30"}
    for line, change, why in (
        (x, {"placements": ["FEED"]}, "Use placement codes get_platform_targeting lists for this platform"),
        (pinterest, {"placements": ["BROWSE", "SEARCH"]}, "Choose one placement here"),
        (x, {"placements": ["ALL_ON_TWITTER", "TWITTER_SEARCH"]}, "Choose one placement here"),
        (x, {"hours": [weekdays]}, "can't set the days and hours a line runs on X"),
        (tiktok, {"hours": [weekdays | {"start": "18:00"}]}, "end after it starts"),
        (tiktok, {"hours": [weekdays | {"start": "09:15"}]}, "String should match pattern"),
    ):
        with pytest.raises(ValueError, match=why):
            create(db, settings, api, line, **change)
    assert not api.sent
    made = create(db, settings, api, tiktok, placements=["PLACEMENT_PANGLE"], hours=[weekdays])
    assert made.state == "created", made.detail
    group = api.tiktok_groups["1791"]
    assert (group["placement_type"], group["placements"]) == ("PLACEMENT_TYPE_NORMAL", ["PLACEMENT_PANGLE"])
    # A half hour each, Monday first: 09:00 is the 19th, and 17:30 ends the 35th.
    assert group["dayparting"] == ("0" * 18 + "1" * 17 + "0" * 13) * 5 + "0" * 96
    line = db.get(AdLine, made.line_id)
    assert "Pangle" in line.targeting["placements"][0]
    assert any(run.startswith("Runs Mon–Fri 09:00–17:30") for run in line.targeting["schedule"])
    made = create(db, settings, api, x, placements=["TWITTER_SEARCH"])
    assert made.state == "created", made.detail
    assert api.x_items["li9"]["placements"] == ["TWITTER_SEARCH"]
    made = create(db, settings, api, pinterest, placements=["BROWSE"], daily_cents=2000)
    assert made.state == "created", made.detail
    assert api.pinterest_groups["2681"]["placement_group"] == "BROWSE"
