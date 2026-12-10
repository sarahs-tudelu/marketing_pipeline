"""Who an advertising line reaches and where: ad copy written for its audience, and the optimizer's
audience, location and emphasis experiments."""

import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select, text

from social.ads.audiences import AUDIENCES, EMPHASES
from social.ads.data import LineInput, policy, register, set_line_targeting
from social.ads.demo import seed
from social.ads.models import AdAudit, AdExperiment, AdLine, AdPlaybook
from social.ads.optimization import experiments, research
from social.ads.optimization.experiments import ExperimentInput
from social.ads.promotions import creative, trafficking
from social.ads.reporting import insights
from social.app import create_app
from social.db import make_engine, now, sessions
from social.facts import load_facts
from social.models import Post
from social.providers import Providers
from social.publishing.pipeline import bootstrap, generate


class Capture(Providers):
    def __init__(self, settings):
        super().__init__(settings)
        self.contexts = []

    def caption(self, context):
        self.contexts.append(context)
        return super().caption(context)


@pytest.fixture
def lines(db):
    """Registers a LinkedIn test line with the given targeting labels."""
    policy(db).monthly_cents = 400000
    count = iter(range(100, 200))

    def add(audience="general", location="", pool="test", platform="linkedin"):
        key = str(next(count))
        return register(db, LineInput(platform=platform, account="10", report_id=key, budget_id=key, daily_cents=500,
                                      currency="USD", pool=pool, audience=audience, location=location), "admin")

    return add


def propose(db, post, tag, value, **fields):
    spec = ExperimentInput(source_id=post.id, hypothesis="It earns more project inquiries.", tag=tag, value=value,
                           cap_cents=14000, **fields)
    return experiments.propose_experiment(db, spec, now().date(), "admin")


def arms(db, settings, row):
    experiments.request_variants(db, settings, row)
    drafts = [db.get(Post, row.arms[arm]) for arm in ("control", "variant")]
    assert {p.status for p in drafts} <= {"approved", "awaiting_review"}
    return drafts


def test_every_audience_has_an_emphasis_the_ad_writer_can_follow():
    assert set(AUDIENCES) == {"general", "trade", "homeowners", "business"}
    assert {a["emphasis"] for a in AUDIENCES.values()} <= set(EMPHASES)
    assert set(AUDIENCES) <= set(experiments.AD_COPY["audience"]) and experiments.AD_COPY["emphasis"] == EMPHASES
    # Leaning into manufacturing is about how the system is made, never a claim about where.
    assert "nothing about where or by whom" in EMPHASES["manufacturing"]


@pytest.mark.parametrize("audience, emphasis", [
    ("general", "balanced"), ("trade", "manufacturing"), ("homeowners", "home improvement"),
    ("business", "commercial space"),
])
def test_ad_copy_leans_into_what_its_audience_cares_about(db, audience, emphasis):
    tags = {} if audience == "general" else {"audience": audience}
    chosen = experiments.copy_style(db, SimpleNamespace(id="a", platform="facebook", style_tags=tags))
    assert (chosen["audience"], chosen["emphasis"]) == (audience, emphasis)
    approach = experiments.writer_brief(chosen)["approach"]
    assert approach["audience"] == {"value": audience, "means": AUDIENCES[audience]["who"]}
    assert approach["emphasis"] == {"value": emphasis, "means": EMPHASES[emphasis]}
    # An ad's own emphasis, from an experiment or an edit, outranks its audience's usual one.
    own = experiments.copy_style(db, SimpleNamespace(id="a", platform="facebook", style_tags=tags | {"emphasis": "design"}))
    assert own["emphasis"] == "design"
    assert experiments.written_for(own, "business") == {k: v for k, v in own.items() if k != "emphasis"} | {
        "audience": "business"}


def test_an_ad_made_from_a_post_is_written_for_the_chosen_audience(db, settings, post, lines):
    provider = Capture(settings)
    firms = creative.from_studio_post(db, post, "admin", audience="trade")
    everyone = creative.from_studio_post(db, post, "admin")
    homes = creative.from_studio_post(db, post, "admin", audience="homeowners")
    assert len({firms.id, everyone.id, homes.id}) == 3
    for draft in (firms, everyone):
        generate(db, settings, draft, providers=provider)
    approach = provider.contexts[0]["style_brief"]["approach"]
    assert approach["audience"]["value"] == "trade" and approach["emphasis"]["value"] == "manufacturing"
    assert provider.contexts[1]["style_brief"]["approach"]["emphasis"]["value"] == "balanced"
    assert (firms.style_tags["audience"], firms.style_tags["emphasis"]) == ("trade", "manufacturing")
    # Asking again returns the ad already made for that audience.
    assert creative.from_studio_post(db, post, "admin", audience="trade").id == firms.id
    assert creative.from_studio_post(db, post, "admin").id == everyone.id
    with pytest.raises(ValueError, match="Choose a listed audience"):
        creative.from_studio_post(db, post, "admin", audience="plumbers")
    # It goes to a line that targets those readers, or one that targets everyone.
    for audience, fits in (("trade", True), ("general", True), ("homeowners", False)):
        assert creative.audience_fits(lines(audience, pool="core"), firms) is fits
    assert creative.audience_fits(lines("business", pool="core"), everyone)
    assert creative.audience_fits(lines("business", pool="core"), post)  # A published post speaks to everyone.
    with pytest.raises(ValueError, match="written for design, construction and contracting firms, and the line "
                                         "targets homeowners and other individuals"):
        creative.propose(db, lines("homeowners", pool="core"), firms, "admin")


def test_create_ad_from_post_asks_who_the_ad_is_for(db, settings, post):
    db.commit()
    with TestClient(create_app(settings)) as client:
        csrf = client.get("/api/session").json()["csrf"]
        page = client.get(f"/posts/{post.id}").text
        assert 'name="ad_audience"' in page and "Design, construction and contracting firms" in page
        url, form = f"/forms/posts/{post.id}/create-ad", {"csrf": csrf, "ad_platform": post.platform}
        location = client.post(url, data=form | {"ad_audience": "business"}, follow_redirects=False).headers["location"]
        assert client.post(url, data=form, follow_redirects=False).headers["location"] != location
        ad = db.get(Post, location.split("/")[-1])
        assert ad.ad_only and ad.style_tags["audience"] == "business"
        generate(db, settings, ad)
        assert "audience businesses · emphasis commercial space" in client.get(location).text


def test_a_line_records_who_and_where_it_targets(db, settings, post, lines):
    line = lines("trade", "Dallas")
    assert (line.audience, line.location) == ("trade", "Dallas")
    assert register(db, LineInput(platform="x", account="1", report_id="2", budget_id="2", daily_cents=100,
                                  currency="USD"), "admin").audience == "general"
    with pytest.raises(ValidationError, match="Choose a listed audience"):
        LineInput(platform="x", account="1", report_id="3", budget_id="3", daily_cents=100, currency="USD",
                  audience="plumbers")
    set_line_targeting(db, line.id, "business", "  Austin,   TX ", "admin")
    assert (line.audience, line.location) == ("business", "Austin, TX")
    saved = db.scalar(select(AdAudit).where(AdAudit.action == "line_targeting"))
    assert saved.details["audience"] == "Businesses" and saved.details["was"]["location"] == "Dallas"
    with pytest.raises(ValueError, match="Choose a listed audience"):
        set_line_targeting(db, line.id, "plumbers", "", "admin")
    # Nothing is recorded when nothing changes.
    set_line_targeting(db, line.id, "business", "austin, tx", "admin")
    assert db.scalars(select(AdAudit).where(AdAudit.action == "line_targeting")).all() == [saved]
    # A running experiment's lines keep the targeting it was matched on.
    other = lines("business", "Austin, TX")
    row = propose(db, post, "emphasis", "design", audience="business", location="Austin, TX")
    arms(db, settings, row)
    experiments.bind(db, row, line.id, other.id, "admin")
    with pytest.raises(ValueError, match="arm of a running experiment"):
        set_line_targeting(db, line.id, "trade", "Austin, TX", "admin")
    row.status = "no_difference"
    set_line_targeting(db, line.id, "trade", "Austin, TX", "admin")
    assert line.audience == "trade"


def test_location_test_runs_one_ad_in_two_places(db, settings, post, lines):
    dallas, phoenix, elsewhere = lines("trade", "Dallas"), lines("trade", "Phoenix"), lines("homeowners", "Phoenix")
    with pytest.raises(ValueError, match="enter the location the control arm's line targets"):
        propose(db, post, "location", "Phoenix", audience="trade")
    with pytest.raises(ValueError, match="must change one tag"):
        propose(db, post, "location", " dallas ", audience="trade", location="Dallas")
    row = propose(db, post, "location", "Phoenix", audience="trade", location="Dallas")
    assert experiments.tested(row) == "location" and experiments.targeting_test(row)
    assert (row.control["location"], row.variant["location"]) == ("Dallas", "Phoenix")
    assert (row.control["audience"], row.control["emphasis"]) == ("trade", "manufacturing")
    control, variant = arms(db, settings, row)
    # The place is the only difference, so both lines run the same ad, written for the audience.
    assert control.id == variant.id and control.ad_only
    assert control.style_tags["audience"] == "trade" and "location" not in control.style_tags
    with pytest.raises(ValueError, match="variant arm's test line must target Phoenix; this one is labelled Dallas"):
        experiments.bind(db, row, dallas.id, lines("trade", "Dallas").id, "admin")
    with pytest.raises(ValueError, match="variant arm's test line must target Phoenix; this one has no location"):
        experiments.bind(db, row, dallas.id, lines("trade").id, "admin")
    with pytest.raises(ValueError, match="variant arm's test line must target design, construction and contracting "
                                         "firms; this one targets homeowners"):
        experiments.bind(db, row, dallas.id, elsewhere.id, "admin")
    experiments.bind(db, row, dallas.id, phoenix.id, "admin")
    assert row.status == "running" and row.arms["audience"] == "Design, construction and contracting firms"
    for line in (dallas, phoenix):
        assert trafficking.flight(db, control, line)["budget_cents"] == 7000
    row.status = "winner"
    with pytest.raises(ValueError, match="targeting result"):
        experiments.propose_playbook(db, row)
    # A place that lost with one audience rests for 90 days. Another audience can still try it.
    row.status = "retired"
    with pytest.raises(ValueError, match="This location is retired"):
        propose(db, post, "location", "phoenix", audience="trade", location="Austin")
    assert propose(db, post, "location", "Phoenix", audience="homeowners", location="Austin").variant["location"] == "Phoenix"


def test_audience_test_writes_each_arm_for_its_own_audience(db, settings, post, lines):
    firms, homes = lines("trade"), lines("homeowners")
    with pytest.raises(ValueError, match="Choose a listed audience"):
        propose(db, post, "audience", "plumbers", audience="trade")
    with pytest.raises(ValueError, match="must change one tag"):
        propose(db, post, "audience", "trade", audience="trade")
    row = propose(db, post, "audience", "homeowners", audience="trade")
    assert experiments.tested(row) == "audience" and experiments.targeting_test(row) and experiments.tailored(row)
    assert (row.control["audience"], row.control["emphasis"]) == ("trade", "manufacturing")
    assert (row.variant["audience"], row.variant["emphasis"]) == ("homeowners", "home improvement")
    control, variant = arms(db, settings, row)
    assert control.id != variant.id
    assert (control.style_tags["audience"], control.style_tags["emphasis"]) == ("trade", "manufacturing")
    assert (variant.style_tags["audience"], variant.style_tags["emphasis"]) == ("homeowners", "home improvement")
    for dim in experiments.ROTATED:  # Nothing else about the copy differs between the arms.
        assert control.style_tags[dim] == variant.style_tags[dim]
    with pytest.raises(ValueError, match="variant arm's test line must target homeowners and other individuals; "
                                         "this one targets design"):
        experiments.bind(db, row, firms.id, lines("trade").id, "admin")
    with pytest.raises(ValueError, match="control arm's test line must target design"):
        experiments.bind(db, row, homes.id, firms.id, "admin")
    experiments.bind(db, row, firms.id, homes.id, "admin")
    assert row.arms["audience"] == "Design, construction and contracting firms / Homeowners and other individuals"
    assert trafficking.flight(db, variant, homes)["audience"] == row.arms["audience"]
    test = next(t for t in research.performance(db, now().date())["experiments"] if t["id"] == row.id)
    assert test["tests"] == "audience" and test["from"] == {"audience": "trade", "emphasis": "manufacturing"}
    row.status = "winner"
    with pytest.raises(ValueError, match="Give it a core advertising line"):
        experiments.propose_playbook(db, row)


def test_winning_emphasis_guides_that_audiences_ads_only(db, settings, post, lines):
    row = propose(db, post, "emphasis", "design", audience="trade", copy_brief="Lead with the forms it can take.")
    assert experiments.tested(row) == "emphasis" and not experiments.targeting_test(row)
    assert (row.control["emphasis"], row.variant["emphasis"]) == ("manufacturing", "design")
    control, variant = arms(db, settings, row)
    assert control.style_tags["emphasis"] == "manufacturing" and variant.style_tags["emphasis"] == "design"
    assert control.style_tags["audience"] == variant.style_tags["audience"] == "trade"
    first, second = lines("trade", "Dallas"), lines("trade", "Dallas")
    # Both lines of a style test reach the same people in the same place.
    with pytest.raises(ValueError, match="control arm's test line must target design, construction and contracting "
                                         "firms; this one targets a general audience"):
        experiments.bind(db, row, lines().id, first.id, "admin")
    with pytest.raises(ValueError, match="same location"):
        experiments.bind(db, row, first.id, lines("trade", "Phoenix").id, "admin")
    experiments.bind(db, row, first.id, second.id, "admin")
    row.status = "winner"
    change = experiments.propose_playbook(db, row)
    assert change.audience == "trade"
    assert change.tags == {"emphasis": "design", "copy_brief": "Lead with the forms it can take."}
    experiments.approve_playbook(db, change, "admin")
    db.flush()
    assert "emphasis" not in experiments.playbook(db, "linkedin")
    assert experiments.playbook(db, "linkedin", "trade")["emphasis"] == "design"
    assert experiments.audience_playbooks(db, "linkedin") == {"trade": change.tags}
    assert experiments.audience_playbooks(db, "facebook") == {}

    def lean(audience, platform="linkedin"):
        tags = {"audience": audience} if audience != "general" else {}
        return experiments.copy_style(db, SimpleNamespace(id="a", platform=platform, style_tags=tags))["emphasis"]

    assert [lean("trade"), lean("homeowners"), lean("general"), lean("trade", "facebook")] == [
        "design", "home improvement", "balanced", "manufacturing"]
    assert research.dispatch(db, settings, "get_playbook", {"platform": "linkedin", "audience": "trade"},
                             now().date())["emphasis"] == "design"
    assert "emphasis" not in research.dispatch(db, settings, "get_playbook", {"platform": "linkedin"}, now().date())
    # A later audience test writes the firms' arm the way that was proven with them.
    later = propose(db, post, "audience", "trade", audience="homeowners")
    assert (later.control["emphasis"], later.variant["emphasis"]) == ("home improvement", "design")
    # The proven emphasis is now the firms' control, so there is nothing left to test.
    with pytest.raises(ValueError, match="must change one tag"):
        propose(db, post, "emphasis", "design", audience="trade")


def test_a_style_that_lost_with_one_audience_can_be_tried_with_another(db, settings, post):
    policy(db).monthly_cents = 400000
    row = propose(db, post, "emphasis", "design", audience="trade")
    row.status = "retired"
    with pytest.raises(ValueError, match="This style is retired until its 90-day retest window"):
        propose(db, post, "emphasis", " Design", audience="trade")
    assert propose(db, post, "emphasis", "design", audience="business").variant["emphasis"] == "design"


def test_guidance_for_everyone_comes_from_a_general_test(db, settings, post):
    policy(db).monthly_cents = 400000

    def approve(tag, value, **fields):
        row = propose(db, post, tag, value, **fields)
        row.status = "winner"
        change = experiments.propose_playbook(db, row)
        experiments.approve_playbook(db, change, "admin")
        db.flush()
        return row, change

    row, change = approve("angle", "problem")
    assert (row.control["audience"], row.control["location"], change.audience) == ("general", "", "")
    assert change.tags == {"angle": "problem"}
    assert experiments.playbook(db, "linkedin", "homeowners")["angle"] == "problem"
    # An audience's own guidance outranks what guides everyone.
    row, change = approve("angle", "use case", audience="homeowners")
    assert (row.control["angle"], change.audience) == ("problem", "homeowners")
    assert experiments.playbook(db, "linkedin", "homeowners")["angle"] == "use case"
    assert experiments.playbook(db, "linkedin", "trade")["angle"] == experiments.playbook(db, "linkedin")["angle"] == "problem"
    assert db.scalars(select(AdPlaybook.audience).order_by(AdPlaybook.id)).all() == ["", "homeowners"]


def test_earlier_audience_tests_still_compare_copy_on_matched_lines(db, settings, post, lines):
    # Before lines recorded their audience, an audience test changed only who the copy addressed.
    row = propose(db, post, "tone", "technical")
    row.control = {k: v for k, v in row.control.items() if k not in {"location", "emphasis"}}
    row.variant = row.control | {"audience": "contractors"}
    assert experiments.tested(row) == "audience" and not experiments.targeting_test(row)
    arms(db, settings, row)
    assert experiments.copy_style(db, db.get(Post, row.arms["variant"]))["emphasis"] == "manufacturing"
    with pytest.raises(ValueError, match="variant arm's test line must target a general audience; this one targets "
                                         "design"):
        experiments.bind(db, row, lines().id, lines("trade").id, "admin")
    experiments.bind(db, row, lines().id, lines().id, "admin")
    row.status = "winner"
    assert experiments.propose_playbook(db, row).tags == {"audience": "contractors"}


def test_results_add_up_by_audience_and_location_for_the_review(db, settings):
    today = now().date()
    seed(db, settings, today)
    lines = {line.platform: line for line in db.scalars(select(AdLine))}
    assert (lines["linkedin"].audience, lines["facebook"].audience, lines["x"].audience) == (
        "trade", "homeowners", "general")
    set_line_targeting(db, lines["x"].id, "general", "Dallas", "sample")
    set_line_targeting(db, lines["tiktok"].id, "general", " dallas", "sample")
    found = insights.campaigns(db, policy(db), today, 28)
    by_audience = {g["key"]: g for g in found["targeting"]["audience"]}
    assert {k: g["lines"] for k, g in by_audience.items()} == {"general": 2, "trade": 1, "homeowners": 1}
    assert sum(g["spend"] for g in by_audience.values()) == found["totals"]["spend"]
    assert by_audience["trade"]["name"] == "Design, construction and contracting firms"
    by_place = {g["name"]: g["lines"] for g in found["targeting"]["location"]}
    assert by_place == {"Dallas": 2, "No location set": 2}
    seen = research.performance(db, today)
    assert {g["value"]: g["lines"] for g in seen["paid_by_targeting"]["audience"]} == {
        "general": 2, "trade": 1, "homeowners": 1}
    assert next(g for g in seen["paid_by_targeting"]["audience"] if g["value"] == "trade")["qualified_leads"] > 0
    assert {g["value"]: g["lines"] for g in seen["paid_by_targeting"]["location"]} == {"Dallas": 2, "": 2}
    assert {line["audience"] for line in seen["paid_lines"]} == {"general", "trade", "homeowners"}
    schema = next(t for t in research.TOOLS if t["name"] == "propose_experiment")["input_schema"]["properties"]
    assert {"audience", "location"} <= schema.keys() and "listed audience" in schema["value"]["description"]


def test_audience_and_location_are_set_and_tested_from_the_ads_pages(db, settings, post, lines):
    first, second = lines("general", "Dallas"), lines("general", "Phoenix")
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=lines").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        assert "Audience this line targets" in page and "Homeowners and other individuals" in page
        form = {"csrf": csrf, "tab": "lines", "platform": "facebook", "account": "111", "report_id": "222",
                "budget_id": "222", "usd_daily_cents": "12", "currency": "USD", "pool": "test", "all_campaigns": "1",
                "audience": "homeowners", "location": "Phoenix"}
        assert "Registered line" in client.post("/forms/ads/line", data=form).text
        page = client.post("/forms/ads/line_targeting", data={
            "csrf": csrf, "tab": "lines", "id": second.id, "audience": "business", "location": "Dallas"}).text
        assert "Line audience and location saved" in page
        refused = client.post("/forms/ads/line_targeting", data={
            "csrf": csrf, "tab": "lines", "id": second.id, "audience": "plumbers", "location": ""}).text
        assert "Choose a listed audience" in refused
        page = client.get("/admin/ads?tab=experiments").text
        for wanted in ("Who sees the ad, where and when", 'value="location"', 'value="emphasis"',
                       "Audience both arms target", "Location both arms run in"):
            assert wanted in page
        page = client.post("/forms/ads/experiment", data={
            "csrf": csrf, "tab": "experiments", "source_id": post.id, "tag": "audience", "value": "business",
            "hypothesis": "Businesses bring in more inquiries than a general audience.", "usd_cap_cents": "140",
            "audience": "general", "location": "Dallas"}).text
        assert "Targeting test: the lines differ, each arm has its own wording" in page
        assert "audience: General" in page and "Businesses" in page
    db.expire_all()
    assert db.scalar(select(AdLine).where(AdLine.platform == "facebook")).audience == "homeowners"
    assert (second.audience, second.location) == ("business", "Dallas")
    row = db.scalar(select(AdExperiment))
    assert (row.control["audience"], row.variant["audience"], row.control["location"]) == (
        "general", "business", "Dallas")
    arms(db, settings, row)
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=experiments").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        # The form offers the platform's test lines with their targeting, and says what each arm needs.
        assert "Targets businesses in Dallas" in page and f'value="{second.id}"' in page
        page = client.post("/forms/ads/bind", data={"csrf": csrf, "tab": "experiments", "id": row.id,
                                                    "control_line": first.id, "variant_line": second.id}).text
    db.expire_all()
    assert row.status == "running", re.findall(r'class="[^"]*error[^"]*"[^>]*>([^<]+)', page)


def test_migration_starts_every_line_with_a_general_audience(settings):
    cfg = Config("alembic.ini")
    engine = make_engine(settings.database_dsn)
    try:
        with patch("social.config.Settings", return_value=settings):
            command.upgrade(cfg, "c3e8a2f61d97")
            with engine.begin() as conn:
                with sessions(conn)() as db:
                    bootstrap(db)
                    source = Post(platform="facebook", campaign="Pergolas", asset_ids=[],
                                  facts_id=load_facts(db, settings.facts_path).id)
                    db.add(source)
                    db.flush()
                    db.add(AdExperiment(id="test", platform="facebook", source_id=source.id, starts=now().date(),
                                        cap_cents=2000, control={"tone": "plain"}, variant={"tone": "technical"},
                                        hypothesis="A technical tone earns more inquiries.", status="winner"))
                    db.commit()
                conn.execute(text(
                    "INSERT INTO ad_lines (id,campaign_ids,platform,network,account,budget_id,report_id,daily_cents,"
                    "active,pool,location) VALUES ('line','[]','facebook','meta','111','222','222',1200,true,"
                    "'core','Dallas')"
                ))
                conn.execute(text("INSERT INTO ad_playbook (experiment_id,platform,tags,status,actor) "
                                  "VALUES ('test','facebook','{\"tone\":\"technical\"}','approved','admin')"))
            command.upgrade(cfg, "head")
            command.check(cfg)
            with sessions(engine)() as db:
                # Lines registered before the change target everyone, and approved guidance still guides every ad.
                assert db.execute(select(AdLine.audience, AdLine.location)).one() == ("general", "Dallas")
                assert db.scalar(select(AdPlaybook.audience)) == ""
                assert experiments.playbook(db, "facebook", "trade") == {"tone": "technical"}
            command.downgrade(cfg, "c3e8a2f61d97")
            with engine.connect() as conn:
                assert conn.execute(text("SELECT id, location FROM ad_lines")).one() == ("line", "Dallas")
                assert conn.execute(text("SELECT platform FROM ad_playbook")).scalar_one() == "facebook"
                assert not conn.exec_driver_sql("PRAGMA foreign_key_check").all()
    finally:
        engine.dispose()
