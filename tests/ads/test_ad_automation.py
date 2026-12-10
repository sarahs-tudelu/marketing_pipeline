"""The automation switches: what Studio does without a person once administrators allow it, and
turning advertising lines off and on from Studio."""

import json
import re
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import inspect, select

from social.ads import line_status, switches, targeting
from social.ads.data import LineInput, policy, register
from social.ads.models import AdAudit, AdCreative, AdExperiment, AdLine, AdPlaybook
from social.ads.optimization import autopilot, experiments, research
from social.ads.optimization.experiments import ExperimentInput
from social.ads.promotions import creative
from social.ads.providers import AdsAPI
from social.ads.targeting_providers.criteria import LineSpec
from social.app import create_app
from social.db import make_engine, now
from social.facts import content_digest, load_facts
from social.models import Account, FactSheet, Post, Transition
from social.publishing import post_actions
from social.publishing.gate import run_gate
from social.publishing.lifecycle import transition
from social.publishing.pipeline import draft, generate
from social.publishing.post_actions import apply_action
from social.storage import load_assets
from tests.ads import test_ad_targeting as accounts
from tests.ads.test_ad_targeting import Platforms, read

sample = accounts.sample  # The sample workspace with ad writes on, as the targeting tests use it


class Ads(Platforms):
    """The sample ad account, with lines that can be paused and ads that can be created and started."""

    def __init__(self):
        super().__init__()
        self.ads, self.made = {}, []  # Meta ads by ID, and (ad set, status) for each one created
        self.lose = False  # Change an ad, and lose the answer

    def meta(self, request, path, query):
        form = dict(httpx.QueryParams(request.content.decode())) if request.method == "POST" else {}
        if path == "101" and request.method == "GET":
            return httpx.Response(200, json=self.adset | {"status": self.status.get("101", "ACTIVE")})
        if path == "act_sample/adimages":
            return httpx.Response(200, json={"images": {"ad.jpg": {"hash": "h1"}}})
        if path == "act_sample/adcreatives":
            return httpx.Response(200, json={"id": "creative-" + str(len(self.sent))})
        if path == "act_sample/ads" and request.method == "POST":
            key = "ad-" + str(len(self.ads) + 1)
            self.ads[key] = form["status"]
            self.made.append((form["adset_id"], form["status"]))
            return httpx.Response(200, json={"id": key})
        if path in self.ads:
            if request.method == "POST":
                self.ads[path] = form["status"]
                if self.lose:
                    raise httpx.ReadTimeout("response lost", request=request)
                return httpx.Response(200, json={"success": True})
            return httpx.Response(200, json={"id": path, "status": self.ads[path], "effective_status": self.ads[path]})
        return super().meta(request, path, query)

    def linkedin(self, request, path, query):
        if path == "/adAccounts/sample/adCampaigns/100" and request.method == "GET":
            return httpx.Response(200, json=self.campaign | {"status": self.status.get("100", "ACTIVE")})
        return super().linkedin(request, path, query)


def allow(db, *keys):
    for key in keys:
        switches.change(db, key, True, "admin")
    db.commit()


def moves(db, post, actor=switches.ACTOR):
    return [(t.to_status, t.reason) for t in db.scalars(
        select(Transition).where(Transition.post_id == post.id, Transition.actor == actor).order_by(Transition.id))]


def actions(db, *prefixes):
    return [a.action for a in db.scalars(select(AdAudit).order_by(AdAudit.id)) if a.action.startswith(prefixes)]


def test_switches_keep_todays_behaviour_until_an_administrator_changes_one(db, settings, sample):
    on = {switch.key for switch, enabled in switches.states(db) if enabled}
    # What the weekly review already did stays on, and it promotes what wins. Nothing else a person did is taken over.
    assert on == {"agent_experiments", "agent_test_lines", "agent_targeting_advice", "agent_trend_media",
                  "agent_style_guidance", "agent_promote"}
    assert policy(db).automation is None
    switch = switches.change(db, "line_on", True, "admin")
    db.commit()
    assert switch.label == "Turn on test lines Studio created" and switches.on(db, "line_on")
    assert switches.since(policy(db), "line_on") <= now()
    with pytest.raises(ValueError, match="listed automation switch"):
        switches.change(db, "spend_everything", True, "admin")
    switches.change_all(db, True, "admin")
    assert all(enabled for _, enabled in switches.states(db))
    switches.change_all(db, False, "admin")
    assert not any(enabled for _, enabled in switches.states(db))
    assert actions(db, "switch") == ["switch_on", "switches_all_on", "switches_all_off"]


def test_administrators_set_the_switches_on_the_automation_page(db, settings, sample):
    with TestClient(create_app(settings)) as web:
        page = web.get("/admin/ads?tab=automation").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        for shown in ("What Studio does without a person", "Weekly review agent", "Reviews", "Experiments",
                      "Turn on test lines Studio created", "Approve ads that pass every check",
                      "Ask for a new caption when checks hold one", "Start experiment ads", "Run experiment steps now"):
            assert shown in page, shown
        assert page.count('role="switch"') == len(switches.SWITCHES)
        assert page.count('aria-checked="true"') == 6
        page = web.post("/forms/ads/switch", data={"csrf": csrf, "tab": "automation", "id": "ad_start",
                                                   "enabled": "true"}).text
        assert "Start experiment ads: on." in page and page.count('aria-checked="true"') == 7
        page = web.post("/forms/ads/switch_all", data={"csrf": csrf, "tab": "automation", "enabled": "false"}).text
        assert "Studio waits for a person at each step." in page and 'aria-checked="true"' not in page
        assert "Automation switch turned on" in web.get("/admin/ads?tab=activity").text
        refused = web.post("/forms/ads/automation_run", data={"csrf": csrf, "tab": "automation"}).text
        assert "Nothing was ready." in refused


def test_a_switched_off_agent_feature_is_not_offered_and_is_refused(db, settings, sample):
    today = now().date()
    assert "create_test_line" in {t["name"] for t in research.offered_tools(db)}
    switches.change(db, "agent_test_lines", False, "admin")
    switches.change(db, "agent_experiments", False, "admin")
    db.commit()
    names = {t["name"] for t in research.offered_tools(db)}
    assert not names & {"create_test_line", "propose_experiment", "request_variants"}
    assert {"get_performance", "get_platform_targeting", "queue_trend_draft", "write_report"} <= names
    with Platforms().client() as client:
        told = research.dispatch(db, settings, "create_test_line", {}, today, client)
    assert told["status"] == "not_created" and "turned off creating test lines" in told["reason"]
    with pytest.raises(ValueError, match="turned this off"):
        research.dispatch(db, settings, "propose_experiment", {}, today)
    seen = research.dispatch(db, settings, "get_platform_targeting", {"platform": "facebook"}, today)
    assert not seen["can_create_lines"] and "turned off" in seen["why_not"]


@pytest.mark.parametrize("platform", ["facebook", "linkedin"])
def test_a_person_turns_a_line_off_and_back_on_from_studio(db, settings, sample, platform):
    api, today, line = Ads(), now().date(), sample[platform]
    with api.client() as client:
        line_status.turn_off(db, settings, client, line.id, "admin")
        assert not line.active and api.status[line.budget_id] == "PAUSED"
        with pytest.raises(ValueError, match="already shows this line as off"):
            line_status.turn_off(db, settings, client, line.id, "admin")
        line_status.turn_on(db, settings, client, line.id, "admin", today)
        assert line.active and api.status[line.budget_id] == "ACTIVE"
        with pytest.raises(ValueError, match="already shows this line as on"):
            line_status.turn_on(db, settings, client, line.id, "admin", today)
    assert actions(db, "line_") == ["line_off_claim", "line_off", "line_on_claim", "line_on"]


def test_a_line_change_needs_ad_writes_and_is_never_assumed(db, settings, sample):
    api, today, line = Ads(), now().date(), sample["facebook"]
    with api.client() as client:
        settings.ads_writes_enabled = False
        with pytest.raises(ValueError, match="Ad writes are off"):
            line_status.turn_off(db, settings, client, line.id, "admin")
        settings.ads_writes_enabled = True
        policy(db).killed = True
        db.commit()
        with pytest.raises(ValueError, match="Ad changes are stopped"):
            line_status.turn_off(db, settings, client, line.id, "admin")
        policy(db).killed = False
        db.commit()
        assert not api.sent
        api.fail = True
        with pytest.raises(ValueError, match="didn't confirm the line is off"):
            line_status.turn_off(db, settings, client, line.id, "admin")
        db.refresh(line)
        assert line.active and actions(db, "line_") == ["line_off_claim", "line_off_unverified"]
        api.fail = False
        # Paused in the ad account by someone else: Studio's record catches up without another request.
        api.status["101"] = "PAUSED"
        sent = len(api.sent)
        line_status.turn_off(db, settings, client, line.id, "admin")
        assert not line.active and len(api.sent) == sent
        db.get(Account, "facebook").paused = True
        db.commit()
        with pytest.raises(ValueError, match="platform is paused in Studio"):
            line_status.turn_on(db, settings, client, line.id, "admin", today)


def test_turn_on_records_a_line_someone_turned_on_in_its_platform(db, settings, sample, monkeypatch):
    api, today, line = Ads(), now().date(), sample["facebook"]
    with api.client() as client:
        line_status.turn_off(db, settings, client, line.id, "admin")
        api.status["101"] = "ACTIVE"  # Turned back on in Ads Manager.
        sent = len(api.sent)
        assert line_status.turn_on(db, settings, client, line.id, "admin", today) is False
        assert line.active and len(api.sent) == sent
        assert db.scalars(select(AdAudit).order_by(AdAudit.id.desc())).first().details["found_on"]
    # Studio can't resume a Microsoft Advertising campaign. It records one a person resumed there.
    search = register(db, LineInput(campaign_ids=line.campaign_ids, platform="microsoft", account="120", report_id="7",
                                    budget_id="7", daily_cents=2000, currency="USD"), "admin")
    search.active = False
    db.commit()
    seen = {"budget": 0}

    class Console:
        def __init__(self, *_):
            pass

        def budget(self, line):
            return seen["budget"]

    monkeypatch.setattr(line_status, "AdsAPI", Console)
    with pytest.raises(ValueError, match="Turn the line on in the ad platform, then choose Turn on here"):
        line_status.turn_on(db, settings, None, search.id, "admin", today)
    seen["budget"] = 2000
    assert line_status.turn_on(db, settings, None, search.id, "admin", today) is False and search.active
    search.active, search.daily_cents = False, 0
    db.commit()
    with pytest.raises(ValueError, match="holds no daily budget"):
        line_status.turn_on(db, settings, None, search.id, "admin", today)


def test_the_lines_page_turns_a_line_off_and_on(db, settings, sample):
    api, line = Ads(), sample["facebook"]
    with TestClient(create_app(settings)) as web, patch("social.ads.crm.client", api.client):
        page = web.get("/admin/ads?tab=lines").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        assert page.count('action="/forms/ads/line_off"') == len(sample) and 'action="/forms/ads/line_on"' not in page
        page = web.post("/forms/ads/line_off", data={"csrf": csrf, "tab": "lines", "id": line.id}).text
        assert "confirmed the line is off. Its ads and budget are kept." in page
        assert page.count('action="/forms/ads/line_on"') == 1 and api.status["101"] == "PAUSED"
        page = web.post("/forms/ads/line_on", data={"csrf": csrf, "tab": "lines", "id": line.id}).text
        assert "The ads it holds are spending again." in page and 'action="/forms/ads/line_on"' not in page
        log = web.get("/admin/ads?tab=activity").text
        assert "Line turned off" in log and "Line turned on" in log
    assert api.status["101"] == "ACTIVE"


@pytest.mark.parametrize("platform", ["x", "tiktok", "pinterest"])
def test_x_tiktok_and_pinterest_lines_turn_off_and_on_too(db, settings, sample, connect_x_ads, platform):
    if platform == "x":
        connect_x_ads()
    else:
        setattr(settings, f"ads_{platform}_token", SecretStr("sample"))
    line = sample.get(platform) or register(db, LineInput(
        campaign_ids=sample["x"].campaign_ids, platform=platform, account="sample", report_id="104", budget_id="104",
        daily_cents=1800, currency="USD"), "admin")
    db.commit()
    asked = []
    on, off = {"tiktok": ("ENABLE", "DISABLE")}.get(platform, ("ACTIVE", "PAUSED"))

    def answer(request):
        path = request.url.path
        if request.method != "GET":
            body = json.loads(request.content) if request.content else {}
            asked.append(request.url.params.get("entity_status") or (body[0]["status"] if isinstance(body, list)
                                                                      else body["operation_status"]))
            return httpx.Response(200, json={"code": 0, "data": {}})
        status = asked[-1] if asked else on
        if platform == "x":
            data = {"data": [{"id": line.report_id}]} if path.endswith("/line_items") else {"data": {
                "currency": "USD", "timezone": "America/New_York", "entity_status": status,
                "daily_budget_amount_local_micro": line.daily_cents * 10000}}
        elif platform == "tiktok":
            data = {"code": 0, "data": {"list": [{
                "advertiser_id": "sample", "currency": "USD", "adgroup_id": line.budget_id,
                "budget_mode": "BUDGET_MODE_DAY", "budget": line.daily_cents / 100, "operation_status": status}]}}
        else:
            data = {"currency": "USD", "budget_type": "DAILY", "status": status,
                    "budget_in_micro_currency": line.daily_cents * 10000}
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        line_status.turn_off(db, settings, client, line.id, "admin")
        assert not line.active and asked == [off]
        line_status.turn_on(db, settings, client, line.id, "admin", now().date())
        assert line.active and asked == [off, on]


def waiting_post(db, settings, assets, *, ad_only=False):
    """A post the automated checks passed and left for a person's review."""
    facts = load_facts(db, settings.facts_path)
    post = draft(db, "linkedin", "test", [a.id for a in assets], facts.id, product="demo", ad_only=ad_only)
    generate(db, settings, post)
    run_gate(db, settings, post)
    assert post.status == "awaiting_review", moves(db, post, "pipeline")
    return post


def test_studio_approves_what_passed_every_check_once_administrators_allow_it(db, settings, assets):
    post, ad = waiting_post(db, settings, assets), waiting_post(db, settings, assets, ad_only=True)
    assert autopilot.review_queue(db, settings) == []
    allow(db, "review_posts")
    # It covers posts checked from then on, so a backlog nobody approved is not published by the switch.
    assert autopilot.review_queue(db, settings) == []
    for item in (post, ad):
        apply_action(db, settings, item, "check", "admin")
    assert autopilot.review_queue(db, settings)[0] == post.id
    db.refresh(post)
    db.refresh(ad)
    assert post.status in {"approved", "scheduled"} and ad.status == "awaiting_review"
    assert [reason for _, reason in moves(db, post)][:2] == [
        "Studio requested approval, as administrators allow; rerunning checks",
        "Approved without a person, as administrators allow; all checks passed"]
    allow(db, "review_ads")
    apply_action(db, settings, ad, "check", "admin")
    assert autopilot.review_queue(db, settings) == [ad.id]
    db.refresh(ad)
    assert ad.status == "approved"
    # A post a person stopped waits for a person.
    apply_action(db, settings, post, "stop", "admin")
    assert post.status == "awaiting_review" and autopilot.review_queue(db, settings) == []


def test_a_review_a_failed_service_interrupts_waits_while_the_rest_go_on(db, settings, assets, monkeypatch):
    first, second = waiting_post(db, settings, assets), waiting_post(db, settings, assets)
    allow(db, "review_posts")
    for item in (first, second):
        apply_action(db, settings, item, "check", "admin")
    real = post_actions.apply_action

    def interrupted(db, settings, post, action, actor, **more):
        if post.id == first.id:
            raise RuntimeError("The review service is down.")
        return real(db, settings, post, action, actor, **more)

    monkeypatch.setattr(autopilot, "later", {})
    monkeypatch.setattr(post_actions, "apply_action", interrupted)
    assert autopilot.review_queue(db, settings) == [second.id]
    monkeypatch.setattr(post_actions, "apply_action", real)
    # The worker passes every few seconds. It leaves the interrupted post for six hours.
    assert autopilot.review_queue(db, settings) == [] and autopilot.later[first.id] > now()
    autopilot.later.clear()
    assert autopilot.review_queue(db, settings) == [first.id]


def test_studio_asks_for_a_new_caption_when_checks_hold_one(db, settings, assets):
    post = waiting_post(db, settings, assets)
    allow(db, "rewrite_held")

    def hold():
        apply_action(db, settings, post, "check", "admin")
        db.refresh(post)
        post.caption += " guaranteed"
        post.status = "generated"
        db.commit()
        run_gate(db, settings, post)
        assert post.status == "held"

    hold()
    assert autopilot.review_queue(db, settings) == [post.id]
    db.refresh(post)
    asked = moves(db, post)
    assert asked[0][0] == "draft" and asked[0][1].startswith(
        "New caption requested: The automated checks held this caption. Write it again so it passes them. ")
    assert "banned phrase" in asked[0][1] and "guaranteed" not in post.caption and post.status == "awaiting_review"
    hold()
    assert autopilot.review_queue(db, settings) == [post.id]
    hold()
    # Twice is the limit. The post is left for a person.
    assert autopilot.review_queue(db, settings) == [] and post.status == "held"
    # A hold a caption can't fix is left alone too.
    other = waiting_post(db, settings, assets)
    transition(db, other, "held", "Delivery could not be confirmed")
    db.commit()
    assert autopilot.review_queue(db, settings) == []


@pytest.fixture
def planned(db, settings, sample, monkeypatch):
    """A location test on Facebook the weekly review proposed, with the two paused lines it created for the arms."""
    api, today = Ads(), now().date()
    read(db, settings, api)
    db.scalar(select(AdExperiment)).status = "retired"  # The sample's own experiment, so one is followed here.
    source = facebook_post(db, settings)
    with api.client() as client:
        place, = targeting.search(db, settings, client, "facebook", "location", "chicago")
        db.commit()
        control, variant = (db.get(AdLine, targeting.create_line(db, settings, client, LineSpec(
            like_line=sample["facebook"].id, audience="homeowners", daily_cents=500, arm=arm,
            reason="Location test arm.", **change), "weekly-agent", today).line_id)
            for arm, change in (("control", {"location": "United States"}), ("variant", {"locations": [place.id]})))
    row = experiments.propose_experiment(db, ExperimentInput(
        source_id=source.id, hypothesis="Chicago homeowners respond more than the country as a whole.", tag="location",
        value="Chicago", location="United States", audience="homeowners", cap_cents=14000,
        control_line=control.id, variant_line=variant.id), today, "weekly-agent")
    db.commit()
    # The live checks call the AI services. Here they pass.
    monkeypatch.setattr(creative, "evaluate", lambda db, settings, p, **_: ([], load_assets(db, p.asset_ids)))
    return api, row, control, variant


def facebook_post(db, settings):
    """A Facebook post in the sample campaign, with a landing page for its ads."""
    other = db.scalar(select(Post).where(Post.platform == "linkedin"))
    facts = db.get(FactSheet, other.facts_id)
    facts.document = facts.document | {"canonical_urls": ["https://tudelu.com/pergolas"]}
    db.get(Account, "facebook").external_id = "123"
    source = draft(db, "facebook", other.campaign, other.asset_ids, other.facts_id)
    generate(db, settings, source)
    return source


def approve(db, settings, post):
    apply_action(db, settings, post, "approve", "admin",
                 reviewed_digest=content_digest(post, load_assets(db, post.asset_ids)))
    db.refresh(post)
    assert post.status == "approved", moves(db, post, "admin")


def waiting(db, row):
    db.refresh(row)
    return row.arms.get("automation", {}).get("waiting")


def test_an_experiment_waits_for_a_person_at_each_step_until_its_switch_is_on(db, settings, planned):
    api, row, control, variant = planned
    today = now().date()
    with api.client() as client:
        assert autopilot.advance(db, settings, client, today) == []
        assert waiting(db, row) is None and row.status == "proposed" and not control.active
        allow(db, "experiment_ads")
        assert autopilot.advance(db, settings, client, today) == [f"experiment_ads {row.id}"]
        db.refresh(row)
        ad = db.get(Post, row.arms["control"])
        # Only where the lines run differs, so both arms run the one ad.
        assert row.status == "drafted" and row.arms["variant"] == ad.id and ad.status == "awaiting_review"
        allow(db, "experiment_start")
        assert autopilot.advance(db, settings, client, today) == []
        assert waiting(db, row) == "Both arms' ads must be approved before the experiment starts."
        approve(db, settings, ad)
        assert autopilot.advance(db, settings, client, today) == []
        assert waiting(db, row) == "Both planned lines must be on before the experiment starts."
        allow(db, "line_on")
        assert autopilot.advance(db, settings, client, today) == [
            f"line_on {control.id}", f"line_on {variant.id}", f"experiment_start {row.id}"]
        for item in (control, variant):
            db.refresh(item)
        assert waiting(db, row) is None and row.status == "running" and control.active and variant.active
        assert api.status == {"555": "ACTIVE", "556": "ACTIVE"} and not api.made
        # Running, with no ads on its lines: placing the ads and starting them each have their own switch.
        settings.ai_mode = "live"
        assert autopilot.advance(db, settings, client, today) == []
        allow(db, "ad_delivery")
        assert autopilot.advance(db, settings, client, today) == [
            f"ad_delivery {row.id} control", f"ad_delivery {row.id} variant"]
        placed = db.scalars(select(AdCreative).where(AdCreative.post_id == ad.id)).all()
        assert {c.status for c in placed} == {"created_paused"} and api.made == [("555", "PAUSED"), ("556", "PAUSED")]
        assert autopilot.advance(db, settings, client, today) == [] and set(api.ads.values()) == {"PAUSED"}
        allow(db, "ad_start")
        assert autopilot.advance(db, settings, client, today) == [
            f"ad_start {row.id} control", f"ad_start {row.id} variant"]
        for c in placed:
            db.refresh(c)
        assert {c.status for c in placed} == {"active"} and set(api.ads.values()) == {"ACTIVE"}
        assert autopilot.advance(db, settings, client, today) == []
    acted = [a.action for a in db.scalars(select(AdAudit).where(AdAudit.actor == switches.ACTOR).order_by(AdAudit.id))]
    assert acted.count("line_on") == 2 and acted.count("ad_started") == 2
    assert "split_bound" in acted and "creative_review" in acted and "creative_readback" in acted


def test_with_every_switch_on_an_experiment_runs_with_no_one_in_between(db, settings, planned):
    api, row, control, variant = planned
    today = now().date()
    switches.change_all(db, True, "admin")
    policy(db).killed = True
    db.commit()
    with api.client() as client:
        sent = len(api.sent)
        # Stopping ad changes stops all of it, whatever the switches say.
        assert autopilot.advance(db, settings, client, today) == [] and len(api.sent) == sent
        assert waiting(db, row) is None and row.status == "proposed"
        policy(db).killed = False
        db.commit()
        assert autopilot.advance(db, settings, client, today) == [
            f"experiment_ads {row.id}", f"line_on {control.id}", f"line_on {variant.id}"]
        assert waiting(db, row) == "Both arms' ads must be approved before the experiment starts."
        ad = db.get(Post, row.arms["control"])
        # The worker's review pass approves the ad the checks passed.
        assert autopilot.review_queue(db, settings) == [ad.id]
        db.refresh(ad)
        assert ad.status == "approved" and "Approved without a person" in moves(db, ad)[-1][1]
        settings.ai_mode = "live"
        assert [step.split()[0] for step in autopilot.advance(db, settings, client, today)] == [
            "experiment_start", "ad_delivery", "ad_delivery", "ad_start", "ad_start"]
        assert waiting(db, row) is None and row.status == "running" and set(api.ads.values()) == {"ACTIVE"}
        # A winning place is a targeting result. It is not style guidance, so a person gives it a core line.
        row.status = "winner"
        db.commit()
        assert autopilot.advance(db, settings, client, today) == [] and not db.scalar(select(AdPlaybook))


def test_a_refused_step_says_why_and_is_tried_again_later(db, settings, planned):
    api, row, control, variant = planned
    today = now().date()
    allow(db, "line_on", "experiment_ads", "experiment_start", "ad_delivery", "ad_start")
    with api.client() as client:
        api.budget["555"] = "400"  # Someone changed the control line's budget in the ad account.
        assert autopilot.advance(db, settings, client, today) == [f"experiment_ads {row.id}"]
        assert "budget in the ad account differs" in waiting(db, row)
        assert row.arms["automation"]["retry_after"] > now().isoformat() and not control.active
        api.budget["555"] = "500"
        sent = len(api.sent)
        # Six hours pass before Studio asks the platform again, unless an administrator runs the steps.
        assert autopilot.advance(db, settings, client, today) == [] and len(api.sent) == sent
        approve(db, settings, db.get(Post, row.arms["control"]))
        settings.ai_mode = "live"
        api.fail = True
        assert autopilot.advance(db, settings, client, today, force=True) == []
        assert "didn't confirm the line is on" in waiting(db, row) and api.status["555"] == "PAUSED"
        api.fail = False
    with TestClient(create_app(settings)) as web, patch("social.ads.crm.client", api.client):
        page = web.get("/admin/ads?tab=experiments").text
        assert "Automation is waiting.</b> The ad platform didn&#39;t confirm the line is on." in page
        assert "Studio tries again in six hours" in page
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        # An administrator who has dealt with the cause doesn't wait six hours.
        page = web.post("/forms/ads/automation_run", data={"csrf": csrf, "tab": "automation"}).text
        assert "Studio took 7 experiment steps." in page
    assert waiting(db, row) is None and row.status == "running" and set(api.ads.values()) == {"ACTIVE"}


def test_a_failed_service_is_noted_on_the_experiment_and_tried_again_later(db, settings, planned, monkeypatch):
    api, row, control, variant = planned
    allow(db, "experiment_ads")

    def down(*_):
        raise RuntimeError("The caption service is down.")

    monkeypatch.setattr(experiments, "request_variants", down)
    with api.client() as client:
        assert autopilot.advance(db, settings, client, now().date()) == []
        assert waiting(db, row) == "A step could not be completed." and row.arms["automation"]["retry_after"]
        monkeypatch.undo()
        assert autopilot.advance(db, settings, client, now().date()) == []
        assert autopilot.advance(db, settings, client, now().date(), force=True) == [f"experiment_ads {row.id}"]


def test_ads_on_other_platforms_are_left_for_a_person_to_start(db, settings, planned):
    api, row, control, variant = planned
    today = now().date()
    switches.change_all(db, True, "admin")
    db.commit()
    with api.client() as client:
        autopilot.advance(db, settings, client, today)
        autopilot.review_queue(db, settings)
        settings.ai_mode = "live"
        switches.change(db, "ad_start", False, "admin")
        db.commit()
        autopilot.advance(db, settings, client, today)
        assert set(api.ads.values()) == {"PAUSED"}
        allow(db, "ad_start")
        for line in (control, variant):
            db.get(AdLine, line.id).network = "x"  # As if the two lines were X line items.
        db.commit()
        sent = len(api.sent)
        assert autopilot.advance(db, settings, client, today) == [] and len(api.sent) == sent
        assert waiting(db, row).startswith(
            "Studio starts experiment ads on Meta, LinkedIn, Google Ads, ChatGPT Ads and Reddit only.")
        assert "retry_after" not in row.arms["automation"] and set(api.ads.values()) == {"PAUSED"}


def test_a_start_whose_answer_is_lost_is_settled_by_the_platform(db, settings, planned):
    api, row, control, variant = planned
    today = now().date()
    switches.change_all(db, True, "admin")
    db.commit()
    with api.client() as client:
        autopilot.advance(db, settings, client, today)
        autopilot.review_queue(db, settings)
        settings.ai_mode = "live"
        api.lose = True  # Meta starts the ad, and its answer never arrives.
        done = autopilot.advance(db, settings, client, today)
        assert [step.split()[0] for step in done] == ["experiment_start", "ad_delivery", "ad_delivery"]
        assert "didn't confirm the ad started" in waiting(db, row)
        first, second = db.scalars(select(AdCreative).join(AdLine).where(
            AdCreative.post_id == row.arms["control"]).order_by(AdLine.budget_id)).all()
        assert (first.status, second.status) == ("uncertain", "created_paused") and api.ads["ad-1"] == "ACTIVE"
        api.lose = False
        # Asked again, Studio sends nothing more for the unconfirmed ad.
        sent = len(api.sent)
        assert autopilot.advance(db, settings, client, today, force=True) == [] and len(api.sent) == sent
        assert "hasn't confirmed the control arm's ad" in waiting(db, row)
        creative.observe_delivery(db, first, AdsAPI(db, settings, control, client))
        db.commit()
        assert first.status == "active"
        assert autopilot.advance(db, settings, client, today, force=True) == [f"ad_start {row.id} variant"]
    assert set(api.ads.values()) == {"ACTIVE"}


def test_a_line_the_platform_saved_differently_is_left_for_a_person(db, settings, sample):
    api, today = Ads(), now().date()
    read(db, settings, api)
    source = facebook_post(db, settings)
    api.widen = True
    with api.client() as client:
        place, = targeting.search(db, settings, client, "facebook", "location", "chicago")
        made = [targeting.create_line(db, settings, client, LineSpec(
            like_line=sample["facebook"].id, audience="homeowners", daily_cents=500, arm=arm, locations=[place.id],
            reason="Chicago arm."), "weekly-agent", today) for arm in ("control", "variant")]
        assert all(request.plan["differs"] for request in made)
        row = experiments.propose_experiment(db, ExperimentInput(
            source_id=source.id, hypothesis="A question opens better than a statement.", tag="hook", value="question",
            audience="homeowners", location="Chicago", cap_cents=14000, control_line=made[0].line_id,
            variant_line=made[1].line_id), today, "weekly-agent")
        db.commit()
        allow(db, "line_on")
        assert autopilot.advance(db, settings, client, today) == []
        db.refresh(row)
        assert "saved different targeting than Studio sent" in row.arms["automation"]["waiting"]
        assert not db.get(AdLine, made[0].line_id).active and api.status["555"] == "PAUSED"
    with TestClient(create_app(settings)) as web:
        assert "The platform saved different targeting than Studio sent." in web.get("/admin/ads?tab=lines").text


def test_winning_style_guidance_is_adopted_when_administrators_allow_it(db, settings, sample):
    today, row = now().date(), db.scalar(select(AdExperiment))
    row.status, row.starts = "winner", today - timedelta(days=15)
    db.commit()
    with Ads().client() as client:
        assert autopilot.advance(db, settings, client, today) == [] and not db.scalar(select(AdPlaybook))
        allow(db, "style_guidance")
        assert autopilot.advance(db, settings, client, today) == [f"style_guidance {row.id}"]
        change = db.scalar(select(AdPlaybook))
        assert change.status == "approved" and change.actor == switches.ACTOR
        assert autopilot.advance(db, settings, client, today) == []


def test_migration_adds_the_switches_and_changes_no_setting(settings):
    config = Config("alembic.ini")
    with patch("social.config.Settings", return_value=settings):
        command.upgrade(config, "head")
        command.check(config)
        engine = make_engine(settings.database_dsn)
        try:
            assert "automation" in {c["name"] for c in inspect(engine).get_columns("ad_policy")}
            command.downgrade(config, "b8f3d2c6a471")
            assert "automation" not in {c["name"] for c in inspect(engine).get_columns("ad_policy")}
        finally:
            engine.dispose()
