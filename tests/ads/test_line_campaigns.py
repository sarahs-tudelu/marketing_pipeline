import json
import re
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from social.ads.data import LineInput, register, set_line_campaigns
from social.ads.models import AdAudit, AdLine, PostPromotion
from social.ads.promotions import creative
from social.app import create_app
from social.db import make_engine, sessions
from social.facts import load_facts
from social.models import MediaCampaign, MediaJob, Post
from social.publishing.pipeline import bootstrap


@pytest.fixture
def campaigns(db):
    rows = [MediaCampaign(name=name, brief={}) for name in ("Pergolas", "Canopies", "Partitions")]
    db.add_all(rows)
    db.flush()
    return rows


def test_a_line_runs_the_campaigns_it_lists(db, post, campaigns):
    pergolas, canopies, partitions = campaigns
    spec = LineInput(campaign_ids=[pergolas.id, canopies.id, pergolas.id], platform="linkedin", account="1",
                     report_id="2", budget_id="2", daily_cents=100, currency="USD")
    line = register(db, spec, "admin")
    assert line.campaign_ids == [pergolas.id, canopies.id]
    for name, runs in (("Pergolas", True), ("Canopies", True), ("Partitions", False)):
        post.campaign = name
        assert creative.carries(db, line, post) is runs
    with pytest.raises(ValueError, match="doesn't run the post's Studio campaign"):
        creative.propose(db, line, post, "admin")

    # A post made by a campaign run belongs to that campaign, whatever its label says.
    db.add(MediaJob(campaign_id=partitions.id, batch_key="partitions-run", platform="linkedin", brief={},
                    post_id=post.id))
    post.campaign = "Pergolas"
    db.flush()
    assert not creative.carries(db, line, post)

    set_line_campaigns(db, line.id, [], "admin")
    assert line.campaign_ids == [] and creative.carries(db, line, post)
    assert db.scalar(select(AdAudit.details).where(AdAudit.action == "line_campaigns")) == {
        "campaigns": ["All Studio campaigns"]
    }
    with pytest.raises(ValueError, match="Select Studio campaigns from the list"):
        set_line_campaigns(db, line.id, ["not-a-campaign"], "admin")


def test_register_and_change_line_campaigns_from_reporting(db, settings, campaigns):
    pergolas, canopies, _ = campaigns
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=reporting").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        assert '<legend>Studio campaigns this line runs</legend>' in page
        assert 'name="all_campaigns" value="1" checked' in page  # A new line runs everything by default.
        form = {"csrf": csrf, "tab": "reporting", "platform": "facebook", "account": "111", "report_id": "222",
                "budget_id": "222", "usd_daily_cents": "35", "pool": "core", "currency": "USD"}

        refused = client.post("/forms/ads/line", data=form).text
        assert "Choose the Studio campaigns this line runs" in refused
        assert not db.scalar(select(AdLine))

        page = client.post("/forms/ads/line", data=form | {"campaign_ids": [pergolas.id, canopies.id]}).text
        line = db.scalar(select(AdLine))
        assert line.campaign_ids == [pergolas.id, canopies.id]
        assert "<td>Pergolas, Canopies</td>" in page

        # All wins over individual ticks, and the line keeps its registration.
        page = client.post("/forms/ads/line_campaigns", data={
            "csrf": csrf, "tab": "reporting", "id": line.id, "all_campaigns": "1", "campaign_ids": pergolas.id,
        }).text
        db.expire_all()
        assert db.get(AdLine, line.id).campaign_ids == [] and "<td>All Studio campaigns</td>" in page
        assert "Line campaigns changed" in client.get("/admin/ads?tab=activity").text


@pytest.mark.parametrize(("platform", "account"), [
    ("google", "1234567890"),
    ("youtube", "\u200e123\u2011456\u20117890\u00a0"),
])
def test_google_customer_id_in_reporting_form(db, settings, platform, account):
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=reporting").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        form = {"csrf": csrf, "tab": "reporting", "platform": platform, "report_id": "42", "budget_id": "42",
                "usd_daily_cents": "10", "currency": "USD", "all_campaigns": "1"}
        page = client.post("/forms/ads/line", data=form | {"account": account}).text
        assert "Registered line " in page
        assert db.scalar(select(AdLine.account)) == "1234567890"

        page = client.post("/forms/ads/line", data=form | {"account": "user@example.com"}).text
        assert "10-digit Google Ads customer ID" in page
        assert "should match pattern" not in page

        page = client.post("/forms/ads/line", data=form | {"account": "123-456-789"}).text
        assert "The field contains 9 digits." in page


def test_migration_keeps_each_line_campaign_and_opens_promotion_destinations(settings):
    cfg = Config("alembic.ini")
    engine = make_engine(settings.database_dsn)
    try:
        with patch("social.config.Settings", return_value=settings):
            command.upgrade(cfg, "8b21d74ca90e")
            with engine.begin() as conn:
                with sessions(conn)() as db:
                    bootstrap(db)
                    campaign = MediaCampaign(name="Pergolas", brief={})
                    db.add(campaign)
                    db.flush()
                    campaign_id = campaign.id
                    for key, provider_id in (("plain", "222"), ("promoted", "333")):
                        conn.execute(text(
                            "INSERT INTO ad_lines (id,campaign_id,platform,network,account,budget_id,report_id,"
                            "daily_cents,active,pool,location) VALUES (:id,:campaign,'facebook','meta','111',"
                            ":provider,:provider,1200,true,'core','')"
                        ), {"id": key, "campaign": campaign_id, "provider": provider_id})
                    conn.execute(text(
                        "INSERT INTO ad_promotion_rules (platform,line_id,daily_cents,selection,caption_mode,copy_brief,"
                        "enabled,revision,since) VALUES ('facebook','promoted',1200,'published','original','',true,1,"
                        "'2026-01-01 00:00:00')"
                    ))
                    source = Post(platform="facebook", campaign="Pergolas", asset_ids=[],
                                  facts_id=load_facts(db, settings.facts_path).id)
                    db.add(source)
                    db.flush()
                    db.add(PostPromotion(id="previous-job", source_id=source.id, platform="facebook",
                                         source_digest="original", line_id="promoted", revision=1, variant="original",
                                         status="launched"))
                    db.commit()
            command.upgrade(cfg, "head")
            command.check(cfg)
            with engine.connect() as conn:
                saved = {key: json.loads(ids) for key, ids in conn.execute(text("SELECT id, campaign_ids FROM ad_lines"))}
                assert saved == {"plain": [campaign_id], "promoted": []}
                indexes = conn.scalars(text("SELECT sql FROM sqlite_master WHERE name LIKE 'uq_ad_lines_current_%'"))
                assert [("deleted_at IS NULL" in sql) for sql in indexes] == [True, True]
                assert conn.execute(text("SELECT id, platform, status FROM ad_post_promotions")).one() == (
                    "previous-job", "facebook", "launched")
                assert not conn.exec_driver_sql("PRAGMA foreign_key_check").all()
            command.downgrade(cfg, "8b21d74ca90e")
            with engine.connect() as conn:
                assert set(conn.scalars(text("SELECT campaign_id FROM ad_lines"))) == {campaign_id}
            command.upgrade(cfg, "head")
    finally:
        engine.dispose()
