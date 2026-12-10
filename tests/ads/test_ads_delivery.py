import json
from datetime import timedelta

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from social.ads import flights
from social.ads.data import LineInput, policy, register, replace_days
from social.ads.demo import seed
from social.ads.models import AdCreative, AdEvent, AdExperiment, AdPlaybook
from social.ads.optimization import experiments, research
from social.ads.promotions import creative, trafficking
from social.db import now
from social.models import Account, MediaCampaign


@pytest.fixture
def sample(db, settings):
    return seed(db, settings, now().date())


def test_staging_uses_one_geo_and_native_pause_with_provider_readback(db, settings, sample):
    today = now().date()
    spec = flights.FlightInput(
        event_id="sample-expo",
        campaign_id=db.scalar(select(MediaCampaign.id)),
        platform="facebook",
        account="act_123",
        parent_id="27",
        venue_timezone="America/Los_Angeles",
    )
    plan = flights.prepare(db, spec, today)
    assert (
        plan["payload"]["status"] == "PAUSED"
        and len(json.loads(plan["payload"]["targeting"])["geo_locations"]["custom_locations"]) == 1
    )
    assert plan["daily_cents"] * 6 * 3 <= 60000
    sent = []

    def transport(req):
        if req.method == "POST":
            sent.append(req)
            return httpx.Response(200, json={"id": "45"})
        if req.url.path.endswith("act_123"):
            return httpx.Response(200, json={"currency": "USD"})
        return httpx.Response(
            200, json={"account_id": "123", "daily_budget": plan["daily_cents"], "status": "PAUSED"}
        )

    settings.meta_ads_token = SecretStr("test")
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(ValueError, match="approved rollout"):
            flights.stage(db, settings, spec, "admin", client)
        assert not sent
        settings.ads_enabled = settings.ads_writes_enabled = True
        policy(db).started = today - timedelta(days=21)
        policy(db).mode = "managed"
        db.commit()
        line = flights.stage(db, settings, spec, "admin", client)
        assert not line.active and line.report_id == "45" and line.event_id == "sample-expo"
        with pytest.raises(ValueError, match="already exists"):
            flights.stage(db, settings, spec, "admin", client)
        assert len(sent) == 1
        assert db.get(AdEvent, spec.event_id).details["placements"]["meta"]["state"] == "staged"


@pytest.mark.parametrize(
    "network,params",
    [
        (
            "linkedin",
            {
                "geo_ids": {"Las Vegas": "123"},
                "industry_id": "48",
                "title_ids": {"General contractors": "36"},
            },
        ),
        ("tiktok", {"geo_ids": {"89109": "101"}}),
    ],
)
def test_event_targeting_uses_verified_local_ids(db, sample, network, params):
    base = dict(
        event_id="sample-expo",
        campaign_id=db.scalar(select(MediaCampaign.id)),
        platform=network,
        account="100",
        parent_id="23",
        venue_timezone="America/Los_Angeles",
    )
    with pytest.raises(ValueError):
        flights.prepare(db, flights.FlightInput(**base), now().date())
    placement = flights.prepare(db, flights.FlightInput(**base, **params), now().date())
    if network == "linkedin":
        facets = placement["payload"]["targetingCriteria"]["include"]["and"]
        assert len(facets) == 3
    else:
        assert placement["payload"]["location_ids"] == ["101"]


def run_split(db, e, *arms):
    """Report 14 matched days for an experiment's control and variant lines, then conclude it."""
    today = now().date()
    e.starts = today - timedelta(days=19)
    lines = []
    for i, results in enumerate(arms):
        line = register(
            db,
            LineInput(
                campaign_ids=[db.scalar(select(MediaCampaign.id))],
                platform=e.platform,
                account="test",
                report_id=str(300 + i),
                budget_id=str(300 + i),
                daily_cents=200,
                currency="USD",
                pool="test",
            ),
            "admin",
        )
        replace_days(
            db,
            line,
            e.starts,
            e.starts + timedelta(days=13),
            [dict(day=e.starts + timedelta(days=n), spend=200, impressions=1000, conversions=0, **results)
             for n in range(14)],
        )
        lines.append(line.id)
    e.status = "running"
    e.arms = e.arms | {"control_line": lines[0], "variant_line": lines[1]}
    db.commit()
    experiments.conclude(db, e, today)


def test_experiment_stop_and_human_playbook(db, sample):
    e = db.scalar(select(AdExperiment))
    run_split(db, e, dict(clicks=20), dict(clicks=90))
    # The platform didn't say which clicks opened the website, so all clicks are the early indicator.
    assert e.status == "winner" and e.result["probability"] > 0.9 and e.result["metric"] == "CTR (early indicator)"
    rev = experiments.propose_playbook(db, e)
    assert rev == experiments.propose_playbook(db, e)
    assert experiments.playbook(db, e.platform) == {}
    experiments.approve_playbook(db, rev, "named-admin")
    assert experiments.playbook(db, e.platform) == {"tone": "technical"}
    assert db.get(AdPlaybook, rev.id).actor == "named-admin"


def test_experiments_judge_early_on_website_clicks(db, sample):
    e = db.scalar(select(AdExperiment))
    # The variant's ads draw more clicks of every kind, but the control's send more people to the website.
    run_split(db, e, dict(clicks=40, website_clicks=30), dict(clicks=90, website_clicks=10))
    assert e.status == "retired" and e.result["probability"] < 0.1
    assert e.result["metric"] == "website click rate (early indicator)"


def test_weekly_agent_reads_shared_results_and_cannot_spend(db, settings, sample):
    from social.ads.models import AdDecision
    from social.events import convention_sources as calendars
    from social.models import ConventionSource
    from social.reporting import usage

    settings.ai_mode = "live"
    settings.ads_agent_enabled = True
    settings.anthropic_api_key = SecretStr("fixture-only")
    old = list(db.scalars(select(AdDecision.after)))
    decision = db.scalar(select(AdDecision).where(AdDecision.status == "pending"))
    today = now().date()
    source = calendars.SOURCES[0]
    event = calendars.Listing(
        "Sample Expo", source.sector, today, today + timedelta(days=1), "Atlanta", "Sample venue"
    ).record(source)
    db.add(ConventionSource(id=source.key, listings=[event], checked_at=now()))
    db.commit()
    responses = [
        {
            "stop_reason": "tool_use",
            "content": [
                {"type": "tool_use", "name": "get_performance", "id": "a", "input": {}},
                {"type": "tool_use", "name": "set_budget", "id": "b", "input": {"amount": 999}},
            ],
        },
        {
            "stop_reason": "tool_use",
            "content": [
                {
                    "type": "tool_use",
                    "name": "write_report",
                    "id": "c",
                    "input": {
                        "text": "Seventeen matched qualified leads.",
                        "selected_decision_ids": [decision.id],
                        "convention_priorities": [
                            {"event_id": event["id"], "rationale": "Consider the Atlanta venue this week."}
                        ],
                    },
                }
            ],
        },
        {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Recorded."}]},
    ]
    calls = []

    def handler(req):
        assert req.url.host == "api.anthropic.com" and req.headers["x-api-key"] == "fixture-only"
        body = json.loads(req.content)
        assert body["max_tokens"] == 64000 and body["output_config"]["effort"] == "xhigh"
        assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
        assert body["system"][0]["text"] == research.allocation_instructions()
        context = json.loads(body["messages"][0]["content"])
        assert context["allocation_plan"]["policy"]["monthly_cents"] == 400000
        assert "sources" in context["seasonality_calendar"]
        assert context["seasonality_calendar"]["events"] == [
            event | {"flight": None, "venue_needs_verification": False}
        ]
        calls.append(body)
        return httpx.Response(
            200, json=responses[len(calls) - 1] | {"usage": {"input_tokens": 123, "output_tokens": 55}}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        report = research.weekly_agent(db, settings, c, now().date())
    assert calls[1]["messages"][-1]["content"][1]["is_error"]
    assert "paid_lines" in calls[1]["messages"][-1]["content"][0]["content"]
    assert report.narrative == "Seventeen matched qualified leads."
    assert old == list(db.scalars(select(AdDecision.after)))
    assert report.data["reviewed_decisions"] == {decision.id: [decision.before, decision.after]}
    assert report.data["allocation_review"]["convention_priorities"][0]["event_id"] == event["id"]
    usage.flush(db)


def test_advertising_member_grant_refresh_and_static_token_precedence(db, settings, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from social import connections
    from social.ads.models import AdAuthorization, AdLine
    from social.ads.promotions import linkedin
    from social.ads.providers import AdsAPI
    from social.config import Settings

    monkeypatch.setenv("LINKEDIN_ADS_CLIENT_ID", "ad-app")
    monkeypatch.setenv("LINKEDIN_ADS_CLIENT_SECRET", "ad-secret")
    monkeypatch.setenv("META_ADS_TOKEN", "paid-meta")
    monkeypatch.setenv("CONVENTION_META_TOKEN", "legacy")
    env = Settings(_env_file=None)
    assert env.paid_meta_token() == "paid-meta"
    env.meta_ads_token = SecretStr("")
    assert env.paid_meta_token() == "legacy"
    settings.app_base_url = "https://studio.example.test"
    settings.linkedin_ads_client_id = env.linkedin_ads_client_id
    settings.linkedin_ads_client_secret = env.linkedin_ads_client_secret
    organic_credentials = db.get(Account, "linkedin").credentials
    url = connections.begin(db, settings, "linkedin_ads", "browser")
    query = parse_qs(urlsplit(url).query)
    scopes = query["scope"][0]
    assert set(scopes.split()) == {"r_ads", "rw_ads", "r_ads_reporting"}
    assert query["client_id"] == ["ad-app"] and query["redirect_uri"] == [
        settings.app_base_url + "/oauth/linkedin_ads/callback"
    ]
    state = query["state"][0]
    sponsored = connections.begin(db, settings, "linkedin_ads", "browser", sponsored_posts=True)
    upgraded = parse_qs(urlsplit(sponsored).query)
    assert set(upgraded["scope"][0].split()) == set(scopes.split()) | {"w_organization_social"}
    sent = []

    def exchange(req):
        form = parse_qs(req.content.decode())
        sent.append(form)
        assert form["client_secret"] == ["ad-secret"] and form["client_id"] == ["ad-app"]
        return httpx.Response(
            200,
            json={
                "access_token": "paid-" + str(len(sent)),
                "expires_in": 86400,
                "refresh_token": "renew-ad",
                "refresh_token_expires_in": 864000,
                "scope": scopes,
            },
        )

    line = AdLine(network="linkedin", account="100", budget_id="42")
    with httpx.Client(transport=httpx.MockTransport(exchange)) as client:
        with pytest.raises(connections.OAuthStateError):
            connections.callback(db, settings, "linkedin_ads", state, "code", "different", client)
        connections.callback(db, settings, "linkedin_ads", state, "code", "browser", client)
        with pytest.raises(connections.OAuthStateError):
            connections.callback(db, settings, "linkedin_ads", state, "code", "browser", client)
        assert AdsAPI(db, settings, line, client).headers["Authorization"] == "Bearer paid-1"
        linkedin.refresh(db, settings, client)
        assert sent[-1]["refresh_token"] == ["renew-ad"]
        db.commit()
        assert AdsAPI(db, settings, line, client).headers["Authorization"] == "Bearer paid-2"
        with pytest.raises(connections.OAuthStateError, match="did not grant"):
            connections.callback(db, settings, "linkedin_ads", upgraded["state"][0], "code", "browser", client)
        assert AdsAPI(db, settings, line, client).headers["Authorization"] == "Bearer paid-2"
        settings.ads_linkedin_token = SecretStr("manual")
        assert AdsAPI(db, settings, line, client).headers["Authorization"] == "Bearer manual"
    assert "paid-2" not in db.get(AdAuthorization, "linkedin_ads").credentials
    assert db.get(Account, "linkedin").credentials == organic_credentials


def test_dark_creative_cannot_escape_via_organic_retries(db, post, settings):
    from social.publishing import reposts, retries

    post.ad_only = True
    with pytest.raises(ValueError, match="paid creative"):
        retries.retry_post(db, settings, post, "admin")
    with pytest.raises(ValueError, match="organic feed"):
        reposts.create(db, settings, post, "admin", True)


def test_discovery_official_corroboration_and_cache(db, settings, monkeypatch):
    from social.ads import events

    settings.ads_predicthq_token = SecretStr("fixture-predicthq")
    today = now().date()
    url = "https://venue.example/calendar/expo"
    requests = []

    def answer(req):
        requests.append((req.url.host, req.url.path))
        if req.url.host == "api.predicthq.com":
            return httpx.Response(
                200,
                json={
                    "next": None,
                    "results": [
                        {
                            "id": "abc",
                            "title": "Sample Expo",
                            "start": str(today),
                            "end": str(today),
                            "location": [-115.2, 36.1],
                            "phq_attendance": 1000,
                        }
                    ],
                },
            )
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        return httpx.Response(200, text="<article>Sample Expo at the venue</article>")

    monkeypatch.setattr(events, "public_url", lambda value: value)
    monkeypatch.setattr(
        "social.providers.Claude.call",
        lambda *args: dict(
            name="Sample Expo", starts=today, ends=today, city="Las Vegas", relevance=0.8, attendance=1000
        ),
    )
    settings.ai_mode = "live"
    settings.ads_official_sources = json.dumps({url: {"authority": "venue", "event_id": "phq-abc"}})
    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        events.discover(db, settings, client, today)
        event = db.get(AdEvent, "phq-abc")
        assert event.status == "tentative"
        events.official_calendar(db, settings, client, today)
        assert event.status == "confirmed" and event.details["longitude"] == -115.2
        events.official_calendar(db, settings, client, today)
        assert requests.count(("venue.example", "/calendar/expo")) == 1


@pytest.mark.parametrize("platform", ["facebook", "instagram", "linkedin", "x", "tiktok", "pinterest"])
def test_create_and_verify_paused_promotions(db, settings, post, platform):
    campaign = MediaCampaign(name=post.campaign, brief={})
    db.add(campaign)
    db.flush()
    line = register(
        db,
        LineInput(
            campaign_ids=[campaign.id],
            platform=platform,
            account="100",
            report_id="30",
            budget_id="30",
            daily_cents=100,
            currency="USD",
        ),
        "admin",
    )
    post.platform = platform
    post.remote_id = "urn:li:share:430" if platform == "linkedin" else "430"
    if platform == "tiktok":
        from social.models import PostAvailability

        db.add(PostAvailability(post_id=post.id, public_ids=["430"], state="available"))
    db.get(Account, "facebook").external_id = "page"
    db.get(Account, "instagram").external_id = "actor"
    settings.ads_tiktok_identity_id = "fixture-ad-identity"
    row = AdCreative(id="creative", post_id=post.id, line_id=line.id, evidence={})
    calls = []

    class API:
        def request(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            if "boost_eligibility_info" in kwargs.get("params", {}).get("fields", ""):
                return {"boost_eligibility_info": {"eligible_for_boost": True}}
            if line.network == "meta":
                return {"id": "99", "status": "PAUSED"}
            if platform == "pinterest":
                return {"items": [{"data": {"id": "99"}}], "status": "PAUSED"}
            if platform == "x":
                if "line_items" in path:
                    return {"data": {"entity_status": "PAUSED", "campaign_id": "30"}}
                if method == "POST":
                    return {"data": [{"id": "99", "entity_status": "PAUSED"}]}
                return {"data": {"entity_status": "PAUSED"}}
            if platform == "tiktok":
                return {"ad_ids": ["99"], "list": [{"ad_id": "99", "operation_status": "DISABLE"}]}
            return {"intendedStatus": "PAUSED"}

        def create_linkedin(self, path, payload):
            calls.append(("POST", path, payload))
            return "urn:li:sponsoredCreative:99"

    api = API()
    payload = creative.existing_payload(db, api, post, line)
    remote = trafficking.create_paused(db, settings, row, api, post, line, payload)
    assert trafficking.read_creative(api, line, remote)[0]
    assert any(c[0] == "POST" for c in calls)
    if platform == "tiktok":
        assert calls[0][2]["body"]["creatives"][0]["tiktok_item_id"] == "430"
        assert calls[0][2]["body"]["creatives"][0]["operation_status"] == "DISABLE"
    if platform == "x":
        assert calls[0][0] == "GET" and "line_items" in calls[0][1]
        assert calls[1][2]["params"]["tweet_ids"] == "430"
