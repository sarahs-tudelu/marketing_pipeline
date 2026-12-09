import json
import re
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select, text

from social.ads import allocation, creative, crm, events, experiments, research
from social.ads.data import (
    LeadBatch,
    LineInput,
    PolicyInput,
    import_leads,
    policy,
    register,
    replace_days,
    set_policy,
    tracking,
)
from social.ads.demo import seed
from social.ads.models import AdAudit, AdDay, AdDecision, AdExperiment, AdLead, AdLine
from social.ads.providers import AdsAPI
from social.app import create_app
from social.db import make_engine, now
from social.lifecycle import transition
from social.models import Account, Control, MediaCampaign, Post
from social.security import Vault


@pytest.fixture
def portfolio(db, settings):
    today = now().date()
    seed(db, settings, today)
    return today


def test_sample_and_weekly_guardrails(db, portfolio):
    report = allocation.plan_week(db, portfolio)
    assert report.data["ready"]
    decisions = db.scalars(select(AdDecision)).all()
    assert len(decisions) == 4
    amounts = {}
    for d in decisions:
        assert 0.8 * d.before <= d.after <= 1.2 * d.before
        amounts[d.line_id] = d.after
    assert sum(amounts.values()) <= report.data["daily_pool_cents"]
    assert max(amounts.values()) <= report.data["daily_pool_cents"] * 0.60
    assert sum(s["leads"] for s in report.data["stats"].values()) == 17
    assert all(r is not None for r in [policy(db).started, policy(db).crm_through])
    assert allocation.plan_week(db, portfolio).data == report.data
    assert db.scalar(select(func.count()).select_from(AdDecision)) == 4


def test_duplicate_meta_account_object_and_tracking(db, portfolio):
    line = db.scalar(select(AdLine).where(AdLine.network == "meta"))
    with pytest.raises(ValueError, match="already registered"):
        register(
            db,
            LineInput(
                campaign_ids=line.campaign_ids,
                platform="instagram",
                account="act_" + line.account,
                report_id=line.report_id,
                budget_id=line.budget_id,
                daily_cents=1,
                currency="USD",
            ),
            "admin",
        )
    with pytest.raises(ValueError, match="ad set ID in both ID fields"):
        register(
            db,
            LineInput(
                campaign_ids=line.campaign_ids,
                platform="facebook",
                account=line.account,
                report_id="act_" + line.account,
                budget_id="act_" + line.account,
                daily_cents=1,
                currency="USD",
            ),
            "admin",
        )
    url = tracking(line, "https://tudelu.com/contact?utm_campaign=old&product=canopy#form", "creative")
    assert parse_qs(urlsplit(url).query)["utm_campaign"] == [line.id]
    assert "product=canopy" in url and url.endswith("#form")


def test_restatement_and_lead_replay(db, portfolio):
    line = db.scalar(select(AdLine))
    day = portfolio - timedelta(days=2)
    replace_days(
        db, line, day, day, [{"day": day, "spend": 32, "impressions": 22, "clicks": 1, "conversions": 8}]
    )
    db.flush()
    assert db.get(AdDay, (line.id, day)).spend == 32
    replace_days(db, line, day, day, [])
    db.flush()
    assert db.get(AdDay, (line.id, day)).spend == 0
    with pytest.raises(ValueError, match="ambiguous"):
        replace_days(
            db, line, day, day, [dict(day=portfolio, spend=1, impressions=0, clicks=0, conversions=0)]
        )
    lead = {
        "id": "receipt",
        "day": day,
        "qualified": True,
        "updated_at": now() - timedelta(hours=3),
        "utm_medium": "paid_social",
        "utm_source": line.platform,
        "utm_campaign": line.id,
    }
    batch = LeadBatch(through=day, leads=[lead, lead])
    assert import_leads(db, batch, "crm") == 1
    assert import_leads(db, batch, "crm") == 0
    db.flush()
    assert db.get(AdLead, "receipt").line_id == line.id
    updated = lead | {"utm_medium": "social", "updated_at": now()}
    assert import_leads(db, LeadBatch(through=day, leads=[updated]), "crm") == 1
    assert db.get(AdLead, "receipt").line_id is None


class Ledger:
    def __init__(self, amount):
        self.amount = amount
        self.writes = []

    def budget(self, line):
        return self.amount

    def set_budget(self, line, amount):
        self.amount = amount
        self.writes.append(amount)


def test_crm_stage_picker_does_not_choose_qualification(settings):
    settings.auth_mode = "crm"
    settings.crm_access_url = "https://api.tudelu.com/api/auth/social-studio/access"

    def handler(request):
        assert request.url.path == "/api/pipelines" and request.url.params["audience"] == "lead"
        assert request.headers["Cookie"] == "TUDELU_TOKEN=sample"
        return httpx.Response(
            200,
            json=[
                {
                    "id": 7,
                    "name": "Intake",
                    "audience": "lead",
                    "isActive": True,
                    "stages": [{"id": 12, "name": "Received"}, {"id": 14, "name": "Sales accepted"}],
                }
            ],
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        choices = crm.stage_choices(settings, "sample", client)
    assert choices[0]["stages"] == [{"id": 12, "name": "Received"}, {"id": 14, "name": "Sales accepted"}]


def test_closed_event_pauses_once_after_rollout(db, settings, portfolio):
    from social.ads import limits
    from social.ads.models import AdEvent

    event = db.get(AdEvent, "sample-expo")
    event.status = "cancelled"
    line = register(
        db,
        LineInput(
            campaign_ids=[db.scalar(select(MediaCampaign.id))],
            platform="facebook",
            account="123",
            report_id="444",
            budget_id="444",
            pool="event",
            event_id=event.id,
            location="Las Vegas",
            daily_cents=500,
            currency="USD",
        ),
        "admin",
    )
    api = Ledger(500)
    limits.enforce(db, settings, line, api, portfolio)
    assert not api.writes
    managed(db, settings, portfolio)
    limits.enforce(db, settings, line, api, portfolio)
    limits.enforce(db, settings, line, api, portfolio)
    assert api.writes == [0] and not line.active


def test_missing_reporting_day_is_backfilled_atomically(db, settings, portfolio, monkeypatch):
    from social.ads import jobs

    line = db.scalar(select(AdLine))
    first = portfolio - timedelta(days=18)
    db.delete(db.get(AdDay, (line.id, first)))
    db.commit()
    windows = []

    class API:
        def __init__(self, *args):
            pass

        def report(self, start, end):
            windows.append((start, end))
            if len(windows) == 2:
                raise ValueError("Provider unavailable")
            return []

    monkeypatch.setattr(jobs, "AdsAPI", API)
    with pytest.raises(ValueError):
        jobs.sync_line(db, settings, line, None, portfolio)
    db.rollback()
    assert windows[0][0] == first and db.get(AdDay, (line.id, first)) is None


def managed(db, settings, today):
    state = policy(db)
    state.started = today - timedelta(days=21)
    state.mode = "managed"
    state.approval_cents = 0
    settings.ads_enabled = settings.ads_writes_enabled = True
    db.commit()


def test_recommend_rollout_stop_and_verified_write(db, settings, portfolio):
    decision = db.scalar(select(AdDecision).where(AdDecision.after < AdDecision.before))
    api = Ledger(decision.before)
    with pytest.raises(ValueError, match="disabled"):
        allocation.apply_budget(db, settings, decision, api, portfolio, "worker")
    with pytest.raises(ValueError, match="two weeks"):
        set_policy(db, PolicyInput(monthly_cents=400000, mode="decreases"), "admin", portfolio)
    managed(db, settings, portfolio)
    db.get(Control, 1).killed = True
    db.commit()
    with pytest.raises(ValueError, match="paused"):
        allocation.apply_budget(db, settings, decision, api, portfolio, "worker")
    db.get(Control, 1).killed = False
    db.commit()
    allocation.apply_budget(db, settings, decision, api, portfolio, "operator", True)
    assert decision.status == "applied" and api.writes == [decision.after]
    assert db.get(AdLine, decision.line_id).daily_cents == api.amount
    assert db.scalar(select(AdAudit).where(AdAudit.action == "readback")).details["approved_by"] == "operator"
    with pytest.raises(ValueError, match="closed"):
        allocation.apply_budget(db, settings, decision, api, portfolio, "operator", True)


def test_uncertain_delivery_never_replayed(db, settings, portfolio):
    d = db.scalar(select(AdDecision).where(AdDecision.after < AdDecision.before))
    managed(db, settings, portfolio)

    class TimeoutAfterWrite(Ledger):
        def set_budget(self, line, amount):
            super().set_budget(line, amount)
            raise TimeoutError()

    api = TimeoutAfterWrite(d.before)
    with pytest.raises(ValueError, match="readback"):
        allocation.apply_budget(db, settings, d, api, portfolio, "worker")
    assert d.status == "uncertain"
    with pytest.raises(ValueError, match="closed"):
        allocation.apply_budget(db, settings, d, api, portfolio, "worker")
    allocation.reconcile(db, d, api, "reviewer")
    assert d.status == "applied" and len(api.writes) == 1


def test_data_freshness_and_increase_approval(db, settings, portfolio):
    managed(db, settings, portfolio)
    d = db.scalar(select(AdDecision).where(AdDecision.after > AdDecision.before))
    assert d
    with pytest.raises(ValueError, match="human"):
        allocation.authorize(db, settings, d, portfolio, "worker")
    policy(db).crm_through = portfolio - timedelta(days=3)
    db.commit()
    with pytest.raises(ValueError, match="coverage"):
        allocation.authorize(db, settings, d, portfolio, "admin", human=True)


def test_worker_respects_agent_selection_and_new_tracking_failure(db, settings, portfolio):
    from social.ads.models import AdReport
    from social.ads.review import ReviewInput, save_review

    managed(db, settings, portfolio)
    settings.ads_agent_enabled = True
    settings.ai_mode = "live"
    d = db.scalar(select(AdDecision).where(AdDecision.after < AdDecision.before))
    line = db.get(AdLine, d.line_id)
    report = db.get(AdReport, d.week)
    report.data = report.data | {"review_run_id": "current"}
    db.commit()
    offered = {d.id: [d.before, d.after]}
    review = ReviewInput(text="Reduce this week's daily budget.", selected_decision_ids=[d.id])
    with pytest.raises(ValueError, match="selected"):
        allocation.authorize(db, settings, d, portfolio, "worker")
    with pytest.raises(ValueError, match="eligible"):
        save_review(db, portfolio, review, {}, {d.id: [d.before, 1]}, live=True, run_id="current")
    save_review(db, portfolio, review, {}, offered, live=True, run_id="current")
    db.commit()
    assert allocation.authorize(db, settings, d, portfolio, "worker") == line
    settings.ai_mode = "fixture"
    with pytest.raises(ValueError, match="selected"):
        allocation.authorize(db, settings, d, portfolio, "worker")
    settings.ai_mode = "live"
    for offset in range(1, 9):
        day = db.get(AdDay, (line.id, portfolio - timedelta(days=offset)))
        day.conversions = 5 if offset > 1 else 0
    db.commit()
    assert line.network in allocation.tracking_flags(db, [line], portfolio)
    with pytest.raises(ValueError, match="tracking"):
        allocation.authorize(db, settings, d, portfolio, "worker")


def test_target_cpa_posterior_is_reproducible_and_uses_cents():
    from datetime import date

    stats = {"one": {"spend": 25000, "leads": 10}, "two": {"spend": 25000, "leads": 2}}
    week = date(2026, 11, 30)
    result = allocation.posterior(stats, week, 4000)
    assert result == allocation.posterior(stats, week, 4000)
    one, two = result.values()
    assert one["p_beats_target"] > 0.5 > two["p_beats_target"]
    assert one["win_share"] > two["win_share"]
    low, high = one["cpa_80pct_interval_cents"]
    assert low < one["posterior_cpa_median_cents"] < high
    assert allocation.posterior(stats, week, None)["one"]["p_beats_target"] is None


def test_migration_moves_the_environment_target_into_budget_controls(settings, monkeypatch, tmp_path):
    server_env = tmp_path / "server.env"
    server_env.write_text("ADS_TARGET_CPA_CENTS=40000\n", encoding="utf-8")
    monkeypatch.setenv("TUDELU_ENV_FILE", str(server_env))
    monkeypatch.delenv("ADS_TARGET_CPA_CENTS", raising=False)
    config = Config("alembic.ini")
    with patch("social.config.Settings", return_value=settings):
        command.upgrade(config, "c031a7b8e529")
        engine = make_engine(settings.database_dsn)
        try:
            with engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO ad_policy (id, monthly_cents, event_cents, reserve_percent, platform_percent,"
                    " daily_floor, approval_cents, lag_days, mode, killed)"
                    " VALUES (1, 400000, 0, 12, 60, 1000, 5000, 7, 'recommend', 0)"
                ))
            command.upgrade(config, "head")
            with engine.connect() as connection:
                row = connection.execute(text("SELECT monthly_cents, target_cpa_cents FROM ad_policy")).one()
            assert tuple(row) == (400000, 40000)
            command.check(config)
        finally:
            engine.dispose()


def test_changed_target_reopens_review_without_rewriting_weekly_amounts(db, portfolio):
    report = allocation.plan_week(db, portfolio)
    decisions = list(db.scalars(select(AdDecision)))
    amounts = {d.id: (d.before, d.after) for d in decisions}
    report.data = report.data | {"reviewed_decisions": {decisions[0].id: list(amounts[decisions[0].id])}}
    policy(db).target_cpa_cents = 12000
    db.commit()
    report = allocation.plan_week(db, portfolio)
    assert report.data["target_cpa_cents"] == 12000 and report.data["reviewed_decisions"] == {}
    assert all(0 <= d.reason["p_beats_target"] <= 1 for d in decisions)
    assert amounts == {d.id: (d.before, d.after) for d in decisions}


def test_daily_worker_applies_only_the_reviewed_amount_once(db, settings, portfolio, monkeypatch):
    from social.ads import jobs

    managed(db, settings, portfolio)
    settings.ai_mode = "live"
    settings.ads_agent_enabled = True
    settings.anthropic_api_key = SecretStr("fixture")
    decision = db.scalar(select(AdDecision).where(AdDecision.after < AdDecision.before))
    providers = {line.id: Ledger(line.daily_cents) for line in db.scalars(select(AdLine))}
    monkeypatch.setattr(jobs, "sync_line", lambda *args: None)
    monkeypatch.setattr(jobs.ad_results, "sync_account", lambda *args: None)
    monkeypatch.setattr(jobs, "AdsAPI", lambda db, settings, line, client: providers[line.id])
    calls = []

    def reply(request):
        assert request.url.host == "api.anthropic.com"
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "content": [
                    {
                        "type": "tool_use",
                        "id": "review",
                        "name": "write_report",
                        "input": {
                            "text": "Reduce the selected daily budget.",
                            "selected_decision_ids": [decision.id],
                        },
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        assert jobs.run_daily(db, settings, client, portfolio) == []
        assert jobs.run_daily(db, settings, client, portfolio) == []
    assert len(calls) == 1 and decision.status == "applied"
    assert providers[decision.line_id].writes == [decision.after]
    assert sum(len(api.writes) for api in providers.values()) == 1


def test_tudelu_crm_session_paging_and_privacy(db, settings, portfolio):
    settings.auth_mode = "crm"
    settings.crm_access_url = "https://api.tudelu.com/api/auth/social-studio/access"
    line = db.scalar(select(AdLine))

    def response(req):
        assert req.url.path == "/api/leads" and req.url.params["pipelineId"] == "12"
        assert req.headers["cookie"] == "TUDELU_TOKEN=test-cookie"
        p = int(req.url.params["page"])
        return httpx.Response(
            200,
            json={
                "page": p,
                "total": 2,
                "totalPages": 2,
                "data": [
                    {
                        "id": p,
                        "pipelineId": 12,
                        "stageId": 1 if p == 1 else 5,
                        "company": {"name": "private"},
                        "notes": "private",
                        "updatedAt": (now() - timedelta(days=1)).isoformat(),
                        "publicIntake": {
                            "acceptedLeadId": f"opaque-{p}",
                            "acceptedAt": str(portfolio - timedelta(days=4)) + "T12:00:00Z",
                            "attribution": {
                                "adStorage": "granted",
                                "adUserData": "granted",
                                "utm_campaign": line.id,
                                "utm_source": line.platform,
                                "utm_medium": "paid_social",
                            },
                        },
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        assert crm.sync_session(db, settings, "test-cookie", 12, {5}, "crm:7", client) == 2
    assert not db.get(AdLead, "tudelu-opaque-1").qualified
    assert db.get(AdLead, "tudelu-opaque-2").qualified
    assert "private" not in str(db.get(AdLead, "tudelu-opaque-2").__dict__)
    assert "test-cookie" not in str([a.details for a in db.scalars(select(AdAudit))])


def test_session_denied_never_advances_crm_watermark(db, settings):
    settings.auth_mode = "crm"
    settings.crm_access_url = "https://api.tudelu.com/api/auth/social-studio/access"
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(403))) as c:
        with pytest.raises(ValueError, match="403"):
            crm.sync_session(db, settings, "token", 2, {3}, "admin", c)
    assert policy(db).crm_through is None


def test_events_independence_cancellation_and_flight_pool(db, portfolio):
    spec = events.EventInput(
        id="two",
        name="Another expo",
        starts=portfolio + timedelta(days=9),
        ends=portfolio + timedelta(days=11),
        source_url="https://expo.example/event",
        latitude=35,
        longitude=-112,
        city="Phoenix",
        postal_codes=["85001"],
        relevance=0.9,
        attendance=1200,
        audience=["Architects"],
    )
    row = events.record_event(db, spec, "worker", "organizer")
    assert row.status == "tentative"
    assert events.record_event(db, spec, "worker", "mirror").status == "tentative"
    assert (
        events.record_event(
            db, spec.model_copy(update={"source_url": "https://venue.example/official"}), "worker", "venue"
        ).status
        == "confirmed"
    )
    flights = events.event_flights(db, portfolio)
    assert len(flights) == 2
    assert all("meta" in f["targeting"] and f["ad_only"] for f in flights)
    assert sum(f["budget_cents"] for f in flights) <= 60000
    assert (
        events.record_event(db, spec.model_copy(update={"cancelled": True}), "worker", "organizer").status
        == "cancelled"
    )
    assert [f["id"] for f in events.event_flights(db, portfolio)] == ["sample-expo"]


def test_reserve_limits_and_paid_only_lifecycle(db, settings, portfolio):
    e = db.scalar(select(AdExperiment))
    experiments.request_variants(db, settings, e)
    assert e.arms["control"] != e.arms["variant"]
    for arm in ("control", "variant"):
        p = db.get(Post, e.arms[arm])
        assert p.ad_only and p.style_tags["experiment_id"] == e.id
        assert p.status in ("held", "awaiting_review", "approved")
        with pytest.raises(ValueError, match="paid ads"):
            transition(db, p, "scheduled", "invalid")
    with pytest.raises(ValueError, match="budget"):
        experiments.propose_experiment(
            db,
            experiments.ExperimentInput(
                source_id=e.source_id,
                hypothesis="Different hook",
                tag="hook",
                value="problem",
                cap_cents=50000,
            ),
            portfolio,
            "admin",
        )
    with pytest.raises(ValueError, match="winning"):
        experiments.propose_playbook(db, e)
    assert experiments.playbook(db, e.platform) == {}
    assert set(t["name"] for t in research.TOOLS) == {
        "get_allocation_plan",
        "get_convention_calendar",
        "get_performance",
        "get_trend_signals",
        "queue_trend_draft",
        "direct_next_campaign",
        "get_playbook",
        "get_platform_targeting",
        "find_targeting",
        "create_test_line",
        "recommend_targeting",
        "propose_experiment",
        "request_variants",
        "conclude_experiment",
        "propose_playbook_change",
        "write_report",
    }
    with pytest.raises(ValueError, match="Unknown"):
        research.dispatch(db, settings, "set_budget", {"amount": 10000}, portfolio)


def test_linked_assets_and_real_tiktok_ids(db, post):
    from social.models import PostAvailability

    post.platform = "tiktok"
    post.remote_id = "publish-task-id"
    assert not creative.post_id(db, post)
    db.add(PostAvailability(post_id=post.id, state="available", public_ids=["123456"]))
    db.flush()
    assert creative.post_id(db, post) == "123456"


def test_admin_ads_csrf_and_sample_ui(db, settings, portfolio):
    with TestClient(create_app(settings)) as c:
        res = c.get("/admin/ads?tab=monthly")
        assert res.status_code == 200 and "$4,000.00" in res.text
        assert "Sample construction expo" in c.get("/admin/ads?tab=events").text
        assert c.post("/forms/ads/stop", data={"stopped": "true"}).status_code == 403
        csrf = re.search(r'name="csrf" value="([^"]+)"', res.text)[1]
        assert "Resume ad changes" in c.post("/forms/ads/stop", data={"csrf": csrf, "stopped": "true", "tab": "monthly"}).text


def test_ads_page_explains_the_workflow_and_takes_dollars(db, settings, portfolio):
    from social.ads.web import action_label, usd_cents

    assert [usd_cents(v) for v in ("12.345", "$1,000", "0", "abc")] == ["1235", "100000", "0", "abc"]
    assert action_label("readback") == "Provider budget read back" and action_label("event_tentative")
    allocation.plan_week(db, portfolio)
    db.commit()
    decision = db.scalar(select(AdDecision).order_by(AdDecision.line_id))
    source = db.scalar(select(AdExperiment)).source_id
    with TestClient(create_app(settings)) as c:
        page = c.get("/admin/ads").text
        assert "Weekly budget allocation" not in page
        budgets = c.get("/admin/ads?tab=budgets").text
        assert "Weekly budget allocation" in budgets and "chance of being cheapest" in budgets
        guide = c.get("/admin/ads?tab=guide").text
        for text in ("How the optimizer works",
                     "How the numbers are calculated", "Tracking freeze", "Experiment result", "Setup checklist"):
            assert text in guide and text not in page
        assert "</strong> ? " not in guide  # The old separators were mis-encoded.
        csrf = re.search(r'name="csrf" value="([^"]+)"', budgets)[1]
        controls = {"csrf": csrf, "usd_monthly_cents": "4100.50", "usd_event_cents": "600", "usd_daily_floor": "1",
                    "usd_approval_cents": "50", "reserve_percent": "12", "platform_percent": "60", "lag_days": "7",
                    "usd_target_cpa_cents": "400", "mode": "recommend"}
        c.post("/forms/ads/policy", data=controls)
        assert policy(db, refresh=True).target_cpa_cents == 40000
        budgets = c.get("/admin/ads?tab=monthly").text
        assert 'name="usd_target_cpa_cents" value="400.00"' in budgets
        assert "<b>$400.00</b> per qualified lead" in budgets and "more than $480.00 per extra lead" in budgets
        overview = c.get("/admin/ads").text
        assert "Target $400.00" in overview
        c.post("/forms/ads/policy", data=controls | {"usd_target_cpa_cents": ""})
        assert policy(db, refresh=True).target_cpa_cents == 0
        assert "None. Lines are compared only with each other." in c.get("/admin/ads?tab=monthly").text
        c.post("/forms/ads/policy", data=controls)
        c.post("/forms/ads/compare", data={"csrf": csrf, "id": decision.id, "usd_daily_cents": "36.5"})
        c.post("/forms/ads/experiment", data={"csrf": csrf, "source_id": source, "tag": "hook", "value": "problem",
                                              "usd_cap_cents": "1.00", "hypothesis": "A problem-first hook works."})
    db.expire_all()
    assert policy(db).monthly_cents == 410050
    assert db.get(AdDecision, decision.id).reason["human_daily_cents"] == 3650
    added = db.scalar(select(AdExperiment).where(AdExperiment.hypothesis == "A problem-first hook works."))
    assert added and added.cap_cents == 100 and added.variant["hook"] == "problem"


@pytest.mark.parametrize("platform", ["facebook", "instagram", "linkedin", "x", "pinterest", "tiktok"])
def test_provider_reporting_units_write_and_readback(db, settings, platform, connect_x_ads):
    day = now().date() - timedelta(days=1)
    campaign = MediaCampaign(name="network contract", brief={})
    db.add(campaign)
    db.flush()
    line = register(
        db,
        LineInput(
            campaign_ids=[campaign.id],
            platform=platform,
            account="100",
            report_id="9",
            budget_id="9",
            daily_cents=2500,
            currency="USD",
        ),
        "admin",
    )
    if line.network == "meta":
        db.get(Account, platform).credentials = Vault(settings).encrypt({"system_token": "organic-only"})
        settings.meta_ads_token = SecretStr("mock-meta")
    elif line.network == "x":
        connect_x_ads()
    else:
        setattr(settings, "ads_" + line.network + "_token", SecretStr("sample"))
    changed = []

    def handler(req):
        path = req.url.path
        if platform == "x":
            assert req.headers["Authorization"] == "Bearer shared-x-token"
        if req.method != "GET":
            changed.append(req)
            if line.network == "tiktok":
                return httpx.Response(200, json={"code": 0, "data": {}})
            return httpx.Response(200, json={})
        amount = 3000 if changed else 2500
        data = None
        if line.network == "meta":
            assert req.headers["Authorization"] == "Bearer mock-meta"
            if "insights" in path:
                data = {
                    "data": [
                        {
                            "date_start": str(day),
                            "account_id": "100",
                            "account_currency": "USD",
                            "spend": "12.34",
                            "impressions": "45",
                            "clicks": "2",
                            # Meta's link clicks also count lead forms; outbound clicks are the website's.
                            "actions": [{"action_type": "lead", "value": "1"}, {"action_type": "link_click", "value": "2"}],
                            "outbound_clicks": [{"action_type": "outbound_click", "value": "1"}],
                        }
                    ]
                }
            elif "act_" in path:
                data = {"currency": "USD"}
            else:
                data = {"account_id": "100", "status": "ACTIVE", "daily_budget": str(amount)}
        elif platform == "linkedin":
            if "Analytics" in path:
                assert req.headers["X-RestLi-Method"] == "FINDER"
                assert b"pivot=CAMPAIGN" in req.url.query
                assert b"campaigns=List(urn%3Ali%3AsponsoredCampaign%3A" + line.report_id.encode() + b")" in req.url.query
                assert b"fields=dateRange,costInLocalCurrency,impressions,clicks," in req.url.query
                assert b"landingPageClicks" in req.url.query
                data = {
                    "elements": [
                        {
                            "dateRange": {"start": {"year": day.year, "month": day.month, "day": day.day}},
                            "costInLocalCurrency": "12.34",
                            "impressions": 45,
                            "clicks": 2,
                            "externalWebsiteConversions": 1,
                            "landingPageClicks": 1,
                        }
                    ]
                }
            elif "Campaigns" in path:
                data = {
                    "status": "ACTIVE",
                    "dailyBudget": {"amount": str(amount / 100), "currencyCode": "USD"},
                }
            else:
                data = {"currency": "USD"}
        elif platform == "x":
            if "/stats/" in path:
                data = {
                    "data": [
                        {
                            "id": "9",
                            "id_data": [
                                {
                                    "metrics": {
                                        "billed_charge_local_micro": [12340000],
                                        "impressions": [45],
                                        "clicks": [2],
                                        "url_clicks": [1],
                                        "conversion_sign_ups": {"post_engagement": [1]},
                                    }
                                }
                            ],
                        }
                    ]
                }
            elif "/campaigns/" in path:
                data = {
                    "data": {"entity_status": "ACTIVE", "daily_budget_amount_local_micro": amount * 10000}
                }
            elif "/line_items" in path:
                data = {"data": [{"id": "9"}]}
            else:
                data = {"data": {"currency": "USD", "timezone": "America/New_York"}}
        elif platform == "tiktok":
            if "/report/" in path:
                data = {
                    "list": [
                        {
                            "dimensions": {"adgroup_id": "9", "stat_time_day": str(day)},
                            "metrics": {"spend": "12.34", "impressions": 45, "clicks": 2, "conversion": 1},
                        }
                    ],
                    "page_info": {"total_page": 1},
                }
            elif "/adgroup/" in path:
                data = {
                    "list": [
                        {
                            "adgroup_id": "9",
                            "budget_mode": "BUDGET_MODE_DAY",
                            "budget": amount / 100,
                            "operation_status": "ENABLE",
                        }
                    ]
                }
            else:
                data = {"list": [{"advertiser_id": "100", "currency": "USD"}]}
            data = {"code": 0, "data": data}
        else:
            if "metrics_ready" in path:
                data = {"conversion_metrics_ready": True, "non_conversion_metrics_ready": True}
            elif "analytics" in path:
                data = [
                    {
                        "DATE": str(day),
                        "SPEND_IN_MICRO_DOLLAR": 12340000,
                        "IMPRESSION_1": 45,
                        "CLICKTHROUGH_1": 2,
                        "TOTAL_CONVERSIONS": 1,
                        "OUTBOUND_CLICK_1": 1,
                    }
                ]
            elif "ad_groups" in path:
                data = {
                    "budget_type": "DAILY",
                    "status": "ACTIVE",
                    "budget_in_micro_currency": amount * 10000,
                }
            else:
                data = {"currency": "USD"}
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        api = AdsAPI(db, settings, line, c)
        [stat] = api.report(day, day)
        assert (stat["spend"], stat["impressions"], stat["clicks"], stat["conversions"]) == (1234, 45, 2, 1)
        # Clicks that opened the website: TikTok's clicks are all destination clicks.
        assert stat["website_clicks"] == (2 if platform == "tiktok" else 1)
        assert api.budget(line) == 2500
        api.set_budget(line, 3000)
        assert api.budget(line) == 3000
        r = changed[0]
        if platform == "linkedin":
            assert json.loads(r.content)["patch"]["$set"]["dailyBudget"]["amount"] == "30.00"
        if platform == "pinterest":
            assert json.loads(r.content)[0]["budget_in_micro_currency"] == 30000000
        if platform == "x":
            assert r.url.params["daily_budget_amount_local_micro"] == "30000000"


def test_empty_ads_page_explains_what_is_missing(db, settings):
    with TestClient(create_app(settings)) as c:
        page = c.get("/admin/ads")
        guide = c.get("/admin/ads?tab=guide")
        budgets = c.get("/admin/ads?tab=budgets")
    assert page.status_code == 200 and "Get the optimizer ready" in page.text
    assert "No advertising lines registered yet" in guide.text and "No review this week yet" in guide.text
    assert "Proposals appear once the budget is set" in budgets.text


def test_post_to_ad_is_repeatable_and_preserves_published_source(db, settings, post, portfolio):
    from social.ads.trafficking import flight
    from social.gate import run_gate
    from social.human_review import approve
    from social.pipeline import generate

    post.status, post.remote_id = "published", "live-original"
    post.published_at = now()
    db.commit()
    with TestClient(create_app(settings)) as client:
        csrf = client.get("/api/session").json()["csrf"]
        url = f"/forms/posts/{post.id}/create-ad"
        assert client.post(url, data={}).status_code == 403
        response = client.post(url, data={"csrf": csrf}, follow_redirects=False)
        assert response.status_code == 303
        location = response.headers["location"]
        assert client.post(url, data={"csrf": csrf}, follow_redirects=False).headers["location"] == location
        copied = db.get(Post, location.split("/")[-1])
        db.refresh(post)
        assert copied.ad_only and copied.style_tags["source_post_id"] == post.id
        # The ad keeps the post's media and facts and gets its own copy, written for people who don't
        # follow Tudelu: no hashtags or links, and a recorded copy style.
        assert copied.asset_ids == post.asset_ids and copied.facts_id == post.facts_id and not copied.caption
        assert copied.status == "draft" and not copied.remote_id and post.remote_id == "live-original"
        generate(db, settings, copied)
        assert copied.status == "generated" and copied.caption != post.caption
        assert "#" not in copied.caption and "http" not in copied.caption
        assert {"angle", "hook", "tone", "length", "cta"} <= copied.style_tags.keys()
        assert post.status == "published" and not post.ad_only and not copied.approved_digest
        run_gate(db, settings, copied)
        assert copied.status == "awaiting_review"
        review_page = client.get("/admin/ads?tab=creative")
        assert f'href="/posts/{copied.id}?source=media-queue">Review in Social Studio</a>' in review_page.text
        approve(db, settings, copied, "admin", copied.approved_digest)
        assert copied.status == "approved"
        line = db.scalar(select(AdLine).where(AdLine.platform == copied.platform, AdLine.pool == "core"))
        res = client.post("/forms/ads/promote", data={"csrf": csrf, "post_id": copied.id, "line_id": line.id, "tab": "creative"})
        assert res.status_code == 200 and "Review for paid use" in res.text
        assert flight(db, copied, line)["pool"] == "core"
        proposal = creative.propose(db, line, copied, "admin")
        original_digest = proposal.evidence["digest"]
        proposal.status = "reviewed"
        copied.caption += " A revised caption."
        db.flush()
        refreshed = creative.propose(db, line, copied, "admin")
        assert refreshed.id == proposal.id and refreshed.status == "pending"
        assert refreshed.evidence["digest"] != original_digest
        post.caption += " Updated source."
        db.commit()
        next_version = client.post(url, data={"csrf": csrf}, follow_redirects=False)
        assert next_version.headers["location"] != location
        next_copy = db.get(Post, next_version.headers["location"].split("/")[-1])
        assert next_copy.status == "draft" and next_copy.style_tags["source_post_id"] == post.id

def test_optimizer_tabs_isolate_sections_and_studio_navigation(db, settings):
    from social.ads.web import TABS
    from social.monitoring import alert

    alert(db, "ad_flight_limit", "Event budget reached", "test-paid")
    alert(db, "scheduling", "Check the post queue", "test-post")
    db.commit()
    with TestClient(create_app(settings)) as client:
        studio = client.get("/").text
        assert '/admin/ads' in studio and '/admin/usage' not in studio and '/admin/analytics' in studio
        assert "Event budget reached" not in studio and "Check the post queue" in studio
        activity = client.get("/admin/ads?tab=activity").text
        assert "Event budget reached" in activity and "Check the post queue" not in activity
        # Each side menu entry opens one tab, and each tab holds its own sections.
        sections = {"overview": "ads-performance", "budgets": "ads-review", "monthly": "ads-controls",
                    "campaigns": "ads-campaigns", "promotions": "ads-content", "report": "ads-report", "downloads": "ads-downloads",
                    "pending": "ads-pending", "automatic": "ads-automatic", "creative": "ads-creative",
                    "experiments": "ads-experiments", "events": "ads-conventions", "lines": "ads-lines",
                    "automation": "ads-automation", "connections": "crm-leads", "guide": "ads-workflow",
                    "activity": "ads-activity"}
        assert set(sections) == set(TABS)
        for tab, section in sections.items():
            page = client.get("/admin/ads", params={"tab": tab})
            assert page.status_code == 200 and f'id="{section}"' in page.text
            assert all(f'id="{other}"' not in page.text for other in sections.values() if other != section)
            assert f'<a href="/admin/ads?tab={tab}" aria-current=page>{TABS[tab]}' in page.text.replace("&amp;", "&")
            assert f"<h1>{TABS[tab]}</h1>" in page.text.replace("&amp;", "&")
            assert '/forms/control' not in page.text and 'class="optimizer-tabs"' not in page.text
            assert '/admin/analytics' not in page.text  # Post performance lives in Social Studio.
        assert 'id="ads-performance"' in client.get("/admin/ads?tab=unknown").text
        assert 'id="ads-lines"' in client.get("/admin/ads?tab=reporting").text  # Its old address still opens.
        for path in ("/admin/conventions", "/admin/usage"):
            page = client.get(path).text
            assert f'<a href="{path}" aria-current=page>' in page and 'href="/admin/ads?tab=pending"' in page
