"""Ads overview, ad campaign results and Post performance dashboards: their figures, charts and setup checklist."""

import json
import re
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from social.ads.data import LineInput, delete_line, policy, register
from social.ads.demo import seed
from social.ads.models import AdDay, AdLead, AdLine
from social.ads.reporting import insights
from social.app import create_app
from social.db import now
from social.models import Engagement, MediaCampaign, Post
from social.reporting.analytics import dashboard as performance
from social.reporting.charts import chart_value, spark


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
    view = insights.overview(db, state, portfolio, 28, "spend")
    start, end = portfolio - timedelta(days=28), portfolio - timedelta(days=1)
    spend = db.scalar(select(func.sum(AdDay.spend)).where(AdDay.day.between(start, end)))
    leads = db.scalar(
        select(func.count()).select_from(AdLead).where(AdLead.qualified.is_(True), AdLead.day.between(start, end))
    )
    assert view["current"]["spend"] == spend and view["current"]["leads"] == leads
    # One line per platform, never added together: each platform's line is its own daily spend.
    chart = view["performance_chart"]
    assert chart["kind"] == "lines" and view["metric"] == "spend" and chart["end_labels"]
    assert len(chart["labels"]) == 28 and chart["labels"][-1] == end.isoformat()
    assert sum(sum(s["values"]) for s in chart["series"]) == spend
    assert [s["key"] for s in chart["series"]] == ["meta", "linkedin", "x", "tiktok"]  # Fixed colour order.
    linkedin = db.scalar(select(func.sum(AdDay.spend)).join(AdLine).where(
        AdLine.platform == "linkedin", AdDay.day.between(start, end)))
    assert sum(chart["series"][1]["values"]) == linkedin and chart["series"][0]["short"] == "Meta"
    lead_view = insights.overview(db, state, portfolio, 28, "leads")
    assert sum(sum(s["values"]) for s in lead_view["performance_chart"]["series"]) == leads
    kpis = {k["key"]: k for k in view["kpis"]}
    assert kpis["cpl"]["value"] == spend / leads
    assert abs(sum(n["spend_share"] for n in view["networks"]) - 1) < 1e-9
    # The latest lag days are shaded: their leads may still qualify.
    band = lead_view["performance_chart"]["band"]
    assert chart["labels"][band["from"]] == (portfolio - timedelta(days=state.lag_days)).isoformat()
    assert view["performance_chart"]["band"] is None
    # Website clicks were recorded from three weeks ago in the sample: earlier days are gaps, not zeros.
    web = insights.overview(db, state, portfolio, 28, "website_clicks")["performance_chart"]["series"][0]["values"]
    clicked = db.scalar(select(func.sum(AdDay.website_clicks)).join(AdLine).where(
        AdLine.network == "meta", AdDay.day.between(start, end)))
    assert web[0] is None and web[-1] is not None and sum(v for v in web if v is not None) == clicked
    # Website clicks measure how well the ads do, so they lead the tiles and open the chart.
    assert [k["key"] for k in view["kpis"]] == ["spend", "website_clicks", "cost_per_website_click", "leads", "cpl"]
    website = db.scalar(select(func.sum(AdDay.website_clicks)).where(AdDay.day.between(start, end)))
    assert kpis["website_clicks"]["value"] == website
    # A website click's cost and rate count only the spend and impressions of days that reported them.
    reported = (AdDay.day.between(start, end), AdDay.website_clicks.is_not(None))
    website_spend = db.scalar(select(func.sum(AdDay.spend)).where(*reported))
    assert website_spend < spend
    assert kpis["cost_per_website_click"]["value"] == pytest.approx(website_spend / website)
    assert view["current"]["website_click_rate"] == pytest.approx(
        website / db.scalar(select(func.sum(AdDay.impressions)).where(*reported)))
    assert insights.overview(db, state, portfolio, 28)["metric"] == "website_clicks"
    state.target_cpa_cents = 15000
    cpl = insights.overview(db, state, portfolio, 28, "cpl")["performance_chart"]
    assert cpl["refs"] == [{"label": "Target", "value": 15000}] and cpl["format"] == "money"
    assert insights.overview(db, state, portfolio, 28, "nope")["metric"] == "website_clicks"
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
        monthly = client.get("/admin/ads", params={"tab": "monthly"}).text
        script = client.get("/static/charts.js")
    assert 'id="ads-setup"' in page and "Get the optimizer ready" in page
    # The Overview keeps one chart; the month's pacing has its own tab.
    assert page.count("data-chart") == 1 and "Website clicks by platform" in page and "Spend this month" not in page
    assert "Show as table" in page and "Cost per website click" in page and "Click-through rate" not in page.split("ads-performance")[0]
    assert 'href="/admin/ads?tab=report&amp;days=28"' in page
    assert monthly.count("data-chart") == 1 and "Spend this month" in monthly and "$4,000.00" in monthly
    charts = specs(page) + specs(monthly)
    assert {c["kind"] for c in charts} == {"lines"} and all(len(c["labels"]) for c in charts)
    assert re.search(r'href="/admin/ads\?tab=overview&amp;metric=website_clicks&amp;days=7" aria-current="true"', week)
    assert "data-chart" not in budgets
    assert script.status_code == 200 and "data-chart" in script.text
    assert re.search(r'src="/static/charts\.js\?v=\w+"', page)
    assert ' style="' not in page + monthly  # The security policy forbids inline styles.


def test_campaign_results_list_each_line_with_its_conversions(db, portfolio):
    state = policy(db)
    lines = {line.platform: line for line in db.scalars(select(AdLine))}
    linkedin = lines["linkedin"]
    start, end = portfolio - timedelta(days=28), portfolio - timedelta(days=1)
    # A lead Sales hasn't qualified still counts as a CRM lead, and a deleted line keeps its results.
    db.add(AdLead(id="crm-open", line_id=linkedin.id, day=end - timedelta(days=12), qualified=False, updated_at=now()))
    delete_line(db, lines["tiktok"].id, "admin")
    idle = register(db, LineInput(campaign_ids=[], platform="pinterest", account="sample", report_id="900",
                                  budget_id="900", daily_cents=1000, currency="USD"), "admin")
    db.flush()
    view = insights.campaigns(db, state, portfolio, 28)
    rows = {r["line"].platform: r for r in view["rows"]}
    assert set(rows) == {"linkedin", "facebook", "x", "tiktok", "pinterest"}
    assert rows["tiktok"]["line"].deleted_at and rows["tiktok"]["spend"] > 0
    assert view["rows"][-1]["line"] is idle and not rows["pinterest"]["reported"]

    def total(column, *where):
        return db.scalar(select(func.sum(column)).where(AdDay.line_id == linkedin.id, AdDay.day.between(start, end), *where))

    spend, conversions = total(AdDay.spend), total(AdDay.conversions)
    qualified = db.scalar(select(func.count()).select_from(AdLead).where(
        AdLead.line_id == linkedin.id, AdLead.qualified.is_(True), AdLead.day.between(start, end)))
    row = rows["linkedin"]
    assert (row["spend"], row["conversions"], row["leads"], row["crm_leads"]) == (spend, conversions, qualified, qualified + 1)
    assert row["cpl"] == spend / qualified and row["cost_per_conversion"] == spend / conversions
    assert row["ctr"] == total(AdDay.clicks) / total(AdDay.impressions)
    reported = [r["spend"] for r in view["rows"] if r["reported"]]
    assert reported == sorted(reported, reverse=True)
    assert abs(sum(r["spend_share"] for r in view["rows"] if r["reported"]) - 1) < 1e-9
    # The totals match the overview, which counts every line with spend in the period.
    assert view["totals"]["spend"] == insights.overview(db, state, portfolio, 28)["current"]["spend"]
    assert view["data"]["crm_complete"] and view["data"]["maturing"]
    assert view["data"]["behind"] == [idle]  # The new line hasn't reported yet.


def test_campaign_detail_follows_one_line_day_by_day(db, portfolio):
    state = policy(db)
    line = db.scalar(select(AdLine).where(AdLine.platform == "facebook"))
    view = insights.campaign(db, state, line, portfolio, 7)
    end = portfolio - timedelta(days=1)

    def spent(first, last):
        return db.scalar(select(func.sum(AdDay.spend)).where(AdDay.line_id == line.id, AdDay.day.between(first, last)))

    spend, before = spent(end - timedelta(days=6), end), spent(end - timedelta(days=13), end - timedelta(days=7))
    kpis = {k["key"]: k for k in view["kpis"]}
    assert kpis["spend"]["value"] == spend and kpis["spend"]["change"] == pytest.approx((spend - before) / before)
    assert sum(view["spend_chart"]["series"][0]["values"]) == spend
    assert view["spend_chart"]["refs"] == [{"label": "Daily budget now", "value": line.daily_cents}]
    # Conversions are drawn as running totals, ending at the period's figures.
    platform, crm, qualified = view["conversions_chart"]["series"]
    assert platform["values"][-1] == view["current"]["conversions"]
    website = db.scalar(select(func.sum(AdDay.website_clicks)).where(
        AdDay.line_id == line.id, AdDay.day.between(end - timedelta(days=6), end)))
    assert kpis["website_clicks"]["value"] == website == sum(view["website_chart"]["series"][0]["values"])
    assert kpis["cost_per_website_click"]["value"] == pytest.approx(spend / website)
    assert qualified["values"][-1] == kpis["leads"]["value"] and crm["values"][-1] == view["current"]["crm_leads"]
    assert all(a <= b for a, b in zip(platform["values"], platform["values"][1:]))
    state.crm_through = end - timedelta(days=2)  # Days the CRM doesn't cover yet stay blank.
    assert insights.campaign(db, state, line, portfolio, 7)["conversions_chart"]["series"][2]["values"][-2:] == [None, None]
    assert view["conversions_chart"]["band"]["from"] == 7 - state.lag_days


def test_ad_campaigns_tab_lists_lines_and_opens_one(db, settings, portfolio):
    line = db.scalar(select(AdLine).where(AdLine.platform == "facebook"))
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads", params={"tab": "campaigns"}).text
        detail = client.get("/admin/ads", params={"tab": "campaigns", "line": line.id, "days": "7"}).text
        missing = client.get("/admin/ads", params={"tab": "campaigns", "line": "missing"}).text
    assert "<h1>Ad campaigns</h1>" in page and "Results by ad campaign" in page and "All ad campaigns" in page
    assert f'href="/admin/ads?tab=campaigns&amp;line={line.id}&amp;days=28#ads-campaign"' in page
    assert "CRM leads through" in page and "Awaiting CRM import" not in page and "data-chart" not in page
    assert 'id="ads-campaign"' in detail and detail.count("data-chart") == 3 and 'class="selected"' in detail
    assert "Daily website clicks" in detail and "Cost per website click" in detail
    assert "Daily budget now" in detail and "Studio ads on this line" in detail
    assert f'href="/admin/ads?tab=campaigns&amp;line={line.id}&amp;days=7" aria-current="true"' in detail
    assert 'id="ads-campaign"' not in missing and "Results by ad campaign" in missing


def test_ad_campaigns_say_which_figures_are_still_to_come(db, settings):
    campaign = MediaCampaign(name="Pergolas", brief={})
    db.add(campaign)
    db.flush()
    register(db, LineInput(campaign_ids=[campaign.id], platform="linkedin", account="1", report_id="2",
                           budget_id="2", daily_cents=1500, currency="USD"), "admin")
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads", params={"tab": "campaigns"}).text
    assert "Awaiting the first provider report" in page and "Awaiting CRM import" in page
    assert "not imported yet" in page and "behind on 1 line" in page and "Pergolas" in page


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
    # Post performance belongs to Social Studio, not the Ads Optimizer.
    assert "<span>Social Studio</span>" in page and '<a href="/admin/analytics" aria-current=page>Post performance</a>' in page


def test_spark_and_chart_values():
    assert spark([5]) is None and spark([None, None]) is None
    line = spark([0, 10, None, 5, 5])
    assert line["line"].count("M") == 2 and line["area"].endswith("Z")
    assert chart_value(123456, "money") == "$1,235" and chart_value(1234, "money") == "$12.34"
    assert chart_value(0.0512, "percent") == "5.1%" and chart_value(None, "count") == "—"
