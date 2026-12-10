import csv
import io
import re
from datetime import timedelta
from decimal import Decimal
from html import unescape

from fastapi.testclient import TestClient
from sqlalchemy import select

from social.ads.data import policy
from social.ads.demo import seed
from social.ads.models import AdDay, AdLine
from social.ads.reporting import insights
from social.app import create_app
from social.db import now
from social.models import MediaCampaign

EXPORT = "/api/ads/reports/spending.csv"


def rows(response):
    return list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"), newline="")))


def test_overview_download_matches_its_selected_period_and_handles_csv_text(db, settings):
    today = now().date()
    seed(db, settings, today)
    line = db.scalars(select(AdLine)).first()
    name = '=Example, "Café"'
    db.get(MediaCampaign, line.campaign_ids[0]).name = name
    line.pool, line.active = "event", False
    day = today - timedelta(days=7)
    detail = db.get(AdDay, (line.id, day))
    detail.spend, detail.conversions = 123, 0.5
    db.commit()

    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=overview&days=7")
        link = re.search(r'href="([^"]+)">Download spending CSV</a>', page.text)
        response = client.get(unescape(link[1]))
        end = today - timedelta(days=1)
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
        assert response.headers["content-disposition"] == f'attachment; filename="tudelu-ad-spend_{day}_{end}.csv"'
        report = rows(response)
        assert len(report) == 28
        assert [report[0]["Date (UTC)"], report[-1]["Date (UTC)"]] == [day.isoformat(), end.isoformat()]
        spend = sum(Decimal(row["Spend (USD)"]) for row in report)
        assert spend * 100 == insights.overview(db, policy(db), today, 7)["current"]["spend"]
        row = next(r for r in report if r["Advertising line ID"] == line.id and r["Date (UTC)"] == day.isoformat())
        assert row["Studio campaigns"] == "'" + name
        assert (row["Budget pool"], row["Spend (USD)"], row["Platform conversions"]) == ("event", "1.23", "0.5")
        assert row["Provider reporting ID"] == line.report_id
        assert row["Impressions"] == str(detail.impressions) and row["Clicks"] == str(detail.clicks)


def test_reporting_download_handles_custom_empty_and_invalid_dates(db, settings):
    today = now().date()
    yesterday = today - timedelta(days=1)
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=downloads").text
        assert f'action="{EXPORT}"' in page and f'value="{today - timedelta(days=28)}"' in page
        report = client.get(EXPORT, params={"start": yesterday, "end": yesterday})
        assert report.status_code == 200 and "Spend (USD)" in report.text and rows(report) == []
        for start, end in ((today, yesterday), (yesterday, today), ("unknown", yesterday)):
            assert client.get(EXPORT, params={"start": start, "end": end}).status_code == 422


def test_spending_export_includes_only_reported_days_across_batches(db, settings):
    today = now().date()
    seed(db, settings, today)
    line = db.scalars(select(AdLine)).first()
    first = today - timedelta(days=650)
    for offset in range(501):
        db.add(AdDay(line_id=line.id, day=first + timedelta(days=offset), spend=offset,
                     impressions=0, clicks=0, conversions=0))
    db.commit()
    with TestClient(create_app(settings)) as client:
        report = rows(client.get(EXPORT, params={"start": first, "end": first + timedelta(days=501)}))
    assert len(report) == 501
    assert report[0]["Spend (USD)"] == "0.00" and report[-1]["Spend (USD)"] == "5.00"
    assert len({(r["Advertising line ID"], r["Date (UTC)"]) for r in report}) == len(report)
