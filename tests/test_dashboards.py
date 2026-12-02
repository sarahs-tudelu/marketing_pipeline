"""Ads overview and Post performance dashboards: their figures, charts and setup checklist."""

import json
import re
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from social.ads import insights
from social.ads.data import policy
from social.ads.demo import seed
from social.ads.models import AdDay, AdLead
from social.analytics import dashboard as performance
from social.app import create_app
from social.charts import chart_value, spark
from social.db import now
from social.models import Engagement, Post


@pytest.fixture
def portfolio(db, settings):
    today = now().date()
    seed(db, settings, today)
    db.commit()
    return today


def specs(html):
    return [json.loads(m) for m in re.findall(r'<script type="application/json">(.*?)</script>', html, re.S)]


def test_overview_figures_match_the_reported_days(db, portfolio):
    state = policy(db)
    view = insights.overview(db, state, portfolio, 28)
    start, end = portfolio - timedelta(days=28), portfolio - timedelta(days=1)
    spend = db.scalar(select(func.sum(AdDay.spend)).where(AdDay.day.between(start, end)))
    leads = db.scalar(
        select(func.count()).select_from(AdLead).where(AdLead.qualified.is_(True), AdLead.day.between(start, end))
    )
    assert view["current"]["spend"] == spend and view["current"]["leads"] == leads
    chart = view["spend_chart"]
    assert len(chart["labels"]) == 28 and chart["labels"][-1] == end.isoformat()
    assert sum(sum(s["values"]) for s in chart["series"]) == spend
    assert [s["key"] for s in chart["series"]] == ["meta", "linkedin", "x", "tiktok"]  # Fixed colour order.
    assert sum(view["leads_chart"]["series"][0]["values"]) == leads
    assert view["kpis"][2]["value"] == spend / leads
    assert abs(sum(n["spend_share"] for n in view["networks"]) - 1) < 1e-9
    # The latest lag days are shaded: their leads may still qualify.
    band = view["leads_chart"]["band"]
    assert chart["labels"][band["from"]] == (portfolio - timedelta(days=state.lag_days)).isoformat()
    # The sample has 42 days of reporting, so there is no complete earlier 28 days to compare with.
    assert all(k["change"] is None for k in view["kpis"])


def test_short_period_compares_with_the_previous_one(db, portfolio):
    view = insights.overview(db, policy(db), portfolio, 7)
    end = portfolio - timedelta(days=1)

    def spent(first, last):
        return db.scalar(select(func.sum(AdDay.spend)).where(AdDay.day.between(first, last)))

    now_spend, before = spent(end - timedelta(days=6), end), spent(end - timedelta(days=13), end - timedelta(days=7))
    assert view["kpis"][0]["change"] == pytest.approx((now_spend - before) / before)
    assert insights.period("13") == insights.DEFAULT_PERIOD and insights.period("90") == 90


def test_month_pacing_projects_the_recent_daily_rate():
    state = SimpleNamespace(monthly_cents=31000, event_cents=500)
    spend = {date(2026, 1, d): 1000 for d in range(1, 11)}
    pace = insights.pacing(state, date(2026, 1, 11), date(2026, 1, 1), 31, spend, {date(2026, 1, 5): 200})
    assert pace["spent"] == pace["planned_to_date"] == 10000 and pace["vs_plan"] == 1
    assert pace["projected"] == 31000 and pace["remaining"] == 21000 and pace["days_left"] == 21
    assert pace["event_spent"] == 200
    plan, actual, projected = (s["values"] for s in pace["chart"]["series"])
    assert plan[-1] == 31000 and actual[9] == 10000 and actual[10] is None
    assert projected[8] is None and projected[9] == 10000 and projected[-1] == 31000
    first_day = insights.pacing(state, date(2026, 2, 1), date(2026, 2, 1), 28, {}, {})
    assert first_day["spent"] == 0 and first_day["vs_plan"] is None and first_day["projected"] == 0


def test_setup_checklist_reflects_configuration(db, settings, portfolio):
    from social.ads.models import AdLine

    lines = db.scalars(select(AdLine)).all()
    steps = {s["title"]: s for s in insights.setup(db, settings, policy(db), lines, portfolio)["steps"]}
    assert steps["Set the monthly budget"]["state"] == "done"
    assert steps["Register your advertising lines"]["state"] == "done"
    assert steps["Import qualified leads from the CRM"]["state"] == "done"
    assert steps["Turn on daily reporting"]["state"] == "todo" and "ADS_ENABLED" in steps["Turn on daily reporting"]["detail"]
    assert "LinkedIn" in steps["Connect ad accounts on the server"]["detail"]
    assert steps["Set a cost-per-lead target"]["state"] == "optional"
    assert steps["Allow budget changes"]["state"] == "later"
    ready = settings.model_copy(update={"ads_enabled": True})
    policy(db).target_cpa_cents = 15000
    steps = {s["title"]: s for s in insights.setup(db, ready, policy(db), lines, portfolio)["steps"]}
    assert steps["Turn on daily reporting"]["state"] == "done"
    assert steps["Set a cost-per-lead target"]["state"] == "done"


def test_empty_workspace_lists_every_setup_step(db, settings):
    result = insights.setup(db, settings, policy(db), [], now().date())
    assert not result["complete"] and result["done"] == 0
    assert result["steps"][0]["state"] == "todo"


def test_ads_overview_page_draws_charts(db, settings, portfolio):
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads").text
        week = client.get("/admin/ads", params={"tab": "overview", "days": "7"}).text
        budgets = client.get("/admin/ads", params={"tab": "budgets"}).text
        script = client.get("/static/charts.js")
    assert 'id="ads-setup"' in page and "Get the optimizer ready" in page
    assert page.count("data-chart") == 4 and "Daily spend by network" in page and "$4,000.00" in page
    assert "Show as table" in page and "Spend this month" in page
    charts = specs(page)
    assert {c["kind"] for c in charts} == {"columns", "lines"} and all(len(c["labels"]) for c in charts)
    assert re.search(r'href="/admin/ads\?tab=overview&amp;days=7" aria-current="true"', week)
    assert "data-chart" not in budgets
    assert script.status_code == 200 and "data-chart" in script.text
    assert re.search(r'src="/static/charts\.js\?v=\w+"', page)
    assert ' style="' not in page  # The security policy forbids inline styles.


def test_post_performance_counts_live_posts_only(db, settings, post):
    post.status, post.dry_run, post.remote_id = "published", False, "urn:li:share:1"
    post.published_at = now() - timedelta(days=2)
    db.add(Engagement(post_id=post.id, metrics={"views": 1000, "total_interactions": 50}))
    simulated = Post(platform="x", campaign="sim", asset_ids=post.asset_ids, facts_id=post.facts_id,
                     status="published", dry_run=True, published_at=now())
    old = Post(platform="linkedin", campaign="old", asset_ids=post.asset_ids, facts_id=post.facts_id,
               status="published", dry_run=False, remote_id="urn:li:share:2", published_at=now() - timedelta(days=40))
    db.add_all([simulated, old])
    db.flush()
    db.add(Engagement(post_id=old.id, metrics={"views": 400, "total_interactions": 40}))
    db.commit()
    view = performance(db, 30)
    assert view["totals"] == {"posts": 1, "measured": 1, "views": 1000, "interactions": 50, "rate": 0.05}
    assert view["simulated"] == 1
    rate = next(k for k in view["kpis"] if k["key"] == "rate")
    assert rate["change"] == pytest.approx(-0.5)  # 5% now against 10% in the previous 30 days.
    assert sum(sum(s["values"]) for s in view["views_chart"]["series"]) == 1000
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/analytics").text
    assert "Views by publish day" in page and "1 simulated post left out" in page
    assert "5.0%" in page and "Cadence suggestions" in page and "Metrics collection is off" in page
    assert "<h1>Post performance</h1>" in page


def test_spark_and_chart_values():
    assert spark([5]) is None and spark([None, None]) is None
    line = spark([0, 10, None, 5, 5])
    assert line["line"].count("M") == 2 and line["area"].endswith("Z")
    assert chart_value(123456, "money") == "$1,235" and chart_value(1234, "money") == "$12.34"
    assert chart_value(0.0512, "percent") == "5.1%" and chart_value(None, "count") == "—"
