"""Experiments on Google Ads, ChatGPT Ads and Reddit: each arm's ad is made from a social post for that platform and
reviewed in Studio, and the test changes its wording or its test line's targeting (who, where or when). Placing the
arms' ads there is in test_experiment_ads."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from social.ads.data import LineInput, register
from social.ads.models import AdExperiment
from social.ads.optimization import advice, experiments
from social.ads.optimization.experiments import ExperimentInput
from social.ads.promotions import creative
from social.app import create_app
from social.db import now
from social.facts import save_facts
from social.models import FactSheet, Post
from tests.ads import test_campaign_targeting as reading
from tests.ads import test_campaign_test_lines as made_lines

ads, writes = reading.ads, made_lines.writes  # Connect the ads-only platforms, with ad writes on


def add_line(db, platform, account, report, audience="homeowners", location="Chicago"):
    line = register(db, LineInput(platform=platform, account=account, report_id=report, budget_id=report,
                                  daily_cents=2500, currency="USD", pool="test", audience=audience,
                                  location=location), "admin")
    db.commit()
    return line


def propose(db, post, **fields):
    spec = ExperimentInput(source_id=post.id, hypothesis="Illinois brings in more project inquiries per dollar.",
                           cap_cents=70000, **fields)
    return experiments.propose_experiment(db, spec, now().date(), "weekly-agent")


@pytest.fixture
def live_facts(db, post):
    """Facts approved for real ads, so the arms' ads aren't held for internal use."""
    facts = db.get(FactSheet, post.facts_id)
    post.facts_id = save_facts(db, facts.document | {"version": "targeted-test", "demo_only": False,
                                                     "canonical_urls": ["https://tudelu.com/"]}).id
    db.commit()
    return post


def test_a_google_location_test_runs_one_ad_made_from_the_social_post_on_two_lines(db, settings, writes, live_facts):
    post = live_facts
    chicago = add_line(db, "google", "1234567890", "71")
    illinois = add_line(db, "google", "1234567890", "72", location="Illinois")
    row = propose(db, post, platform="google", tag="location", value="Illinois", location="Chicago",
                  audience="homeowners", control_line=chicago.id, variant_line=illinois.id)
    assert (row.platform, experiments.tested(row)) == ("google", "location")
    experiments.request_variants(db, settings, row)
    control, variant = (db.get(Post, row.arms[arm]) for arm in ("control", "variant"))
    # The place is the only difference, so both lines run one Google ad, written from the social post.
    assert control.id == variant.id and (control.platform, control.ad_only) == ("google", True)
    assert control.status == "awaiting_review", control.error
    tags = control.style_tags
    assert (tags["source_post_id"], tags["source_caption"], tags["source_platform"]) == (
        post.id, post.caption, "linkedin")
    assert tags["experiment_id"] == row.id and "location" not in tags
    experiments.bind(db, row, chicago.id, illinois.id, "admin")
    assert row.status == "running" and row.variant["location"] == "Illinois"
    db.commit()

    with TestClient(create_app(settings), base_url="https://testserver") as web:
        page = web.get("/admin/ads?tab=experiments").text
    assert ("With <i>Place experiment ads on their lines</i> and <i>Start experiment ads</i> on, Studio creates and "
            "starts each arm's ad in its test line.") in page
    assert '<option value="google">Google Ads</option>' in page


def test_a_google_wording_test_writes_two_ads_from_the_social_post(db, settings, writes, live_facts):
    post = live_facts
    plain = add_line(db, "google", "1234567890", "71")
    technical = add_line(db, "google", "1234567890", "72")
    row = propose(db, post, platform="google", tag="tone", value="technical", location="Chicago",
                  audience="homeowners", copy_brief="Precise and practical, as an estimator would put it.")
    assert (experiments.tested(row), experiments.targeting_test(row)) == ("tone", False)
    experiments.request_variants(db, settings, row)
    control, variant = (db.get(Post, row.arms[arm]) for arm in ("control", "variant"))
    assert control.id != variant.id and {control.platform, variant.platform} == {"google"}
    assert variant.style_tags["tone"] == "technical" and control.style_tags["tone"] != "technical"
    assert {control.status, variant.status} == {"awaiting_review"}
    assert variant.style_tags["source_post_id"] == control.style_tags["source_post_id"] == post.id
    experiments.bind(db, row, plain.id, technical.id, "admin")
    assert row.status == "running"


def test_a_reddit_audience_test_writes_each_arms_ad_for_its_own_audience(db, settings, writes, live_facts):
    post = live_facts
    homes = add_line(db, "reddit", "a2_test", "21", location="")
    firms = add_line(db, "reddit", "a2_test", "22", audience="trade", location="")
    row = propose(db, post, platform="reddit", tag="audience", value="trade", audience="homeowners")
    experiments.request_variants(db, settings, row)
    control, variant = (db.get(Post, row.arms[arm]) for arm in ("control", "variant"))
    assert control.id != variant.id and {control.platform, variant.platform} == {"reddit"}
    assert (control.style_tags["audience"], variant.style_tags["audience"]) == ("homeowners", "trade")
    assert {control.status, variant.status} == {"awaiting_review"}
    also_homes = add_line(db, "reddit", "a2_test", "23", location="")
    with pytest.raises(ValueError, match="must target design, construction and contracting firms"):
        experiments.bind(db, row, homes.id, also_homes.id, "admin")
    experiments.bind(db, row, homes.id, firms.id, "admin")
    assert row.status == "running" and row.arms["audience"] == (
        "Homeowners and other individuals / Design, construction and contracting firms")


def test_ads_only_platforms_test_targeting_from_a_social_post(db, settings, writes, live_facts):
    post = live_facts
    for fields, why in (
        ({"platform": "google", "tag": "visual", "value": "AI illustration"},
         "On Google Ads, an experiment tests the ad's wording, or who sees it.*test format and visuals on a social"),
        ({"platform": "tiktok", "tag": "location", "value": "Illinois", "location": "Chicago"},
         "Run the experiment on the source post's platform, or on Google Ads"),
        ({"platform": "microsoft", "tag": "location", "value": "Illinois", "location": "Chicago"},
         "Run the experiment on the source post's platform"),
    ):
        with pytest.raises(ValueError, match=why):
            propose(db, post, **fields)
    assert propose(db, post, platform="chatgpt", tag="location", value="Illinois", location="Chicago").platform == "chatgpt"
    drafted = creative.from_studio_post(db, post, "admin", "reddit", settings=settings)
    with pytest.raises(ValueError, match="Choose a social post as the source"):
        propose(db, drafted, platform="reddit", tag="location", value="Illinois", location="Chicago")
    # A line on another platform can't carry the arm.
    linkedin = add_line(db, "linkedin", "10", "31")
    with pytest.raises(ValueError, match="registered test lines on the experiment's platform"):
        propose(db, post, platform="google", tag="location", value="Illinois", location="Chicago",
                control_line=linkedin.id, variant_line=add_line(db, "google", "1234567890", "73").id)
    # The weekly review can also ask an administrator for a line on these platforms.
    assert {"google", "chatgpt", "reddit"} <= set(advice.EXPERIMENT_PLATFORMS)
    assert "microsoft" not in advice.EXPERIMENT_PLATFORMS


def test_the_experiments_page_proposes_a_test_on_an_ads_only_platform(db, settings, writes, live_facts):
    post = live_facts
    with TestClient(create_app(settings), base_url="https://testserver") as web:
        page = web.get("/admin/ads?tab=experiments").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        assert ("On Google Ads, ChatGPT Ads and Reddit Ads, each arm's ad is made from a social post for that "
                "platform") in page
        page = web.post("/forms/ads/experiment", data={
            "csrf": csrf, "tab": "experiments", "source_id": post.id, "platform": "reddit", "tag": "location",
            "value": "Illinois", "location": "Chicago", "audience": "homeowners", "usd_cap_cents": "700",
            "hypothesis": "Illinois brings in more inquiries per dollar on Reddit."}).text
    row = db.scalar(select(AdExperiment))
    assert (row.platform, row.control["location"], row.variant["location"]) == ("reddit", "Chicago", "Illinois")
    assert "Reddit Ads · started" in page
