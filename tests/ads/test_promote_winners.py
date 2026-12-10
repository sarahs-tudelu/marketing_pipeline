"""A winning experiment is promoted to core lines: a winning audience, location, placement or schedule keeps its test
line running as a core line, and a winning ad is added, placed and started on the platform's core lines for its
audience. Studio and the weekly review do it within the limits on their own budget increases."""

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from social.ads import limits, switches
from social.ads.data import LineInput, policy, register
from social.ads.models import AdCreative, AdExperiment, AdLine
from social.ads.optimization import autopilot, experiments, research, winners
from social.ads.promotions import creative
from social.app import create_app
from social.db import now
from social.facts import content_digest
from social.models import Post
from social.publishing.human_review import approve
from social.storage import load_assets
from tests.ads import test_experiment_ads as placing
from tests.ads import test_targeted_experiments as targeted

ads, writes, live_facts, live = placing.ads, placing.writes, placing.live_facts, placing.live


def won(db, row, days_ago=1):
    """The variant won, by the stop rule, with results through a day ago."""
    row.status = "winner"
    row.result = {"probability": 0.96, "metric": "website click rate (early indicator)", "arms": [],
                  "through": str(now().date() - timedelta(days=days_ago)), "balanced": True}
    db.commit()
    return row


def core(db, report, audience="homeowners", location="Chicago", daily_cents=1000):
    line = register(db, LineInput(platform="google", account="1234567890", report_id=report, budget_id=report,
                                  daily_cents=daily_cents, currency="USD", audience=audience, location=location),
                    "admin")
    db.commit()
    return line


def test_a_winning_location_keeps_its_test_line_running_as_a_core_line(db, settings, live_facts, writes):
    row, chicago, illinois, _ = placing.running(db, settings, live_facts)
    won(db, row)
    with TestClient(create_app(settings), base_url="https://testserver") as web:
        page = web.get("/admin/ads?tab=experiments").text
        assert "Promote it so its test line runs as a core line" in page
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        web.post("/forms/ads/promote_experiment", data={"csrf": csrf, "id": row.id})
        page = web.get("/admin/ads?tab=experiments").text
    assert "<b>Promoted to core lines</b>" in page and "Line 72 is now a core line" in page
    db.expire_all()
    today = now().date()
    assert (db.get(AdLine, illinois.id).pool, db.get(AdLine, chicago.id).pool) == ("core", "test")
    # The daily limits stop the losing arm's line, and leave the winning line running.
    assert limits.stop_reason(db, db.get(AdLine, illinois.id), today) == ""
    assert limits.stop_reason(db, db.get(AdLine, chicago.id), today) == "The matched experiment has ended."
    row = db.get(AdExperiment, row.id)
    assert row.arms["promoted"]["line"] == illinois.id
    row.status = "retired"  # When the control wins, core lines already run what it tested.
    db.commit()
    with pytest.raises(ValueError, match="Only an experiment whose variant won"):
        winners.promote(db, settings, None, row, "admin", today)


def test_a_line_is_promoted_only_with_room_in_the_core_budget_and_a_reach_of_its_own(db, settings, live_facts, writes):
    row, _, illinois, _ = placing.running(db, settings, live_facts)
    won(db, row)
    today = now().date()
    same = core(db, "73", location="Illinois")
    with pytest.raises(ValueError, match="Core line 73 already reaches the same people the same way"):
        winners.promote(db, settings, None, row, "admin", today, person=True)
    same.location = "Indiana"
    policy(db).monthly_cents = 50_000
    db.commit()
    with pytest.raises(ValueError, match=r"The core budget has no room for this line's \$25.00 a day"):
        winners.promote(db, settings, None, row, "admin", today, person=True)
    state = policy(db)
    state.monthly_cents, state.approval_cents = 1_000_000, 0
    db.commit()
    with pytest.raises(ValueError, match="more than Studio adds without a person's approval"):
        winners.promote(db, settings, None, row, "automation", today)
    assert winners.promote(db, settings, None, row, "admin", today, person=True)["line"] == illinois.id


def test_studio_promotes_a_recent_winner_itself_and_says_when_its_line_must_be_turned_on(
        db, settings, live_facts, writes):
    row, _, illinois, _ = placing.running(db, settings, live_facts)
    won(db, row, days_ago=40)
    policy(db).approval_cents = 100_000
    illinois.active = False  # The daily limits paused it when the experiment ended.
    db.commit()
    today = now().date()
    assert autopilot.advance(db, settings, None, today, force=True) == []  # Older results wait for a person.
    won(db, row)
    settings.ads_writes_enabled = False
    assert autopilot.advance(db, settings, None, today, force=True) == ["promote " + row.id]
    promoted = db.get(AdExperiment, row.id).arms["promoted"]
    assert promoted["by"] == "automation" and db.get(AdLine, illinois.id).pool == "core"
    assert promoted["note"].startswith("The line is off: Ad writes are off in this Studio")
    switches.change(db, "agent_promote", False, "admin")
    db.commit()
    assert "promote_experiment" not in {t["name"] for t in research.offered_tools(db)}
    with pytest.raises(ValueError, match="An administrator has turned this off"):
        research.dispatch(db, settings, "promote_experiment", {"id": row.id}, today)


def test_a_winning_ad_is_placed_and_started_on_the_core_lines_for_its_audience(db, settings, live_facts, live):
    post = live_facts
    plain = targeted.add_line(db, "google", "1234567890", "71")
    technical = targeted.add_line(db, "google", "1234567890", "72")
    row = targeted.propose(db, post, platform="google", tag="tone", value="technical", location="Chicago",
                           audience="homeowners")
    experiments.request_variants(db, settings, row)
    variant = db.get(Post, row.arms["variant"])
    approve(db, settings, variant, "admin", content_digest(variant, load_assets(db, variant.asset_ids)))
    experiments.bind(db, row, plain.id, technical.id, "admin")
    homes, firms = core(db, "73"), core(db, "74", audience="trade")
    with pytest.raises(ValueError, match="Complete the ad-only creative checks first"):
        creative.propose(db, homes, variant, "admin")  # Until it wins, an arm's ad stays on test lines.
    db.rollback()
    won(db, row)
    today = now().date()
    promoted = winners.promote(db, settings, None, row, "weekly-agent", today)
    assert list(promoted["creatives"]) == [homes.id] and list(promoted["skipped"]) == [firms.id]
    assert "74: This ad is written for homeowners" in promoted["skipped"][firms.id]
    added = db.get(AdCreative, promoted["creatives"][homes.id])
    assert (added.status, added.evidence["promoted_from"]) == ("pending", row.id)
    assert next(t for t in research.performance(db, today)["experiments"] if t["id"] == row.id)["promoted"]
    live()
    google = placing.Accounts()
    with google.client() as client:
        assert autopilot.advance(db, settings, client, today, force=True) == [f"promote_ad {row.id} {homes.id}"]
        assert autopilot.advance(db, settings, client, today, force=True) == []
    # A core line runs its ads at once, so the winning ad is created running, once.
    assert len(google.created) == 1 and not google.started
    made = google.created[0]["mutateOperations"][-1]["adGroupAdOperation"]["create"]
    assert made["status"] == "ENABLED" and made["adGroup"].endswith("/adGroups/32")
    assert db.get(AdCreative, added.id).status == "active"
