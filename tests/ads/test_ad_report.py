"""The Ad report, a general summary of the ad results for any dates, and website clicks as the measure of how
well the ads do."""

import json
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from social.ads import summary
from social.ads.data import LineInput, policy, register, replace_days
from social.ads.demo import seed, seed_ad_results
from social.ads.models import AdDay, AdLine, PlatformAd, PlatformAdDay
from social.ads.optimization import allocation
from social.ads.reporting import ad_results, insights
from social.app import create_app
from social.db import now

TODAY = date(2026, 12, 9)
YESTERDAY = date(2026, 12, 8)
LAST_28 = (date(2026, 11, 11), YESTERDAY, "28")


@pytest.fixture
def promoted(db, settings):
    today = now().date()
    seed(db, settings, today)
    seed_ad_results(db, settings, today)
    db.commit()
    return today


def specs(html):
    return [json.loads(m) for m in re.findall(r'<script type="application/json">(.*?)</script>', html, re.S)]


def test_report_dates_come_from_a_preset_or_chosen_days():
    assert summary.period_of({}, TODAY) == LAST_28
    assert summary.period_of({"days": "7"}, TODAY) == (date(2026, 12, 2), YESTERDAY, "7")
    assert summary.period_of({"days": "90"}, TODAY)[0] == date(2026, 9, 10)
    assert summary.period_of({"days": "month"}, TODAY) == (date(2026, 12, 1), YESTERDAY, "month")
    assert summary.period_of({"days": "last_month"}, TODAY) == (date(2026, 11, 1), date(2026, 11, 30), "last_month")
    # On the 1st, this month has no complete day yet, so the report covers last month.
    assert summary.period_of({"days": "month"}, date(2027, 1, 1)) == (date(2026, 12, 1), date(2026, 12, 31), "last_month")
    chosen = {"start": "2026-11-01", "end": "2026-11-15", "days": "7"}
    assert summary.period_of(chosen, TODAY) == (date(2026, 11, 1), date(2026, 11, 15), "")
    # A report ends by yesterday, the last complete day.
    assert summary.period_of({"start": "2026-12-01", "end": "2026-12-31"}, TODAY) == (date(2026, 12, 1), YESTERDAY, "")
    for unreadable in ({"start": "2026-11-15", "end": "2026-11-01"}, {"start": "soon", "end": "later"},
                       {"start": "2024-01-01", "end": "2026-11-30"}, {"start": "2026-12-09", "end": "2026-12-09"},
                       {"days": "13"}, None):
        assert summary.period_of(unreadable, TODAY) == LAST_28


def test_report_counts_the_ads_the_spend_and_the_website_clicks(db, promoted):
    state = policy(db)
    start, end, choice = summary.period_of({}, promoted)
    # One ad spent through the dates without anyone opening the website.
    idle = db.scalar(select(PlatformAd).where(PlatformAd.name.like("Retargeting test%")))
    for row in db.scalars(select(PlatformAdDay).where(PlatformAdDay.ad_id == idle.id)):
        row.website_clicks = 0
    db.flush()
    rp = summary.build(db, state, promoted, start, end, choice)
    assert (rp["days"], rp["choice"]) == (28, "28")
    # Spend in total and on each platform adds up the registered lines, as on the Overview.
    spend = db.scalar(select(func.sum(AdDay.spend)).where(AdDay.day.between(start, end)))
    assert rp["insights"]["current"]["spend"] == spend == insights.overview(db, state, promoted, 28)["current"]["spend"]
    by_network = dict(db.execute(select(AdLine.network, func.sum(AdDay.spend)).join(AdLine)
                                 .where(AdDay.day.between(start, end)).group_by(AdLine.network)).all())
    assert {p["network"]: p["spend"] for p in rp["platforms"]} == by_network
    # The ads that ran are every ad that delivered in the dates, as on Promotions.
    found = ad_results.report(db, state, promoted, 28, show_all=True)
    delivered = [r for g in found["content"] for r in g["ads"] if r["delivered"]]
    assert rp["ads"]["delivered"] == len(delivered) == sum(p["ads"] for p in rp["platforms"]) > 0
    assert rp["ads"]["running"] == found["totals"]["running"]
    assert rp["ads"]["content"] == len([g for g in found["content"] if any(r["delivered"] for r in g["ads"])])
    # The top ads have the most website clicks; the ads that spent without one are listed apart.
    clicks = [a["row"]["website_clicks"] for a in rp["top_ads"]]
    assert clicks == sorted(clicks, reverse=True) and all(clicks) and len(clicks) <= summary.SHOWN
    assert clicks[0] == max(r["website_clicks"] or 0 for r in delivered)
    assert [a["row"]["remote_id"] for a in rp["idle_ads"]] == [idle.remote_id] and rp["idle_count"] == 1
    assert rp["top_platform"]["website_clicks"] == max(p["website_clicks"] or 0 for p in rp["platforms"])
    # The daily charts split each day by platform and add up to the period's figures.
    charts = rp["insights"]["charts"]
    assert charts["spend"]["kind"] == charts["website_clicks"]["kind"] == "columns" and charts["spend"]["stacked"]
    assert len(charts["spend"]["labels"]) == 28 and charts["spend"]["labels"][-1] == end.isoformat()
    assert sum(v or 0 for s in charts["spend"]["series"] for v in s["values"]) == spend
    website = sum(v or 0 for s in charts["website_clicks"]["series"] for v in s["values"])
    assert website == rp["insights"]["current"]["website_clicks"] == sum(p["website_clicks"] or 0 for p in rp["platforms"])
    assert charts["cost_per_website_click"]["kind"] == "lines"


def test_report_for_chosen_dates_counts_only_those_days(db, promoted):
    state = policy(db)
    start, end = promoted - timedelta(days=10), promoted - timedelta(days=4)
    rp = summary.build(db, state, promoted, start, end)
    assert rp["days"] == 7 and rp["insights"]["charts"]["spend"]["labels"][0] == start.isoformat()
    assert rp["insights"]["current"]["spend"] == db.scalar(
        select(func.sum(AdDay.spend)).where(AdDay.day.between(start, end)))
    assert rp["insights"]["current"]["spend"] < summary.build(db, state, promoted, start, promoted - timedelta(days=1))[
        "insights"]["current"]["spend"]
    # Dates before any reporting give an empty report, not an error.
    empty = summary.build(db, state, promoted, date(2025, 1, 1), date(2025, 1, 31))
    assert empty["platforms"] == [] and empty["ads"]["delivered"] == 0 and empty["top_ads"] == []


def test_ad_report_page_shows_charts_and_tables_and_prints(db, settings, promoted):
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads", params={"tab": "report"}).text
        week = client.get("/admin/ads", params={"tab": "report", "days": "7"}).text
        chosen = client.get("/admin/ads", params={"tab": "report", "start": "2025-01-01", "end": "2025-01-31"}).text
        downloads = client.get("/admin/ads", params={"tab": "downloads"}).text
        script = client.get("/static/studio.js").text
    assert "<h1>Ad report</h1>" in page and re.search(r'tab=report" aria-current=page>Ad report', page)
    for part in ("Where the money went", "Spend by platform", "Daily spend by platform", "How the ads did",
                 "Website clicks by platform", "Cost per website click by platform", "Ads with the most website clicks",
                 "About these figures", "Ads that ran", "Print or save as PDF", "data-print", "Meta (Facebook + Instagram)",
                 "brought the most website clicks", "All platforms", "spending CSV"):
        assert part in page, part
    assert page.count("data-chart") == 3 and {c["kind"] for c in specs(page)} == {"columns", "lines"}
    assert 'href="/admin/ads?tab=report&amp;days=28" aria-current="true"' in page
    assert 'href="/admin/ads?tab=report&amp;days=7" aria-current="true"' in week
    assert ' style="' not in page + week + chosen  # The security policy forbids inline styles.
    assert "Ad results, Jan 1, 2025 to Jan 31, 2025" in chosen and 'aria-current="true"' not in chosen.split("report-dates")[0]
    assert "No advertising line reported spend in these dates." in chosen
    assert "window.print()" in script and "[data-print]" in script
    assert 'formaction="/admin/ads" name="tab" value="report"' in downloads


def test_campaign_table_separates_total_ad_clicks_from_website_clicks(db, settings):
    yesterday = now().date() - timedelta(days=1)
    for platform, account, remote, clicks, website in (
        ("reddit", "a2_a", "105", 57, None),
        ("chatgpt", "adacct_a", "cmpn_a", 1, None),
        ("linkedin", "123", "456", 44, 0),
    ):
        line = register(db, LineInput(campaign_ids=[], platform=platform, account=account, report_id=remote,
                                      budget_id=remote, daily_cents=1000, currency="USD"), "admin")
        db.flush()
        replace_days(db, line, yesterday, yesterday, [
            dict(day=yesterday, spend=1000, impressions=2000, clicks=clicks, conversions=0, website_clicks=website)
        ])
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads", params={"tab": "campaigns"}).text
    networks = page.split('id="ads-networks"', 1)[1].split("</section>", 1)[0]
    assert "Not reported<small>57 total ad clicks</small>" in networks
    assert "Not reported<small>1 total ad click</small>" in networks
    assert "44 total ad clicks" not in networks
    assert "of 44 clicks in all" in networks
    assert "Website tags measure visits and conversions separately" in networks


def test_line_alerts_watch_the_website_click_rate(db):
    day = date(2026, 12, 9)

    def line_with(n, before, after):
        line = register(db, LineInput(campaign_ids=[], platform="linkedin", account="1", report_id=str(n),
                                      budget_id=str(n), daily_cents=1000, currency="USD"), "admin")
        db.flush()
        rows = [dict(day=day - timedelta(days=14 - i), spend=1000, impressions=1000, conversions=0,
                     **(before if i < 7 else after)) for i in range(14)]
        replace_days(db, line, day - timedelta(days=14), day - timedelta(days=1), rows)
        db.flush()
        return line

    # Clicks of every kind held, but fewer of them opened the website.
    fewer = line_with(1, dict(clicks=40, website_clicks=20), dict(clicks=40, website_clicks=10))
    assert allocation.anomalies(db, fewer, day) == ["Website click rate fell by over 30%. Review replacement creative."]
    # Fewer clicks of every kind, but as many website clicks: the ads still bring people to the website.
    held = line_with(2, dict(clicks=40, website_clicks=20), dict(clicks=25, website_clicks=20))
    assert allocation.anomalies(db, held, day) == []
    # A platform that doesn't say which clicks opened the website is watched on all its clicks.
    unknown = line_with(3, dict(clicks=40), dict(clicks=20))
    assert allocation.anomalies(db, unknown, day) == ["Click-through rate fell by over 30%. Review replacement creative."]
