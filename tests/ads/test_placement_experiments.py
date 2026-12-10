"""Placement and days-and-hours experiments: two test lines that reach the same people in the same places and
differ only in where on the platform, or when, their ads show, compared as each platform reports its line."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from social.ads.models import AdExperiment
from social.ads.optimization import experiments
from social.app import create_app
from social.db import now
from tests.ads import test_ad_audiences as audiences

lines = audiences.lines  # The fixture that registers LinkedIn test lines with audience and location labels
arms, propose = audiences.arms, audiences.propose


def reads(line, places=("Chicago",), who=("Homeowners",), shows=(), runs=()):
    """The line as its platform last reported it."""
    line.targeting = {"summary": "", "places": list(places), "who": list(who), "placements": list(shows),
                      "schedule": list(runs), "notes": [], "read_at": now().isoformat(timespec="seconds")}
    return line


def test_a_placement_test_runs_one_ad_on_two_lines_that_differ_only_in_where_it_shows(db, settings, post, lines):
    feed = reads(lines("homeowners", "Chicago"), shows=["LinkedIn"])
    network = reads(lines("homeowners", "Chicago"), shows=["LinkedIn and the LinkedIn Audience Network"])
    row = propose(db, post, "placement", "Audience Network", audience="homeowners", location="Chicago")
    assert experiments.tested(row) == "placement" and experiments.targeting_test(row)
    assert (row.control["placement"], row.variant["placement"]) == ("", "Audience Network")
    control, variant = arms(db, settings, row)
    # Where the ad shows is the only difference, so both lines run the same ad, without the placement in it.
    assert control.id == variant.id and "placement" not in control.style_tags
    for other, why in (
        (lines("homeowners", "Chicago"), "hasn't read the variant arm's test line from its ad platform yet"),
        (reads(lines("homeowners", "Chicago"), shows=["LinkedIn"]), "don't differ in where their ads show"),
        (reads(lines("homeowners", "Chicago"), places=["Dallas"], shows=["LinkedIn and the LinkedIn Audience Network"]),
         "same people in the same places and differ only in where their ads show"),
        (reads(lines("homeowners", "Chicago"), shows=["LinkedIn and the LinkedIn Audience Network"],
               runs=["Runs Mon–Fri 09:00–17:00"]), "differ only in where their ads show"),
        (reads(lines("trade", "Chicago"), shows=["LinkedIn and the LinkedIn Audience Network"]),
         "must target homeowners"),
    ):
        with pytest.raises(ValueError, match=why):
            experiments.bind(db, row, feed.id, other.id, "admin")
    experiments.bind(db, row, feed.id, network.id, "admin")
    # The experiment records what each line's platform reported when the split started.
    assert row.status == "running"
    assert (row.control["placement"], row.variant["placement"]) == (
        "LinkedIn", "LinkedIn and the LinkedIn Audience Network")
    row.status = "winner"
    with pytest.raises(ValueError, match="targeting result"):
        experiments.propose_playbook(db, row)


def test_a_schedule_test_compares_two_lines_days_and_hours_not_their_dates(db, settings, post, lines):
    always = reads(lines("homeowners", "Chicago"), runs=["Until 2027-01-31"])
    weekdays = reads(lines("homeowners", "Chicago"), runs=["From 2026-12-14", "Runs Mon–Fri 09:00–17:00 (Chicago)"])
    also_always = reads(lines("homeowners", "Chicago"), runs=["Until 2027-02-28"])
    planned = {"audience": "homeowners", "location": "Chicago", "control_line": always.id}
    with pytest.raises(ValueError, match="don't differ in the days and hours they run"):
        propose(db, post, "schedule", "Office hours", **planned, variant_line=also_always.id)
    row = propose(db, post, "schedule", "Office hours", **planned, variant_line=weekdays.id)
    assert experiments.tested(row) == "schedule" and experiments.targeting_test(row)
    assert (row.control["schedule"], row.variant["schedule"]) == (
        "Every day, all hours", "Runs Mon–Fri 09:00–17:00 (Chicago)")
    arms(db, settings, row)
    experiments.bind(db, row, always.id, weekdays.id, "admin")
    assert row.status == "running"
    # Hours that lost with an audience rest for 90 days.
    row.status = "retired"
    with pytest.raises(ValueError, match="This schedule is retired"):
        propose(db, post, "schedule", "Office hours again", **planned, variant_line=weekdays.id)


def test_a_placement_test_is_proposed_from_the_experiments_page_and_shows_what_each_line_reports(
        db, settings, post, lines):
    feed = reads(lines("homeowners", "Chicago"), shows=["LinkedIn"])
    network = reads(lines("homeowners", "Chicago"), shows=["LinkedIn and the LinkedIn Audience Network"])
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=experiments").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        for wanted in ("Who sees the ad, where and when", 'value="placement">Placement', 'value="schedule">Days and hours',
                       "Placement or days and hours."):
            assert wanted in page
        page = client.post("/forms/ads/experiment", data={
            "csrf": csrf, "tab": "experiments", "source_id": post.id, "tag": "placement", "value": "Audience Network",
            "hypothesis": "The Audience Network brings in inquiries more cheaply.", "usd_cap_cents": "140",
            "audience": "homeowners", "location": "Chicago"}).text
        # Until the split starts, the control is whatever its line reports then.
        assert "placement: the control line&#39;s → <b>Audience Network</b>" in page
        assert "Targeting test: the lines differ, both run one ad" in page
    row = db.scalar(select(AdExperiment))
    arms(db, settings, row)
    experiments.bind(db, row, feed.id, network.id, "admin")
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=experiments").text
    assert "placement: LinkedIn → <b>LinkedIn and the LinkedIn Audience Network</b>" in page
