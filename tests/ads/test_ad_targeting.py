"""What Meta and LinkedIn target: the audiences Studio reads from the ad accounts, and the paused
test lines the weekly review creates there for experiment arms."""

import json
import re
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import unquote

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text

from social.ads import jobs, targeting
from social.ads.data import LineInput, policy, register
from social.ads.demo import seed
from social.ads.models import AdAccountSync, AdAudit, AdLine, AdLineRequest, AdTarget
from social.ads.optimization import experiments, research
from social.ads.optimization.experiments import ExperimentInput
from social.ads.targeting_providers.criteria import LineSpec
from social.app import create_app
from social.db import make_engine, now, sessions
from social.models import Post
from social.publishing.pipeline import bootstrap

US = "urn:li:geo:103644278"
CHICAGO = "urn:li:geo:90000014"
CONSTRUCTION = "urn:li:industry:48"
ENGLISH = "urn:li:locale:en_US"
FACET = "urn:li:adTargetingFacet:"


class Platforms:
    """Meta's and LinkedIn's ad APIs, as far as Studio uses them, for the sample ad account."""

    def __init__(self):
        self.sent = []
        self.status = {}  # New lines by ID
        self.budget, self.targeting = {}, {}
        self.next_id = iter(range(555, 600))
        self.refuse = self.fail = self.segments = self.widen = False
        self.adset = {
            "account_id": "sample", "campaign_id": "27", "daily_budget": "3000", "billing_event": "IMPRESSIONS",
            "optimization_goal": "LINK_CLICKS", "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            "promoted_object": {"pixel_id": "9", "custom_event_type": "LEAD"},
            "targeting": {
                "geo_locations": {"countries": ["US"]}, "age_min": 30, "age_max": 65,
                "flexible_spec": [{"interests": [{"id": "6003", "name": "Home improvement"}]}],
                "publisher_platforms": ["facebook"], "facebook_positions": ["feed"],
                "targeting_automation": {"advantage_audience": 1},
            },
        }
        self.campaign = {
            "campaignGroup": "urn:li:sponsoredCampaignGroup:7", "type": "SPONSORED_UPDATES",
            "objectiveType": "WEBSITE_VISITS", "costType": "CPM", "format": "SINGLE_VIDEO",
            "locale": {"country": "US", "language": "en"}, "offsiteDeliveryEnabled": False,
            "politicalIntent": "NOT_POLITICAL", "unitCost": {"amount": "12", "currencyCode": "USD"},
            "audienceExpansionEnabled": True, "status": "ACTIVE", "id": 100, "versionTag": "4",
            "dailyBudget": {"amount": "35.00", "currencyCode": "USD"},
            "targetingCriteria": {"include": {"and": [
                {"or": {FACET + "locations": [US]}},
                {"or": {FACET + "industries": [CONSTRUCTION]}},
                {"or": {FACET + "interfaceLocales": [ENGLISH]}},
            ]}},
        }

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.answer))

    def answer(self, request):
        path, query = request.url.path, dict(request.url.params)
        if request.method == "POST":
            self.sent.append(request)
            if self.fail:
                return httpx.Response(500)
        if request.url.host == "graph.facebook.com":
            return self.meta(request, path.split("/", 2)[2], query)
        return self.linkedin(request, path.removeprefix("/rest"), query)

    def meta(self, request, path, query):
        data = lambda rows: httpx.Response(200, json={"data": rows})  # noqa: E731
        if request.method == "POST" and path == "act_sample/adsets":
            if self.refuse:
                return httpx.Response(400, json={"error": {
                    "code": 100, "error_subcode": 1885272, "message": "Invalid parameter",
                    "error_user_msg": "Your daily budget must be at least $5.00."}})
            key = str(next(self.next_id))
            form = dict(httpx.QueryParams(request.content.decode()))
            self.status[key], self.budget[key] = form["status"], form["daily_budget"]
            self.targeting[key] = json.loads(form["targeting"])
            return httpx.Response(200, json={"id": key})
        if request.method == "POST":
            self.status[path] = dict(httpx.QueryParams(request.content.decode()))["status"]
            return httpx.Response(200, json={"success": True})
        if path == "act_sample":
            return httpx.Response(200, json={"currency": "USD"})
        if path == "act_sample/saved_audiences":
            return data([{"id": "801", "name": "Remodelers in Texas", "run_status": "ACTIVE",
                          "approximate_count_lower_bound": 410000, "targeting": {
                              "geo_locations": {"regions": [{"key": "3886", "name": "Texas"}]}, "age_min": 35,
                              "flexible_spec": [{"interests": [{"id": "6004", "name": "Renovation"}]}]}},
                         {"id": "802", "name": "Old audience", "run_status": "DELETED", "targeting": {}}])
        if path == "act_sample/customaudiences":
            return data([{"id": "901", "name": "Past project inquiries", "subtype": "CUSTOM",
                          "approximate_count_lower_bound": 2300, "delivery_status": {"code": 200}},
                         {"id": "902", "name": "Site visitors", "subtype": "WEBSITE",
                          "approximate_count_lower_bound": -1, "delivery_status": {"code": 300}}])
        if path == "search":
            assert query["type"] == "adgeolocation" and "city" in json.loads(query["location_types"])
            return data([{"key": "2438177", "name": "Chicago", "type": "city", "region": "Illinois",
                          "country_name": "United States"}, {"key": "x", "name": "Chicago Loop", "type": "subcity"}])
        if path == "act_sample/targetingsearch":
            assert query["limit_type"] == "work_positions"
            return data([{"id": "77", "name": "General contractor", "type": "work_positions",
                          "path": ["Demographics", "Work", "Job titles"], "audience_size_lower_bound": 3_100_000_000}])
        if path.endswith("/ads"):
            return data([])
        if path in self.status:
            # Meta names the places it stored, and can replace one it doesn't accept.
            saved = json.loads(json.dumps(self.targeting[path]).replace('{"key": "2438177"}', (
                '{"key": "2438177", "name": "Chicago", "region": "Illinois"}' if not self.widen
                else '{"key": "9", "name": "Illinois"}')))
            return httpx.Response(200, json={"account_id": "sample", "daily_budget": self.budget[path],
                                             "status": self.status[path], "targeting": saved})
        if path == "101":
            return httpx.Response(200, json=self.adset | {"status": "ACTIVE"})
        return httpx.Response(404)

    def linkedin(self, request, path, query):
        elements = lambda rows: httpx.Response(200, json={"elements": rows})  # noqa: E731
        if request.method == "POST" and path == "/adAccounts/sample/adCampaigns":
            if self.refuse:
                return httpx.Response(422, json={"message": "dailyBudget is below the minimum of 10.00 USD"})
            key = str(next(self.next_id))
            body = json.loads(request.content)
            self.status[key], self.budget[key] = body["status"], body["dailyBudget"]["amount"]
            self.targeting[key] = body["targetingCriteria"]
            return httpx.Response(201, headers={"x-restli-id": key})
        if request.method == "POST":
            assert request.headers["X-RestLi-Method"] == "PARTIAL_UPDATE"
            self.status[path.rsplit("/", 1)[1]] = json.loads(request.content)["patch"]["$set"]["status"]
            return httpx.Response(204)
        if path == "/adAccounts/sample":
            return httpx.Response(200, json={"currency": "USD"})
        if path == "/adAccounts/sample/adCampaigns/100":
            return httpx.Response(200, json=self.campaign)
        if path.startswith("/adAccounts/sample/adCampaigns/"):
            key = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"status": self.status[key], "format": "SINGLE_VIDEO", "dailyBudget": {
                "amount": self.budget[key], "currencyCode": "USD"}, "targetingCriteria": self.targeting[key]})
        if path == "/adAccounts/sample/creatives":
            return elements([])
        if path == "/adTargetTemplates":
            assert query["account"] == "urn:li:sponsoredAccount:sample" and query["sortField"] == "NAME"
            return elements([{"id": 31, "name": "Architects, Midwest", "approximateMemberCount": 52000,
                              "targetingCriteria": {"include": {"and": [
                                  {"or": {FACET + "locations": [CHICAGO]}},
                                  {"or": {FACET + "jobFunctions": ["urn:li:function:2"]}}]}}}])
        if path == "/dmpSegments":
            if not self.segments:
                return httpx.Response(403)
            return elements([{"id": 5, "name": "Customer companies", "type": "COMPANY_LIST_UPLOAD", "destinations": [
                {"destinationSegmentId": "urn:li:adSegment:64", "status": "READY", "audienceSize": 18000}]}])
        if path == "/adTargetingEntities":
            raw = unquote(str(request.url.query, "ascii"))
            names = {US: "United States", CHICAGO: "Greater Chicago Area", CONSTRUCTION: "Construction",
                     "urn:li:function:2": "Arts and Design", "urn:li:seniority:9": "Owner",
                     "urn:li:seniority:8": "Partner"}
            if query["q"] == "urns":
                return elements([{"urn": urn, "name": name} for urn, name in names.items() if urn in raw])
            if query["q"] == "typeahead":
                assert query["facet"] == FACET + "locations" and query["query"] == "chicago"
                return elements([{"urn": CHICAGO, "name": "Greater Chicago Area", "facetUrn": FACET + "locations"}])
            assert query["q"] == "adTargetingFacet" and query["facet"] == FACET + "seniorities"
            return elements([{"urn": urn, "name": names[urn]} for urn in ("urn:li:seniority:9", "urn:li:seniority:8")])
        return httpx.Response(404)


@pytest.fixture
def sample(db, settings):
    """The sample workspace with ad writes on: a LinkedIn line (100) and a Facebook line (101) in one account."""
    today = now().date()
    seed(db, settings, today)
    settings.meta_ads_token = settings.ads_linkedin_token = SecretStr("test")
    settings.ads_enabled = settings.ads_writes_enabled = True
    state = policy(db)
    state.started, state.mode = today - timedelta(days=21), "managed"
    db.commit()
    return {line.platform: line for line in db.scalars(select(AdLine))}


def read(db, settings, api):
    with api.client() as client:
        return {key: targeting.sync_account(db, settings, lines, client) for key, lines in targeting.accounts(db).items()}


def held(db, network, kind):
    return {t.name: t for t in db.scalars(select(AdTarget).where(AdTarget.network == network, AdTarget.kind == kind))}


def test_reads_each_lines_targeting_and_the_accounts_audiences(db, settings, sample):
    api = Platforms()
    problems = read(db, settings, api)
    assert not api.sent  # Reading changes nothing on the platforms.
    facebook, linkedin = sample["facebook"], sample["linkedin"]
    assert facebook.targeting["summary"] == "US · Ages 30+; and Interests: Home improvement · Shows on Facebook (feed)"
    assert "Advantage+ audience is on" in facebook.targeting["notes"][0]
    assert linkedin.targeting["summary"] == "United States · Industries: Construction · Shows on LinkedIn"
    assert "audience expansion is on" in linkedin.targeting["notes"][0]
    saved = held(db, "meta", "saved")
    assert list(saved) == ["Remodelers in Texas"] and saved["Remodelers in Texas"].size == 410000
    assert saved["Remodelers in Texas"].detail == "Texas · Ages 35+; and Interests: Renovation"
    custom = held(db, "meta", "custom")
    assert custom["Past project inquiries"].detail == "Customer list" and custom["Past project inquiries"].usable
    assert not custom["Site visitors"].usable and custom["Site visitors"].size is None
    template = held(db, "linkedin", "saved")["Architects, Midwest"]
    assert template.detail == "Greater Chicago Area · Job functions: Arts and Design" and template.size == 52000
    # LinkedIn shares matched audiences only with apps in its Audiences program. The rest is still read.
    assert not problems[("meta", "sample")] and "rw_dmp_segments" in problems[("linkedin", "sample")][0]
    assert "HTTP 403" in db.get(AdAccountSync, ("linkedin", "sample")).audiences_error
    assert not held(db, "linkedin", "custom")
    api.segments = True
    assert not read(db, settings, api)[("linkedin", "sample")]
    assert held(db, "linkedin", "custom")["Customer companies"].remote_id == "urn:li:adSegment:64"
    assert db.get(AdAccountSync, ("linkedin", "sample")).audiences_error == ""
    # An audience deleted on the platform leaves Studio at the next read. A failed read keeps what was known.
    api.segments = False
    read(db, settings, api)
    assert held(db, "linkedin", "custom")


def test_the_daily_job_reads_targeting_without_raising_an_alert(db, settings, sample):
    api = Platforms()
    with api.client() as client, patch.object(jobs, "sync_line"), patch.object(jobs.ad_results, "sync_account"), \
            patch.object(jobs, "weekly_cycle"), patch.object(jobs, "trends"):
        jobs.run_daily(db, settings, client, now().date())
    assert sample["facebook"].targeting and held(db, "linkedin", "saved")
    assert not [e for e in db.scalar(select(AdAudit).where(AdAudit.action == "daily")).details["errors"]
                if e.startswith("targeting")]


def test_searches_each_platforms_own_targeting_options(db, settings, sample):
    api = Platforms()
    with api.client() as client:
        place, = targeting.search(db, settings, client, "facebook", "location", " Chicago ")
        assert (place.name, place.detail, place.spec) == ("Chicago", "City · Illinois, United States", {"type": "city"})
        title, = targeting.search(db, settings, client, "instagram", "job_title", "contractor")
        assert title.kind == "job_title" and title.size == 2_000_000_000  # Fits a 32-bit column.
        metro, = targeting.search(db, settings, client, "linkedin", "location", "chicago")
        assert metro.remote_id == CHICAGO
        owners = targeting.search(db, settings, client, "linkedin", "seniority", "own")
        assert [t.name for t in owners] == ["Owner"]
        assert len(targeting.search(db, settings, client, "linkedin", "seniority", "")) == 2
        with pytest.raises(ValueError, match="Search one of these platforms"):
            targeting.search(db, settings, client, "linkedin", "behavior", "x")
        with pytest.raises(ValueError, match="Microsoft Advertising: location;"):
            targeting.search(db, settings, client, "microsoft", "interest", "x")
        found = research.dispatch(db, settings, "find_targeting", {"platform": "linkedin", "kind": "location",
                                                                  "query": "chicago"}, now().date(), client)
        assert found["options"] == [{"ref": metro.id, "kind": "location", "name": "Greater Chicago Area",
                                     "detail": "", "people": None}]
    # Searching twice keeps one row per option.
    assert db.scalars(select(AdTarget).where(AdTarget.remote_id == CHICAGO)).one().id == metro.id


def test_creates_a_paused_meta_line_in_another_place_and_registers_it_inactive(db, settings, sample):
    api, today = Platforms(), now().date()
    model = sample["facebook"]
    with api.client() as client:
        place, = targeting.search(db, settings, client, "facebook", "location", "Chicago")
        db.commit()
        spec = LineSpec(like_line=model.id, audience="homeowners", daily_cents=1500, locations=[place.id],
                        reason="Compare Chicago with the national line.")
        made = targeting.create_line(db, settings, client, spec, "weekly-agent", today)
        assert made.state == "created" and len(api.sent) == 1
        form = dict(httpx.QueryParams(api.sent[0].content.decode()))
        sent = json.loads(form.pop("targeting"))
        # The campaign, bidding and placements come from the line copied. Only the place differs.
        assert form == {"name": made.plan["name"], "campaign_id": "27", "daily_budget": "1500", "status": "PAUSED",
                        "billing_event": "IMPRESSIONS", "optimization_goal": "LINK_CLICKS",
                        "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
                        "promoted_object": '{"pixel_id": "9", "custom_event_type": "LEAD"}'}
        assert sent == {"geo_locations": {"cities": [{"key": "2438177"}]}, "age_min": 30, "age_max": 65,
                        "flexible_spec": [{"interests": [{"id": "6003", "name": "Home improvement"}]}],
                        "publisher_platforms": ["facebook"], "facebook_positions": ["feed"],
                        "targeting_automation": {"advantage_audience": 0}}
        line = db.get(AdLine, made.line_id)
        assert (line.pool, line.active, line.audience, line.location, line.daily_cents) == (
            "test", False, "homeowners", "Chicago", 1500)
        assert line.budget_id == "555" and line.campaign_ids == model.campaign_ids
        # The line shows what Meta stored, read back after it was made.
        assert line.targeting["summary"] == made.plan["summary"] == ("Chicago · Ages 30+; and Interests: Home improvement · Shows on Facebook (feed)")
        assert not line.targeting["notes"]
        assert re.fullmatch(r"Studio test [0-9a-f]{6} · Homeowners and other individuals · Chicago", made.plan["name"])
        # Asked again in the same review, the line is made once.
        assert targeting.create_line(db, settings, client, spec, "weekly-agent", today).id == made.id
        assert len(api.sent) == 1
    claimed, created = db.scalars(select(AdAudit).where(AdAudit.action.in_(["line_create_claim", "line_created"]))
                                  .order_by(AdAudit.id)).all()
    assert (claimed.action, created.action, created.subject) == ("line_create_claim", "line_created", line.id)


def test_creates_a_linkedin_line_for_another_audience(db, settings, sample):
    api, today = Platforms(), now().date()
    api.segments = True
    read(db, settings, api)
    model = sample["linkedin"]
    with api.client() as client:
        owner, _ = targeting.search(db, settings, client, "linkedin", "seniority", "")
        companies = held(db, "linkedin", "custom")["Customer companies"]
        db.commit()
        spec = LineSpec(like_line=model.id, audience="business", daily_cents=1500, include=[[owner.id], [companies.id]],
                        reason="Reach owners at customer-like companies.")
        made = targeting.create_line(db, settings, client, spec, "weekly-agent", today)
    body = json.loads(api.sent[0].content)
    assert body.pop("runSchedule")["start"] > 1_700_000_000_000
    assert body == {
        "campaignGroup": "urn:li:sponsoredCampaignGroup:7", "type": "SPONSORED_UPDATES",
        "objectiveType": "WEBSITE_VISITS", "costType": "CPM", "format": "SINGLE_VIDEO",
        "locale": {"country": "US", "language": "en"}, "offsiteDeliveryEnabled": False,
        "politicalIntent": "NOT_POLITICAL", "unitCost": {"amount": "12", "currencyCode": "USD"},
        "account": "urn:li:sponsoredAccount:sample", "name": made.plan["name"], "status": "PAUSED",
        "audienceExpansionEnabled": False, "dailyBudget": {"amount": "15.00", "currencyCode": "USD"},
        # The place and the interface language stay. Who is reached is replaced.
        "targetingCriteria": {"include": {"and": [
            {"or": {FACET + "locations": [US]}},
            {"or": {FACET + "interfaceLocales": [ENGLISH]}},
            {"or": {FACET + "seniorities": ["urn:li:seniority:9"]}},
            {"or": {FACET + "audienceMatchingSegments": ["urn:li:adSegment:64"]}},
        ]}},
    }
    line = db.get(AdLine, made.line_id)
    assert (line.audience, line.location, line.active, line.budget_id) == ("business", model.location, False, "555")
    assert made.plan["summary"] == ("United States · Seniority: Owner; and Audiences: Customer companies"
                                    " · Shows on LinkedIn")
    assert line.targeting["summary"] == made.plan["summary"] and not line.targeting["notes"]


def test_a_line_the_platform_stored_differently_says_so_before_anyone_turns_it_on(db, settings, sample):
    api, today = Platforms(), now().date()
    api.widen = True
    with api.client() as client:
        place, = targeting.search(db, settings, client, "facebook", "location", "Chicago")
        made = targeting.create_line(db, settings, client, LineSpec(
            like_line=sample["facebook"].id, audience="homeowners", daily_cents=1500, locations=[place.id],
            reason="Compare Chicago with the national line."), "weekly-agent", today)
    line = db.get(AdLine, made.line_id)
    assert line.targeting["summary"].startswith("Illinois · ") and made.plan["summary"].startswith("Chicago · ")
    assert "differs from what Studio sent" in line.targeting["notes"][0]
    with TestClient(create_app(settings)) as web:
        assert "differs from what Studio sent" in web.get("/admin/ads?tab=lines").text


def test_a_saved_audience_or_an_exact_copy_can_be_the_new_line(db, settings, sample):
    api, today = Platforms(), now().date()
    read(db, settings, api)
    with api.client() as client:
        texas = held(db, "meta", "saved")["Remodelers in Texas"]
        architects = held(db, "linkedin", "saved")["Architects, Midwest"]
        made = targeting.create_line(db, settings, client, LineSpec(
            like_line=sample["facebook"].id, audience="homeowners", location="Texas", daily_cents=1000,
            saved_audience=texas.id, reason="Use the audience the team already saved."), "weekly-agent", today)
        sent = json.loads(dict(httpx.QueryParams(api.sent[0].content.decode()))["targeting"])
        assert sent == {"publisher_platforms": ["facebook"], "facebook_positions": ["feed"], "age_min": 35,
                        "geo_locations": {"regions": [{"key": "3886", "name": "Texas"}]},
                        "flexible_spec": [{"interests": [{"id": "6004", "name": "Renovation"}]}],
                        "targeting_automation": {"advantage_audience": 0}}
        assert made.plan["location"] == "Texas"
        targeting.create_line(db, settings, client, LineSpec(
            like_line=sample["linkedin"].id, audience="trade", daily_cents=1000, saved_audience=architects.id,
            reason="Use the audience the team already saved."), "weekly-agent", today)
        criteria = json.loads(api.sent[1].content)["targetingCriteria"]["include"]["and"]
        assert criteria == [{"or": {FACET + "locations": [CHICAGO]}}, {"or": {FACET + "jobFunctions": ["urn:li:function:2"]}},
                            {"or": {FACET + "interfaceLocales": [ENGLISH]}}]
        # Nothing replaced: two lines that match the one copied, for a test of the ad itself.
        copies = [targeting.create_line(db, settings, client, LineSpec(
            like_line=sample["linkedin"].id, audience="trade", daily_cents=1000, arm=arm, reason="A matched arm."),
            "weekly-agent", today) for arm in ("control", "variant", "variant")]
        assert copies[0].line_id != copies[1].line_id and copies[1].id == copies[2].id and len(api.sent) == 4
        for request in api.sent[2:]:
            assert json.loads(request.content)["targetingCriteria"] == api.campaign["targetingCriteria"]
        with pytest.raises(ValueError):
            LineSpec(like_line=sample["linkedin"].id, audience="trade", daily_cents=1000, arm="third", reason="No such arm.")
        with pytest.raises(ValueError, match="already says who"):
            targeting.create_line(db, settings, client, LineSpec(
                like_line=sample["facebook"].id, audience="homeowners", daily_cents=1000, saved_audience=texas.id,
                exclude=[held(db, "meta", "custom")["Past project inquiries"].id], reason="Both at once."),
                "weekly-agent", today)


def test_a_line_is_only_built_from_what_the_platform_described_and_within_the_reserve(db, settings, sample):
    api, today = Platforms(), now().date()
    read(db, settings, api)
    model = sample["facebook"]
    spec = dict(like_line=model.id, audience="homeowners", daily_cents=1500, reason="A new place to try.")
    with api.client() as client:
        metro, = targeting.search(db, settings, client, "linkedin", "location", "chicago")
        waiting = held(db, "meta", "custom")["Site visitors"]
        db.commit()
        for field, value in (("locations", ["made-up"]), ("locations", [metro.id]), ("include", [[waiting.id]]),
                             ("saved_audience", held(db, "linkedin", "saved")["Architects, Midwest"].id)):
            with pytest.raises(ValueError, match="returned for this platform"):
                targeting.create_line(db, settings, client, LineSpec(**spec | {field: value}), "weekly-agent", today)
        # Two arms for 14 days must fit the month's testing reserve: 12% of $4,000 over 28 line-days.
        with pytest.raises(ValueError, match="at most 1714"):
            targeting.create_line(db, settings, client, LineSpec(**spec | {"daily_cents": 1715}), "weekly-agent", today)
        bing = register(db, LineInput(platform="microsoft", account="120", report_id="42", budget_id="42",
                                      daily_cents=1000, currency="USD"), "admin")
        db.commit()
        with pytest.raises(ValueError, match="Copy a registered line on Meta, LinkedIn, X, TikTok, Pinterest, "
                                             "Google Ads, ChatGPT Ads or Reddit"):
            targeting.create_line(db, settings, client, LineSpec(**spec | {"like_line": bing.id}),
                                  "weekly-agent", today)
        with pytest.raises(ValueError, match="listed audience|Choose a listed"):
            targeting.create_line(db, settings, client, LineSpec(**spec | {"audience": "plumbers"}), "weekly-agent", today)
        for change in ({"mode": "recommend"}, {"killed": True}):
            state = policy(db)
            before = {key: getattr(state, key) for key in change}
            for key, value in change.items():
                setattr(state, key, value)
            db.commit()
            with pytest.raises(ValueError, match="managed rollout|stopped"):
                targeting.create_line(db, settings, client, LineSpec(**spec), "weekly-agent", today)
            for key, value in before.items():
                setattr(policy(db), key, value)
            db.commit()
        settings.ads_writes_enabled = False
        with pytest.raises(ValueError, match="Ad writes are off"):
            targeting.create_line(db, settings, client, LineSpec(**spec), "weekly-agent", today)
    assert not api.sent and not db.scalars(select(AdLineRequest)).all()


@pytest.mark.parametrize("platform,said", [("facebook", "Your daily budget must be at least"),
                                           ("linkedin", "below the minimum of 10.00 USD")])
def test_a_refusal_is_recorded_with_the_platforms_reason_and_an_unanswered_request_is_never_repeated(
        db, settings, sample, platform, said):
    api, today = Platforms(), now().date()
    spec = dict(like_line=sample[platform].id, audience="trade", daily_cents=400, reason="A small first test.")
    lines = len(db.scalars(select(AdLine)).all())
    with api.client() as client:
        api.refuse = True
        with pytest.raises(ValueError, match=said):
            targeting.create_line(db, settings, client, LineSpec(**spec), "weekly-agent", today)
        refused = db.scalars(select(AdLineRequest)).one()
        assert refused.state == "refused" and said in refused.detail and not refused.line_id
        # A refusal doesn't use up the week's lines, and the agent is told why.
        told = research.dispatch(db, settings, "create_test_line", spec | {"daily_cents": 500}, today, client)
        assert told["status"] == "not_created" and said in told["reason"]
        assert research.dispatch(db, settings, "create_test_line", spec | {"audience": "plumbers"}, today,
                                 client)["status"] == "not_created"
        api.refuse, api.fail = False, True
        with pytest.raises(ValueError, match="didn't confirm the line"):
            targeting.create_line(db, settings, client, LineSpec(**spec | {"daily_cents": 600}), "weekly-agent", today)
        api.fail = False
        sent = len(api.sent)
        again = targeting.create_line(db, settings, client, LineSpec(**spec | {"daily_cents": 600}), "weekly-agent", today)
        assert again.state == "uncertain" and "Look for" in again.detail and len(api.sent) == sent
    assert len(db.scalars(select(AdLine)).all()) == lines
    assert db.scalar(select(AdAudit.id).where(AdAudit.action == "line_create_unverified"))


def test_studio_creates_at_most_six_lines_a_week(db, settings, sample):
    api, today = Platforms(), now().date()
    with api.client() as client:
        for cents in range(1000, 1600, 100):
            targeting.create_line(db, settings, client, LineSpec(
                like_line=sample["facebook"].id, audience="homeowners", daily_cents=cents, reason="Matched arm."),
                "weekly-agent", today)
        with pytest.raises(ValueError, match="at most 6 test lines a week"):
            targeting.create_line(db, settings, client, LineSpec(
                like_line=sample["facebook"].id, audience="homeowners", daily_cents=1600, reason="One too many."),
                "weekly-agent", today)
    assert len(api.sent) == 6


@pytest.mark.parametrize("platform", ["facebook", "linkedin"])
def test_a_person_turns_a_created_line_on_before_it_can_carry_an_arm(db, settings, sample, platform):
    api, today = Platforms(), now().date()
    with api.client() as client:
        made = targeting.create_line(db, settings, client, LineSpec(
            like_line=sample[platform].id, audience="trade", daily_cents=1000, reason="Matched arm."),
            "weekly-agent", today)
        line = db.get(AdLine, made.line_id)
        assert targeting.can_turn_on(db, line) and not targeting.can_turn_on(db, sample[platform])
        with pytest.raises(ValueError, match="Only a paused test line that Studio created"):
            targeting.turn_on(db, settings, client, sample[platform].id, "admin", today)
        settings.ads_writes_enabled = False
        with pytest.raises(ValueError, match="Ad writes are off"):
            targeting.turn_on(db, settings, client, line.id, "admin", today)
        settings.ads_writes_enabled = True
        assert api.status["555"] == "PAUSED"
        targeting.turn_on(db, settings, client, line.id, "admin", today)
        assert api.status["555"] == "ACTIVE" and line.active and not targeting.can_turn_on(db, line)
    assert [a.action for a in db.scalars(select(AdAudit).where(AdAudit.subject == line.id).order_by(AdAudit.id))] == [
        "register", "line_created", "line_on_claim", "line_on"]


def test_a_line_that_already_holds_ads_is_not_turned_on_from_studio(db, settings, sample):
    api, today = Platforms(), now().date()
    with api.client() as client:
        made = targeting.create_line(db, settings, client, LineSpec(
            like_line=sample["facebook"].id, audience="trade", daily_cents=1000, reason="Matched arm."),
            "weekly-agent", today)

    def with_ads(request):
        if request.url.path.endswith("/ads"):
            return httpx.Response(200, json={"data": [{"id": "1"}]})
        return api.answer(request)

    with httpx.Client(transport=httpx.MockTransport(with_ads)) as client:
        with pytest.raises(ValueError, match="already holds ads"):
            targeting.turn_on(db, settings, client, made.line_id, "admin", today)
    assert api.status["555"] == "PAUSED" and not db.get(AdLine, made.line_id).active


def test_the_weekly_review_sees_what_exists_and_plans_an_experiment_on_the_lines_it_made(db, settings, sample):
    api, today = Platforms(), now().date()
    read(db, settings, api)
    tools = {t["name"]: t for t in research.TOOLS}
    assert {"like_line", "audience", "daily_cents", "reason"} <= set(tools["create_test_line"]["input_schema"]["required"])
    seen = research.dispatch(db, settings, "get_platform_targeting", {"platform": "facebook"}, today)
    assert seen["can_create_lines"] and seen["max_daily_cents"] == 1714 and "job_title" in seen["search_kinds"]
    assert [a["name"] for a in seen["saved_audiences"]] == ["Remodelers in Texas"]
    assert [(a["name"], a["usable"]) for a in seen["custom_audiences"]] == [("Past project inquiries", True),
                                                                           ("Site visitors", False)]
    assert seen["lines"][0]["targets"] == "US · Ages 30+; and Interests: Home improvement · Shows on Facebook (feed)"
    assert "rw_dmp_segments" in research.dispatch(db, settings, "get_platform_targeting", {"platform": "linkedin"},
                                                  today)["unread"][0]
    listed = next(row for row in research.performance(db, today)["paid_lines"] if row["platform"] == "linkedin")
    assert listed["targets"] == "United States · Industries: Construction · Shows on LinkedIn"
    with pytest.raises(ValueError, match="Ad platform access is off"):
        research.dispatch(db, settings, "find_targeting", {"platform": "facebook", "kind": "location", "query": "x"}, today)
    # Studio creates Pinterest lines too, once a Pinterest line is registered to copy.
    elsewhere = research.dispatch(db, settings, "get_platform_targeting", {"platform": "pinterest"}, today)
    assert (elsewhere["can_create_lines"], elsewhere["recommended"], elsewhere["search_kinds"]) == (False, [], ["location"])
    assert elsewhere["why_not"] == "No line is registered here."
    ads_only = research.dispatch(db, settings, "get_platform_targeting", {"platform": "microsoft"}, today)
    assert ads_only["why_not"] == ("Studio reads targeting on Microsoft Advertising but doesn't create lines there. "
                                   "Use recommend_targeting to ask an administrator for the test line.")
    state = policy(db)
    state.mode = "recommend"
    db.commit()
    assert "managed rollout" in research.dispatch(db, settings, "get_platform_targeting", {"platform": "facebook"},
                                                  today)["why_not"]
    state.mode = "managed"
    db.commit()
    with api.client() as client:
        place, = targeting.search(db, settings, client, "linkedin", "location", "chicago")
        arms = [research.dispatch(db, settings, "create_test_line", dict(
            like_line=sample["linkedin"].id, audience="trade", daily_cents=500, reason="Location test arm.", **change),
            today, client) for change in ({"location": "United States"}, {"locations": [place.id]})]
        assert [arm["status"] for arm in arms] == ["created", "created"] and "turns it on" in arms[0]["next"]
        assert arms[1]["targets"] == "Greater Chicago Area · Industries: Construction · Shows on LinkedIn"
        control, variant = (db.get(AdLine, arm["line"]) for arm in arms)
        assert (control.location, variant.location) == ("United States", "Greater Chicago Area")
        source = db.scalar(select(Post).where(Post.platform == "linkedin"))
        spec = ExperimentInput(source_id=source.id, hypothesis="Chicago firms respond more than the country as a whole.",
                               tag="location", value="Greater Chicago Area", location="United States", audience="trade",
                               cap_cents=14000, control_line=control.id, variant_line=variant.id)
        row = experiments.propose_experiment(db, spec, today, "weekly-agent")
        assert row.arms["planned_lines"] == {"control": control.id, "variant": variant.id}
        with pytest.raises(ValueError, match="two different registered test lines"):
            experiments.propose_experiment(db, spec.model_copy(update={"variant_line": control.id}), today, "admin")
        # The lines' labels match the arms, so the split can start once a person has turned both on.
        assert experiments.targeting_issue(row, control, variant) == ""
        for line in (control, variant):
            targeting.turn_on(db, settings, client, line.id, "admin", today)
        assert control.active and variant.active


def test_the_lines_page_shows_platform_targeting_audiences_and_the_turn_on_step(db, settings, sample):
    api, today = Platforms(), now().date()
    read(db, settings, api)
    with api.client() as client:
        made = targeting.create_line(db, settings, client, LineSpec(
            like_line=sample["facebook"].id, audience="homeowners", location="Texas", daily_cents=1000,
            saved_audience=held(db, "meta", "saved")["Remodelers in Texas"].id,
            reason="Use the audience the team already saved."), "weekly-agent", today)
    with TestClient(create_app(settings)) as web, patch("social.ads.crm.client", api.client):
        page = web.get("/admin/ads?tab=lines").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        for shown in ("Targeting on Meta", "US · Ages 30+; and Interests: Home improvement", "Advantage+ audience is on",
                      "Targeting on LinkedIn", "Audiences in your ad accounts", "Remodelers in Texas", "Customer list",
                      "Not ready to use", "Architects, Midwest", "52,000", "rw_dmp_segments", "Test lines Studio created",
                      "Created paused by Studio", "Waiting for you to turn it on", "Use the audience the team already saved.",
                      'action="/forms/ads/line_on"', "Read targeting and audiences from the ad platforms"):
            assert shown in page, shown
        assert page.count('action="/forms/ads/line_on"') == 1
        page = web.post("/forms/ads/line_on", data={"csrf": csrf, "tab": "lines", "id": made.line_id}).text
        assert "confirmed the line is on" in page and 'action="/forms/ads/line_on"' not in page
        assert "Waiting for you to turn it on" not in page
        refused = web.post("/forms/ads/line_on", data={"csrf": csrf, "tab": "lines", "id": made.line_id}).text
        assert "Studio already shows this line as on." in refused
        api.segments = True
        page = web.post("/forms/ads/audiences", data={"csrf": csrf, "tab": "lines"}).text
        # The sample's X and TikTok lines aren't connected here, so they are named as not read.
        assert "Read what the platforms shared. Not read: TikTok: Connect the tiktok ads account. X: " in page
        assert "Customer companies" in page
        assert "Line turned on" in web.get("/admin/ads?tab=activity").text
    assert api.status["555"] == "ACTIVE"


def test_the_bind_form_offers_the_planned_lines(db, settings, sample):
    api, today = Platforms(), now().date()
    source = db.scalar(select(Post).where(Post.platform == "linkedin"))
    with api.client() as client:
        control, variant = (db.get(AdLine, targeting.create_line(db, settings, client, LineSpec(
            like_line=sample["linkedin"].id, audience="trade", daily_cents=cents, reason="Matched arm."),
            "weekly-agent", today).line_id) for cents in (500, 501))
    row = experiments.propose_experiment(db, ExperimentInput(
        source_id=source.id, hypothesis="A question opens better than a statement.", tag="hook", value="question",
        audience="trade", cap_cents=14000, control_line=control.id, variant_line=variant.id), today, "weekly-agent")
    row.status = "drafted"
    db.commit()
    with TestClient(create_app(settings)) as web:
        page = web.get("/admin/ads?tab=experiments").text
    assert "The weekly review planned these two lines" in page and "Studio created them paused" in page
    assert re.search(rf'name="control_line".*?<option value="{control.id}" selected>[^<]*· paused', page, re.S)
    assert re.search(rf'name="variant_line".*?<option value="{variant.id}" selected>', page, re.S)


def test_migration_adds_targeting_without_touching_registered_lines(settings):
    cfg = Config("alembic.ini")
    engine = make_engine(settings.database_dsn)
    try:
        with patch("social.config.Settings", return_value=settings):
            command.upgrade(cfg, "a4d9e1c57b20")
            with engine.begin() as conn:
                with sessions(conn)() as db:
                    bootstrap(db)
                    db.commit()
                conn.execute(text(
                    "INSERT INTO ad_lines (id,campaign_ids,platform,network,account,budget_id,report_id,daily_cents,"
                    "active,pool,location,audience) VALUES ('line','[]','facebook','meta','111','222','222',1200,true,"
                    "'core','Dallas','trade')"
                ))
                conn.execute(text("INSERT INTO ad_account_syncs (network,account,error,list_error) "
                                  "VALUES ('meta','111','','')"))
            command.upgrade(cfg, "head")
            command.check(cfg)
            with sessions(engine)() as db:
                line = db.scalars(select(AdLine)).one()
                assert (line.audience, line.location, line.targeting) == ("trade", "Dallas", None)
                sync = db.get(AdAccountSync, ("meta", "111"))
                assert sync.audiences_at is None and sync.audiences_error == ""
                assert not db.scalars(select(AdTarget)).all() and not db.scalars(select(AdLineRequest)).all()
            command.downgrade(cfg, "a4d9e1c57b20")
            with engine.connect() as conn:
                assert conn.execute(text("SELECT id, audience FROM ad_lines")).one() == ("line", "trade")
                assert conn.execute(text("SELECT account FROM ad_account_syncs")).scalar_one() == "111"
                assert not conn.exec_driver_sql("PRAGMA foreign_key_check").all()
    finally:
        engine.dispose()
