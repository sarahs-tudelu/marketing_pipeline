"""Experiment recovery and the weekly agent's complete content/placement tool workflow.

All model responses, media checks for paid delivery, and ad-platform exchanges are simulated.
"""

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from social.ads import limits, switches
from social.ads.data import replace_days
from social.ads.models import AdCreative, AdExperiment, AdLine, AdPlaybook
from social.ads.optimization import autopilot, experiments, research
from social.ads.promotions import creative
from social.ads.providers import AdsAPI
from social.db import now
from social.models import Post
from social.publishing import gate, pipeline
from social.storage import load_assets
from tests.ads import test_ad_automation as automation

sample = automation.sample
planned = automation.planned


@pytest.fixture(autouse=True)
def no_live_http(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Experiment tests must use mocked HTTP transports")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)


@pytest.mark.parametrize("stage", ["caption", "checks"])
def test_interrupted_variants_resume_without_replacing_the_arms(db, settings, planned, monkeypatch, stage):
    api, row, _, _ = planned
    row.variant = row.control | {"hook": "question"}
    automation.allow(db, "experiment_ads")
    module, name = (pipeline, "generate") if stage == "caption" else (gate, "run_gate")
    original = getattr(module, name)
    calls = []

    def interrupted(*args, **kwargs):
        calls.append(args[2].id)
        if len(calls) == 2:
            raise RuntimeError("Worker interrupted after saving the experiment arms")
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, interrupted)
    with api.client() as client:
        assert autopilot.advance(db, settings, client, now().date()) == []
        db.refresh(row)
        arm_ids = {row.arms[arm] for arm in ("control", "variant")}
        assert len(arm_ids) == 2 and row.status == "drafted" and row.arms["automation"]["retry_after"]
        assert {db.get(Post, key).status for key in arm_ids} == {
            "awaiting_review", "draft" if stage == "caption" else "generated"}
        monkeypatch.setattr(module, name, original)
        assert autopilot.advance(db, settings, client, now().date()) == []  # Respect the retry delay.
        assert autopilot.advance(db, settings, client, now().date(), force=True) == [
            f"experiment_ads {row.id}"]
        assert {row.arms[arm] for arm in ("control", "variant")} == arm_ids
        assert {db.get(Post, key).status for key in arm_ids} == {"awaiting_review"}
        assert automation.waiting(db, row) is None
        assert autopilot.advance(db, settings, client, now().date()) == []


@pytest.mark.parametrize("spent_arm", ["control", "variant"])
def test_spent_experiment_reserve_prevents_starting_paused_ads(db, settings, planned, spent_arm):
    api, row, control, variant = planned
    today = now().date()
    switches.change_all(db, True, "admin")
    switches.change(db, "ad_start", False, "admin")
    db.commit()
    with api.client() as client:
        autopilot.advance(db, settings, client, today)
        autopilot.review_queue(db, settings)
        settings.ai_mode = "live"
        autopilot.advance(db, settings, client, today)
        assert row.status == "running" and set(api.ads.values()) == {"PAUSED"}
        line = control if spent_arm == "control" else variant
        replace_days(db, line, today, today, [dict(
            day=today, spend=row.cap_cents // 2, impressions=1000, clicks=30, website_clicks=20,
            conversions=0)])
        automation.allow(db, "ad_start")
        sent = len(api.sent)
        assert autopilot.advance(db, settings, client, today) == []
        assert len(api.sent) == sent and set(api.ads.values()) == {"PAUSED"}
        assert "testing reserve" in automation.waiting(db, row)
        # The direct placement action enforces the cap too, independently of the worker.
        ad = db.scalar(select(AdCreative).where(AdCreative.line_id == line.id))
        with pytest.raises(ValueError, match="testing reserve"):
            creative.start_test_ad(db, settings, ad, AdsAPI(db, settings, line, client), "admin")
        assert len(api.sent) == sent


@pytest.mark.parametrize("case", ["registered_pair", "unregistered_post", "unrelated_ad", "ended", "organic"])
def test_only_registered_open_experiment_arms_are_exempt_from_each_other(db, settings, planned, case):
    _, row, _, _ = planned
    row.variant = row.control | {"hook": "question"}
    db.commit()
    experiments.request_variants(db, settings, row)
    control, variant = (db.get(Post, row.arms[arm]) for arm in ("control", "variant"))
    automation.approve(db, settings, control)
    # A visual or audience test may intentionally use identical copy with different media/targeting.
    variant.caption, variant.parts, variant.fact_ids = control.caption, control.parts, control.fact_ids
    if case in {"unregistered_post", "unrelated_ad"}:
        other = pipeline.draft(db, variant.platform, variant.campaign, variant.asset_ids, variant.facts_id,
                               ad_only=True)
        other.caption, other.parts, other.fact_ids = variant.caption, variant.parts, variant.fact_ids
        other.style_tags = variant.style_tags  # Copying the experiment tag cannot grant an exemption.
        if case == "unregistered_post":
            variant = other
        else:
            other.status = "approved"
    elif case == "ended":
        row.status = "winner"
    elif case == "organic":
        control.ad_only = variant.ad_only = False
    db.commit()
    check = next(result for result in gate.evaluate(db, settings, variant)[0] if result.name == "duplicates")
    assert check.passed == (case == "registered_pair")
    assert check.details["experiment_companions"] == (
        [control.id] if case in {"registered_pair", "unrelated_ad"} else [])


@pytest.mark.parametrize("dimension", ["hook", "location"])
def test_weekly_agent_proposes_runs_measures_and_learns_from_a_split(db, settings, sample, monkeypatch, dimension):
    api, today = automation.Ads(), now().date()
    automation.read(db, settings, api)
    db.scalar(select(AdExperiment)).status = "retired"
    source = automation.facebook_post(db, settings)
    original_caption = source.caption
    switches.change_all(db, True, "admin")
    db.commit()
    settings.ads_agent_enabled, settings.ai_mode = True, "live"
    settings.anthropic_api_key = settings.meta_ads_token  # The sample fixture's fake token.
    # Keep the real draft/generation/check orchestration, using its offline caption and check fixtures.
    request_variants = experiments.request_variants

    def fixture_variants(db, settings, row):
        previous = settings.ai_mode
        settings.ai_mode = "fixture"
        try:
            return request_variants(db, settings, row)
        finally:
            settings.ai_mode = previous

    monkeypatch.setattr(research, "request_variants", fixture_variants)
    monkeypatch.setattr(creative, "evaluate", lambda db, settings, p, **_: ([], load_assets(db, p.asset_ids)))
    turns, created, experiment_ids = [], {}, []

    def call(name, args, key):
        return {"type": "tool_use", "id": key, "name": name, "input": args}

    def answer(request):
        if request.url.host != "api.anthropic.com":
            return api.answer(request)
        message = json.loads(request.content)["messages"][-1]
        turns.append(message)
        step = len(turns)
        results = {} if step == 1 else {
            result["tool_use_id"]: json.loads(result["content"]) for result in message["content"]
            if not result.get("is_error")}
        if step > 1:
            assert len(results) == len(message["content"]), message
        if step == 1:
            assert json.loads(message["content"])["allocation_plan"]["data_health"]["status"] == "ok"
            calls = [call("get_performance", {}, "performance"),
                     call("get_platform_targeting", {"platform": "facebook"}, "targeting")]
        elif step == 2:
            assert results["targeting"]["can_create_lines"]
            assert results["performance"]["paid_lines"]
            calls = [call("find_targeting", dict(platform="facebook", kind="location", query="chicago"), "place")]
        elif step == 3:
            place = results["place"]["options"][0]["ref"]
            calls = [call("create_test_line", dict(
                like_line=sample["facebook"].id, audience="homeowners", daily_cents=500, arm=arm,
                reason="Compare one controlled content or placement change.",
                **({"locations": [place]} if dimension == "location" and arm == "variant"
                   else {"location": "United States"})), arm) for arm in ("control", "variant")]
        elif step == 4:
            assert all(result["status"] == "created" for result in results.values())
            created.update({arm: results[arm]["line"] for arm in ("control", "variant")})
            calls = [call("propose_experiment", dict(
                source_id=source.id, hypothesis="The variant earns more website visits at equal spend.",
                tag=dimension, value="Chicago" if dimension == "location" else "question",
                audience="homeowners", location="United States", cap_cents=14000,
                control_line=created["control"], variant_line=created["variant"]), "experiment")]
        elif step == 5:
            experiment_ids.append(results["experiment"]["id"])
            calls = [call("request_variants", {"id": experiment_ids[0]}, "drafts")]
        else:
            assert step == 6 and results["drafts"]["control"] and results["drafts"]["variant"]
            calls = [call("write_report", {"text": "Prepared a matched experiment. Keep core budgets unchanged.",
                "recommendations": [{"kind": "experiment", "action": "Measure the matched split.",
                                     "why": "Change only one dimension.", "entity_id": experiment_ids[0]}]}, "report")]
        return httpx.Response(200, json={"stop_reason": "tool_use", "content": calls})

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        report = research.weekly_agent(db, settings, client, today)
        assert report.data["allocation_review"]["review_mode"] == "agent"
        assert report.data["reviewed_decisions"] == {} and len(turns) == 6
        row = db.get(AdExperiment, experiment_ids[0])
        assert row.status == "drafted"
        assert (row.arms["control"] == row.arms["variant"]) == (dimension == "location")
        settings.ai_mode = "fixture"
        assert set(autopilot.review_queue(db, settings)) == {row.arms["control"], row.arms["variant"]}
        settings.ai_mode = "live"
        autopilot.advance(db, settings, client, today)
        assert automation.waiting(db, row) is None
        assert row.status == "running" and set(api.ads.values()) == {"ACTIVE"}
        ads = db.scalars(select(AdCreative).where(AdCreative.line_id.in_(created.values()))).all()
        assert len(ads) == 2 and {ad.status for ad in ads} == {"active"}
        assert api.made == [("555", "PAUSED"), ("556", "PAUSED")]
        assert autopilot.advance(db, settings, client, today) == [] and len(api.made) == 2
        assert source.caption == original_caption and not source.ad_only
        # Complete reporting in virtual time; misleading all-click counts must not pick the winner.
        for arm, key in created.items():
            line = db.get(AdLine, key)
            replace_days(db, line, today, today + timedelta(days=13), [dict(
                day=today + timedelta(days=offset), spend=500, impressions=1000, conversions=0,
                clicks=100 if arm == "control" else 90, website_clicks=5 if arm == "control" else 80)
                for offset in range(14)])
        db.commit()
        experiments.conclude(db, row, today + timedelta(days=14))
        db.commit()
        assert row.status == "winner" and row.result["metric"] == "website click rate (early indicator)"
        for key in created.values():
            line = db.get(AdLine, key)
            limits.enforce(db, settings, line, AdsAPI(db, settings, line, client), today + timedelta(days=14))
            assert not line.active and api.status[line.budget_id] == "PAUSED"
        autopilot.advance(db, settings, client, today + timedelta(days=14))
        guidance = db.scalar(select(AdPlaybook).where(AdPlaybook.experiment_id == row.id))
        if dimension == "hook":
            assert guidance.status == "approved" and guidance.tags == {"hook": "question"}
            assert experiments.playbook(db, "facebook", "homeowners")["hook"] == "question"
            assert "hook" not in experiments.playbook(db, "facebook", "trade")
        else:
            assert guidance is None  # A geographic winner does not change content guidance.
