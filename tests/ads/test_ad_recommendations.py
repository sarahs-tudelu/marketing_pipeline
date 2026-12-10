"""Placing experiment ads on LinkedIn, where Studio sends the ad's media itself, and the targeting the
weekly review recommends for an administrator to set up where Studio can't."""

import json
import re
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from social.ads import switches, targeting
from social.ads.data import LineInput, register
from social.ads.models import AdCreative, AdExperiment, AdLine, AdMedia, TargetingAdvice
from social.ads.optimization import advice, autopilot, experiments, research
from social.ads.optimization.advice import Advice
from social.ads.optimization.experiments import ExperimentInput
from social.ads.promotions import creative, linkedin
from social.ads.providers import AdsAPI
from social.ads.targeting_providers.criteria import LineSpec
from social.app import create_app
from social.db import make_engine, now
from social.facts import content_digest
from social.models import Account, FactSheet, Post
from social.storage import load_assets
from tests.ads import test_ad_targeting as accounts
from tests.ads.test_ad_automation import Ads, actions, allow, approve, waiting
from tests.ads.test_ad_targeting import read

sample = accounts.sample  # The sample workspace with ad writes on


class LinkedInAds(Ads):
    """LinkedIn's media and ad endpoints for the sample ad account."""

    def __init__(self, *, video=False):
        super().__init__()
        self.video = video
        self.uploads, self.bytes = [], 0  # What Studio asked to upload, and how much arrived
        self.media = {}  # URN to status
        self.creatives = {}  # Ad URN to its intended status
        self.posts = []  # The sponsored posts created
        self.processing = False  # A video LinkedIn hasn't finished preparing
        self.upload_host = "https://www.linkedin.com/dms-uploads/"

    def answer(self, request):
        if request.url.host != "api.linkedin.com" and request.url.host != "graph.facebook.com":
            self.bytes += len(request.content)
            assert request.method == "PUT" and ("authorization" in request.headers) is not self.video
            return httpx.Response(201, headers={"etag": "part-" + request.url.path.rsplit("/", 1)[1]})
        return super().answer(request)

    def linkedin(self, request, path, query):
        kind = "videos" if self.video else "images"
        if path == "/" + kind and query.get("action") == "initializeUpload":
            asked = json.loads(request.content)["initializeUploadRequest"]
            assert asked["owner"] == "urn:li:organization:77"
            urn = f"urn:li:{kind[:-1]}:M{len(self.uploads) + 1}"
            self.uploads.append(urn)
            self.media[urn] = "PROCESSING" if self.processing else "AVAILABLE"
            if not self.video:
                return httpx.Response(200, json={"value": {"image": urn, "uploadUrl": self.upload_host + "one"}})
            size = asked["fileSizeBytes"]
            return httpx.Response(200, json={"value": {"video": urn, "uploadToken": "t", "uploadInstructions": [
                {"uploadUrl": self.upload_host + "a", "firstByte": 0, "lastByte": size // 2 - 1},
                {"uploadUrl": self.upload_host + "b", "firstByte": size // 2, "lastByte": size - 1}]}})
        if path == "/videos" and query.get("action") == "finalizeUpload":
            assert json.loads(request.content)["finalizeUploadRequest"]["uploadedPartIds"] == ["part-a", "part-b"]
            return httpx.Response(200)
        if path.startswith(f"/{kind}/urn:li:"):
            return httpx.Response(200, json={"status": self.media[path.split("/", 2)[2]]})
        if path == "/adAccounts/sample/creatives" and request.method == "POST":
            sent = json.loads(request.content)["creative"]
            key = f"urn:li:sponsoredCreative:{len(self.creatives) + 1}"
            self.creatives[key] = sent["intendedStatus"]
            self.posts.append(sent)
            return httpx.Response(201, headers={"x-restli-id": key})
        if path.startswith("/adAccounts/sample/creatives/"):
            key = path.rsplit("/", 1)[1]
            if request.method == "POST":
                self.creatives[key] = json.loads(request.content)["patch"]["$set"]["intendedStatus"]
                return httpx.Response(204)
            return httpx.Response(200, json={"intendedStatus": self.creatives[key]})
        if path.startswith("/adAccounts/sample/adCampaigns/") and request.method == "GET" and path[-3:] != "100":
            # The sample ads are stills, so the campaigns Studio copies take a single image.
            answer = super().linkedin(request, path, query).json()
            return httpx.Response(200, json=answer | {"format": "SINGLE_VIDEO" if self.video else "SINGLE_IMAGE"})
        return super().linkedin(request, path, query)


@pytest.fixture
def running(db, settings, sample, monkeypatch):
    """A LinkedIn location test whose two lines Studio created, started and ready for its ads."""
    api, today = LinkedInAds(), now().date()
    read(db, settings, api)
    db.scalar(select(AdExperiment)).status = "retired"  # The sample's own experiment, so one is followed here.
    source = db.scalar(select(Post).where(Post.platform == "linkedin"))
    facts = db.get(FactSheet, source.facts_id)
    facts.document = facts.document | {"canonical_urls": ["https://tudelu.com/pergolas"]}
    db.get(Account, "linkedin").external_id = "77"
    with api.client() as client:
        place, = targeting.search(db, settings, client, "linkedin", "location", "chicago")
        db.commit()
        control, variant = (db.get(AdLine, targeting.create_line(db, settings, client, LineSpec(
            like_line=sample["linkedin"].id, audience="trade", daily_cents=1000, arm=arm,
            reason="Location test arm.", **change), "weekly-agent", today).line_id)
            for arm, change in (("control", {"location": "United States"}), ("variant", {"locations": [place.id]})))
        row = experiments.propose_experiment(db, ExperimentInput(
            source_id=source.id, hypothesis="Chicago firms respond more than the country as a whole.", tag="location",
            value="Greater Chicago Area", location="United States", audience="trade", cap_cents=28000,
            control_line=control.id, variant_line=variant.id), today, "weekly-agent")
        db.commit()
        # The live checks call the AI services. Here they pass.
        monkeypatch.setattr(creative, "evaluate", lambda db, settings, p, **_: ([], load_assets(db, p.asset_ids)))
        allow(db, "experiment_ads", "line_on", "experiment_start")
        autopilot.advance(db, settings, client, today)
        db.refresh(row)
        approve(db, settings, db.get(Post, row.arms["control"]))
        autopilot.advance(db, settings, client, today)
    db.refresh(row)
    assert row.status == "running", waiting(db, row)
    settings.ai_mode = "live"
    return api, row, control, variant


def test_studio_sends_an_experiment_ads_media_to_linkedin_and_places_both_arms(db, settings, running):
    api, row, control, variant = running
    today, ad = now().date(), db.get(Post, running[1].arms["control"])
    asset, = load_assets(db, ad.asset_ids)
    reviewed = content_digest(ad, [asset])
    allow(db, "ad_delivery", "ad_start")
    with api.client() as client:
        assert autopilot.advance(db, settings, client, today) == [
            f"ad_delivery {row.id} control", f"ad_delivery {row.id} variant",
            f"ad_start {row.id} control", f"ad_start {row.id} variant"]
        assert autopilot.advance(db, settings, client, today) == []
    # One file for the ad account, shown by both arms' ads.
    assert api.uploads == ["urn:li:image:M1"] and api.bytes == asset.media["bytes"]
    assert [p["inlineContent"]["post"]["content"]["media"]["id"] for p in api.posts] == ["urn:li:image:M1"] * 2
    assert {p["campaign"] for p in api.posts} == {
        "urn:li:sponsoredCampaign:" + control.budget_id, "urn:li:sponsoredCampaign:" + variant.budget_id}
    assert all(p["intendedStatus"] == "PAUSED" for p in api.posts) and set(api.creatives.values()) == {"ACTIVE"}
    kept = db.scalar(select(AdMedia))
    assert (kept.network, kept.account, kept.asset_id, kept.remote_id, kept.ready) == (
        "linkedin", "sample", asset.id, "urn:li:image:M1", True)
    # The asset itself is untouched, so nothing a reviewer approved has changed.
    db.refresh(asset)
    assert "ads_media" not in asset.tags and content_digest(ad, [asset]) == reviewed
    assert {c.status for c in db.scalars(select(AdCreative).where(AdCreative.post_id == ad.id))} == {"active"}
    assert actions(db, "ad_media") == ["ad_media_sent"] and waiting(db, row) is None


def test_a_video_linkedin_is_still_preparing_is_sent_once_and_looked_at_again(db, settings, running):
    api, row, control, _ = running
    today, ad = now().date(), db.get(Post, running[1].arms["control"])
    asset, = load_assets(db, ad.asset_ids)
    api.video = api.processing = True
    asset.media = asset.media | {"mime": "video/mp4"}
    db.commit()
    allow(db, "ad_delivery")
    with api.client() as client:
        assert autopilot.advance(db, settings, client, today) == []
        assert waiting(db, row) == (
            "LinkedIn is still preparing the control arm's ad media. Studio looks again in a few minutes.")
        # Waiting costs nothing, so the next pass looks again at once and sends nothing more.
        assert "retry_after" not in db.get(AdExperiment, row.id).arms["automation"]
        assert autopilot.advance(db, settings, client, today) == []
        assert api.uploads == ["urn:li:video:M1"] and not api.posts
        assert not db.scalar(select(AdMedia)).ready
        api.media["urn:li:video:M1"] = "AVAILABLE"
        assert autopilot.advance(db, settings, client, today) == [
            f"ad_delivery {row.id} control", f"ad_delivery {row.id} variant"]
    assert api.uploads == ["urn:li:video:M1"] and api.bytes == asset.media["bytes"]
    assert [p["inlineContent"]["post"]["content"]["media"]["id"] for p in api.posts] == ["urn:li:video:M1"] * 2


def test_a_person_placing_a_linkedin_ad_is_told_what_linkedin_needs(db, settings, running):
    api, row, control, _ = running
    ad = db.get(Post, row.arms["control"])
    asset, = load_assets(db, ad.asset_ids)
    with api.client() as client:
        placed = creative.propose(db, control, ad, "admin")
        db.commit()
        creative.review(db, settings, placed, "admin")

        def place():
            creative.deliver(db, settings, placed, AdsAPI(db, settings, control, client), "admin")

        # Nothing is sent for an ad that can't be placed.
        settings.ads_writes_enabled = False
        with pytest.raises(ValueError, match="approved live ad access"):
            place()
        settings.ads_writes_enabled = True
        assert not api.uploads
        api.upload_host = "https://uploads.example.test/dms-uploads/"
        with pytest.raises(ValueError, match="outside its own hosts"):
            place()
        assert api.bytes == 0 and not db.scalar(select(AdMedia)) and placed.status == "reviewed"
        api.upload_host = "https://www.linkedin.com/dms-uploads/"
        api.processing = True
        with pytest.raises(linkedin.MediaProcessing, match="still preparing this ad's image"):
            place()
        # LinkedIn is given an hour. After that the file is forgotten and sent again.
        db.scalar(select(AdMedia)).created_at = now() - timedelta(hours=2)
        db.commit()
        with pytest.raises(ValueError, match="didn't finish preparing this ad's image"):
            place()
        assert not db.scalar(select(AdMedia))
        with pytest.raises(linkedin.MediaProcessing):
            place()
        api.media[api.uploads[-1]] = "PROCESSING_FAILED"
        with pytest.raises(ValueError, match="couldn't process this ad's image"):
            place()
        # A file LinkedIn couldn't use is forgotten, so placing the ad again sends it afresh.
        assert not db.scalar(select(AdMedia)) and placed.status == "reviewed"
        api.processing = False
        place()
    assert placed.status == "created_paused" and len(api.uploads) == 4 and len(api.posts) == 1
    assert linkedin.held_media(db, control, asset) == api.uploads[-1]


def ask(db, **changes):
    spec = {"platform": "x", "kind": "line", "name": "Studio test · Chicago remodelers", "audience": "homeowners",
            "location": "Chicago", "who": ["Interests: Home improvement", "Follower look-alikes: @thisoldhouse"],
            "where": ["Chicago, IL (DMA)"], "daily_cents": 1000,
            "reason": "Chicago brought in the most qualified leads per dollar on Facebook last month."} | changes
    row = advice.recommend(db, Advice.model_validate(spec), "weekly-agent")
    db.commit()
    return row


def test_the_weekly_review_recommends_targeting_it_cant_set_up(db, settings, sample):
    row = ask(db)
    assert (row.status, row.kind, row.audience, row.location) == ("open", "line", "homeowners", "Chicago")
    assert row.spec["where"] == ["Chicago, IL (DMA)"] and row.spec["daily_cents"] == 1000 and row.spec["arm"] == "variant"
    # Asking again for the same thing is one request, however the name is spaced or capitalised.
    assert ask(db, name="studio test ·  chicago remodelers").id == row.id
    assert actions(db, "targeting") == ["targeting_advised"]
    for changes, why in (
        ({"platform": "microsoft"}, "Recommend targeting for one of"),
        ({"audience": "everyone"}, "Choose a listed audience"),
        ({"name": "Another line", "who": [], "where": []}, "Say who the line targets or where"),
        ({"name": "Another line", "daily_cents": 5000}, "at most 1714"),
        ({"name": "Another line", "like_line": sample["facebook"].id}, "registered line on the same platform"),
        ({"name": "An audience", "kind": "audience", "who": [], "source": ""}, "what the audience is built from"),
    ):
        with pytest.raises(ValueError, match=why):
            ask(db, **changes)
    for n in range(advice.WAITING - 1):
        ask(db, name=f"Studio test {n}")
    with pytest.raises(ValueError, match="still waiting for an administrator"):
        ask(db, name="One too many")
    # Another platform has its own queue, an ads-only one included.
    assert ask(db, platform="tiktok", name="One too many").status == "open"
    assert ask(db, platform="google", name="One too many").status == "open"


def test_an_administrator_registers_the_recommended_line_and_the_review_tests_it(db, settings, sample, connect_x_ads):
    today = now().date()
    asked = {arm: ask(db, name=f"Studio test · {arm}", arm=arm, location=place, where=[place])
             for arm, place in (("control", "United States"), ("variant", "Chicago"))}
    told = research.dispatch(db, settings, "get_platform_targeting", {"platform": "x"}, today)
    # Studio creates X lines too. A line it can't build is still one to ask an administrator for.
    assert told["can_create_lines"]
    assert [(r["name"], r["status"], r["next"]) for r in told["recommended"]] == [
        (f"Studio test · {arm}", "waiting", "Waiting for an administrator to set it up on the ad platform.")
        for arm in ("variant", "control")]
    lines = {arm: register(db, LineInput(platform="x", account="acct", report_id="li" + arm, budget_id="c" + arm,
                                         daily_cents=1000, currency="USD", pool="test", audience="homeowners",
                                         location=place), "admin")
             for arm, place in (("control", "United States"), ("variant", "Chicago"))}
    db.commit()
    with pytest.raises(ValueError, match="Choose the test line you registered"):
        advice.close(db, asked["variant"].id, "admin", line_id=sample["facebook"].id)
    # A line labelled for other people would have its ads written for them.
    with pytest.raises(ValueError, match="audience and location labels differ"):
        advice.close(db, asked["variant"].id, "admin", line_id=lines["control"].id)
    for arm in asked:
        advice.close(db, asked[arm].id, "admin", line_id=lines[arm].id)
    db.commit()
    with pytest.raises(ValueError, match="already been answered"):
        advice.close(db, asked["variant"].id, "admin", dismiss=True)
    ready = {r["name"]: r for r in advice.listing(db, "x")}
    variant = ready["Studio test · variant"]
    assert (variant["status"], variant["line"], variant["daily_cents"], variant["experiment"]) == (
        "ready", lines["variant"].id, 1000, "")
    assert "propose_experiment" in variant["next"]
    # The review now plans the experiment on the two lines the administrator registered.
    source = db.scalar(select(Post).where(Post.platform == "linkedin"))
    post = Post(platform="x", campaign=source.campaign, asset_ids=source.asset_ids, facts_id=source.facts_id,
                caption="A pergola for the patio.", status="published", fact_ids=source.fact_ids)
    db.add(post)
    db.commit()
    made = research.dispatch(db, settings, "propose_experiment", {
        "source_id": post.id, "hypothesis": "Chicago homeowners respond more than the country as a whole.",
        "tag": "location", "value": "Chicago", "location": "United States", "audience": "homeowners",
        "cap_cents": 28000, "control_line": lines["control"].id, "variant_line": lines["variant"].id}, today)
    db.commit()
    assert db.get(AdExperiment, made["id"]).arms["planned_lines"] == {arm: lines[arm].id for arm in lines}
    again = {r["name"]: r for r in advice.listing(db)}["Studio test · variant"]
    assert again["experiment"] == made["id"] and again["next"] == "Already in an experiment."
    assert actions(db, "targeting") == ["targeting_advised"] * 2 + ["targeting_advice_added"] * 2


def test_an_audience_an_administrator_creates_is_found_by_name_and_used_for_a_test_line(db, settings, sample):
    today, api = now().date(), Ads()
    row = ask(db, platform="facebook", kind="audience", name="past project inquiries", location="",
              who=["People who asked for a quote"], where=[], daily_cents=0,
              source="CRM contacts with a closed or open project inquiry in the last two years.")
    assert row.spec["daily_cents"] == 0 and row.spec["arm"] == ""
    assert advice.status(db, row) == "waiting" and "ref" not in advice.listing(db, "facebook")[0]
    # The administrator creates it in Ads Manager. Studio's next read of the ad account finds it by name.
    read(db, settings, api)
    found = advice.listing(db, "facebook")[0]
    assert (found["status"], found["usable"], found["people"]) == ("ready", True, 2300)
    assert found["next"] == "In the ad account. Give its ref to create_test_line in include."
    with api.client() as client:
        made = research.dispatch(db, settings, "create_test_line", {
            "like_line": sample["facebook"].id, "audience": "homeowners", "daily_cents": 500, "arm": "variant",
            "include": [[found["ref"]]], "reason": "People who already asked about a project."}, today, client)
    assert made["status"] == "created", made
    assert "; and Audiences: 901 · " in made["targets"]  # Past project inquiries, by its ID in the ad account
    # One Studio can't read back is still answered, and the review is told how to test it.
    other = ask(db, platform="tiktok", kind="audience", name="Site visitors 90 days", location="", who=[], where=[],
                daily_cents=0, source="Visitors of /pergolas in the last 90 days.")
    advice.close(db, other.id, "admin")
    db.commit()
    told = advice.listing(db, "tiktok")[0]
    assert told["status"] == "ready" and "recommend a line that targets it by name" in told["next"]
    declined = ask(db, platform="facebook", kind="audience", name="Lookalike of leads", location="", who=[], where=[],
                   daily_cents=0, source="1% lookalike of qualified leads, United States.")
    advice.close(db, declined.id, "admin", dismiss=True)
    db.commit()
    assert advice.listing(db, "facebook")[0]["status"] == "dismissed"
    with pytest.raises(ValueError, match="dismissed this recommendation"):
        ask(db, platform="facebook", kind="audience", name="Lookalike of leads", location="", who=[], where=[],
            daily_cents=0, source="1% lookalike of qualified leads, United States.")
    declined.closed_at = now() - timedelta(days=advice.RETRY_DAYS + 1)
    db.commit()
    assert ask(db, platform="facebook", kind="audience", name="Lookalike of leads", location="", who=[], where=[],
               daily_cents=0, source="1% lookalike of qualified leads, United States.").id != declined.id


def test_the_review_is_offered_the_tool_unless_administrators_turn_it_off(db, settings, sample):
    today = now().date()
    assert "recommend_targeting" in {t["name"] for t in research.offered_tools(db)}
    spec = {"platform": "pinterest", "kind": "line", "name": "Studio test · designers", "audience": "trade",
            "who": ["Interests: Interior design"], "daily_cents": 800, "reason": "Designers save pergola pins."}
    told = research.dispatch(db, settings, "recommend_targeting", spec, today)
    db.commit()
    assert told["status"] == "waiting" and "note" not in told
    refused = research.dispatch(db, settings, "recommend_targeting", spec | {"audience": "everyone"}, today)
    assert refused["status"] == "not_recorded" and "Choose a listed audience" in refused["reason"]
    # Where Studio can create the line itself, the review is reminded to.
    nudged = research.dispatch(db, settings, "recommend_targeting", spec | {"platform": "facebook"}, today)
    assert "Use create_test_line" in nudged["note"]
    db.commit()
    switches.change(db, "agent_targeting_advice", False, "admin")
    db.commit()
    assert "recommend_targeting" not in {t["name"] for t in research.offered_tools(db)}
    with pytest.raises(ValueError, match="turned this off"):
        research.dispatch(db, settings, "recommend_targeting", spec | {"name": "Another"}, today)
    assert db.scalar(select(TargetingAdvice).where(TargetingAdvice.name == "Another")) is None


def test_the_lines_page_lists_recommendations_and_takes_the_administrators_answer(db, settings, sample):
    line = ask(db, platform="linkedin", name="Studio test · Chicago firms", audience="trade",
               like_line=sample["linkedin"].id, who=["Company list: Midwest design firms"])
    audience = ask(db, platform="linkedin", kind="audience", name="Midwest design firms", audience="trade",
                   location="", who=["Architecture and interior design firms"], where=[], daily_cents=0,
                   source="CRM companies tagged design firm in IL, WI, IN and MI.")
    made = register(db, LineInput(platform="linkedin", account="sample", report_id="200", budget_id="200",
                                  daily_cents=1000, currency="USD", pool="test", audience="trade",
                                  location="Chicago"), "admin")
    db.commit()
    with TestClient(create_app(settings)) as web:
        page = web.get("/admin/ads?tab=lines").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        for shown in ("Targeting the weekly review recommends", "Studio test · Chicago firms", "Test line to create",
                      "Audience to create", "Company list: Midwest design firms", "$10.00",
                      "Copy the campaign, bidding and placements of 100.", "CRM companies tagged design firm",
                      "Chicago brought in the most qualified leads", "This is the line", "I've created it",
                      "Studio marks it ready when it next reads the account's audiences."):
            assert shown in page, shown
        assert page.count("Waiting for you") == 2
        page = web.post("/forms/ads/advice_added", data={"csrf": csrf, "tab": "lines", "id": line.id,
                                                         "line_id": made.id}).text
        assert "The next weekly review can plan an experiment on this line." in page
        assert "Test line 200. The next weekly review can plan an experiment on it." in page
        page = web.post("/forms/ads/advice_dismiss", data={"csrf": csrf, "tab": "lines", "id": audience.id}).text
        assert "won&#39;t ask for it again for 90 days" in page and "Midwest design firms</strong>" not in page
        assert page.count("Waiting for you") == 0
        log = web.get("/admin/ads?tab=activity").text
        assert "Recommended targeting set up" in log and "Recommended targeting dismissed" in log
    db.expire_all()
    assert (db.get(TargetingAdvice, line.id).line_id, db.get(TargetingAdvice, audience.id).status) == (made.id, "dismissed")


def test_migration_adds_the_media_and_recommendation_tables(settings):
    config = Config("alembic.ini")
    with patch("social.config.Settings", return_value=settings):
        command.upgrade(config, "head")
        command.check(config)
        engine = make_engine(settings.database_dsn)
        try:
            assert {"ad_media", "ad_targeting_advice"} <= set(inspect(engine).get_table_names())
            command.downgrade(config, "c5a1e9d27f34")
            assert not {"ad_media", "ad_targeting_advice"} & set(inspect(engine).get_table_names())
        finally:
            engine.dispose()
