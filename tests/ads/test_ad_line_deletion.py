from datetime import timedelta
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from social.ads import jobs
from social.ads.data import LineInput, delete_line, policy, register, replace_days
from social.ads.models import AdAudit, AdCreative, AdDay, AdDecision, PostPromotion, PromotionRule
from social.ads.optimization.allocation import fresh, monday
from social.app import create_app
from social.db import make_engine, now, sessions
from social.models import MediaCampaign
from social.publishing.pipeline import bootstrap


def test_delete_from_reporting_stops_studio_work_and_preserves_history(db, settings, post, monkeypatch):
    campaign = MediaCampaign(name="Showroom", brief={})
    db.add(campaign)
    db.flush()
    spec = LineInput(campaign_ids=[campaign.id], platform="facebook", account="111", budget_id="222",
                     report_id="222", daily_cents=1200, currency="USD")
    line = register(db, spec, "admin")
    other = register(db, spec.model_copy(update={"report_id": "333", "budget_id": "333"}), "admin")
    line.pending_report = {"id": "old-report"}
    today = now().date()
    day = today - timedelta(days=2)
    first = min(today.replace(day=1), today - timedelta(days=35))
    replace_days(db, line, first, day, [dict(day=day, spend=1234, impressions=8, clicks=2, conversions=0)])
    rules = [PromotionRule(platform=p, line_id=line.id, daily_cents=1200, selection="all",
                           caption_mode="compare", copy_brief="", enabled=True, revision=1, since=now())
             for p in ("facebook", "instagram")]
    db.add_all(rules)
    db.flush()
    creative = AdCreative(post_id=post.id, line_id=line.id, status="active", remote_id="123", evidence={})
    job = PostPromotion(platform="facebook", source_id=post.id, source_digest="v", variant="optimized",
                        revision=1, line_id=line.id)
    decision = AdDecision(line_id=line.id, week=monday(today), before=1200, after=1000, reason={}, status="approved")
    db.add_all([creative, job, decision])
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=reporting")
        assert 'action="/forms/ads/delete_line"' in page.text and line.id in page.text
        fields = dict(id=line.id, tab="reporting")
        assert client.post("/forms/ads/delete_line", data=fields).status_code == 403
        fields["csrf"] = client.get("/api/session").json()["csrf"]
        page = client.post("/forms/ads/delete_line", data=fields)
        # A form from before Advertising lines had its own tab returns there.
        assert page.status_code == 200 and page.url.params["tab"] == "lines"
        assert "Advertising line deleted from Studio." in page.text and line.id not in page.text
        assert other.id in page.text
        assert all(line.id not in client.get(f"/admin/ads?tab={tab}").text for tab in ("creative", "automatic", "pending"))
        csv = client.get("/api/ads/reports/spending.csv", params={"start": str(day), "end": str(day)})
        assert line.id in csv.text and "12.34" in csv.text
        client.post("/forms/ads/delete_line", data=fields)
    db.expire_all()
    assert line.deleted_at and not line.active and not line.pending_report
    assert all(not r.enabled and r.revision == 2 for r in rules)
    assert job.status == "cancelled" and decision.status == "declined" and creative.status == "active"
    assert db.scalar(select(func.count()).select_from(AdAudit).where(AdAudit.action == "delete_line")) == 1
    replacement = register(db, spec, "admin")
    db.commit()
    assert replacement.id != line.id and replacement.active
    with pytest.raises(ValueError, match="already registered"):
        register(db, spec, "admin")
    db.rollback()

    calls = []

    class FakeAPI:
        def report(self, start, end):
            calls.append((start, end))
            return []

    monkeypatch.setattr(jobs, "AdsAPI", lambda *args: FakeAPI())
    jobs.sync_line(db, settings, line, None, today)
    assert not calls
    jobs.sync_line(db, settings, replacement, None, today)
    assert calls == [(today - timedelta(days=1), today - timedelta(days=1))]
    state = policy(db)
    state.crm_through = today - timedelta(days=1)
    assert fresh(db, [replacement], state, today)
    replace_days(db, replacement, day, state.crm_through, [])
    assert db.get(AdDay, (line.id, day)).spend == 1234 and db.get(AdDay, (replacement.id, day)) is None
    delete_line(db, line.id, "admin")
    assert replacement.deleted_at is None


def test_running_report_cannot_reactivate_deleted_youtube_line(db, settings, monkeypatch):
    campaign = MediaCampaign(name="Video", brief={})
    db.add(campaign)
    db.flush()
    spec = LineInput(campaign_ids=[campaign.id], platform="youtube", account="1234567890", budget_id="222",
                     report_id="222", daily_cents=1200, currency="USD")
    line = register(db, spec, "admin")
    today = now().date()
    db.commit()

    class FakeAPI:
        def report(self, start, end):
            return []

        def budget(self, registered_line):
            with sessions(db.get_bind())() as studio:
                delete_line(studio, registered_line.id, "admin")
                studio.commit()
            return 1200

    monkeypatch.setattr(jobs, "AdsAPI", lambda *args: FakeAPI())
    jobs.sync_line(db, settings, line, None, today)
    db.refresh(line)
    assert line.deleted_at and not line.active and line.through is None
    assert not db.scalar(select(AdDay.day).where(AdDay.line_id == line.id))


def test_migrate_populated_line_and_its_metrics(settings):
    cfg = Config("alembic.ini")
    engine = make_engine(settings.database_dsn)
    try:
        with patch("social.config.Settings", return_value=settings):
            command.upgrade(cfg, "7f6b0924a315")
            with engine.begin() as conn:
                # Build a pre-upgrade parent and child using the historical schema.
                with sessions(conn)() as db:
                    bootstrap(db)
                    c = MediaCampaign(name="Existing", brief={})
                    db.add(c)
                    db.flush()
                    conn.execute(text("INSERT INTO ad_lines (id,campaign_id,platform,network,account,budget_id,report_id,"
                                      "daily_cents,active,pool,location) VALUES ('old',:campaign,'facebook','meta',"
                                      "'111','222','222',1200,true,'core','')"), {"campaign": c.id})
                    conn.execute(text("INSERT INTO ad_days (line_id,day,spend,impressions,clicks,conversions,saves,shares)"
                                      " VALUES ('old','2026-01-01',500,1,1,0,0,0)"))
                    db.commit()
            command.upgrade(cfg, "head")
            command.check(cfg)
            with engine.connect() as conn:
                assert conn.execute(text("SELECT deleted_at, spend FROM ad_lines JOIN ad_days ON line_id=id")).one() == (None, 500)
                assert not conn.exec_driver_sql("PRAGMA foreign_key_check").all()
            command.downgrade(cfg, "7f6b0924a315")
            with engine.connect() as conn:
                assert conn.scalar(text("SELECT spend FROM ad_days WHERE line_id='old'")) == 500
            command.upgrade(cfg, "head")
    finally:
        engine.dispose()
