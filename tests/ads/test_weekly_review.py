"""The weekly review reads in words: names for IDs, short parts, and recommendations apart from the analysis."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from social.ads import review_view
from social.ads.demo import seed
from social.ads.models import AdDecision, AdLine, AdReport
from social.ads.optimization.review import ReviewInput, allocation_plan
from social.app import create_app
from social.db import now


def test_review_text_names_lines_and_reads_in_short_parts(db, settings):
    seed(db, settings, now().date())
    line = db.scalars(select(AdLine).order_by(AdLine.id)).first()
    name = review_view.names(db)[line.id]
    assert name.endswith(f"(reporting ID {line.report_id})") and line.id not in name
    text = (f"**Spend** on {line.id} held steady and its win_share rose. Leads came in. CPA fell. Clicks rose.\n\n"
            "- Keep `daily_cents` steady\n- Watch 0f0e0d0c-0b0a-4909-8807-060504030201")
    blocks = review_view.blocks(review_view.readable(text, review_view.names(db)))
    assert blocks == [
        {"kind": "p", "text": f"Spend on {name} held steady and its win share rose. Leads came in. CPA fell."},
        {"kind": "p", "text": "Clicks rose."},
        {"kind": "list", "items": ["Keep daily cents steady", "Watch #0f0e0d0c"]},
    ]
    # The agent sees each line's name, so it can write it instead of the ID.
    assert {a["line"] for a in allocation_plan(db, now().date())["actions"]} >= {name}


def test_the_review_keeps_its_recommendations_in_their_own_field():
    item = {"kind": "targeting", "action": "Give the Austin test line a core line.", "why": "Half the cost per lead."}
    assert ReviewInput(text="Leads held.", recommendations=[item]).recommendations[0].kind == "targeting"
    with pytest.raises(ValidationError):
        ReviewInput(text="Leads held.", recommendations=[item | {"kind": "budgets"}])


def test_weekly_budgets_tab_shows_recommendations_apart_from_the_analysis(db, settings):
    today = now().date()
    seed(db, settings, today)
    report = db.scalar(select(AdReport).order_by(AdReport.week.desc()))
    line = db.scalars(select(AdLine).order_by(AdLine.id)).first()
    decision = db.scalar(select(AdDecision).where(AdDecision.week == report.week))
    name = review_view.names(db)[line.id]
    report.narrative = f"Spend held steady on {line.id}. Leads rose.\n\n- One test is still running"
    report.data = report.data | {
        "reviewed_decisions": {decision.id: [decision.before, decision.after]},
        "allocation_review": (report.data.get("allocation_review") or {}) | {
            "review_mode": "agent",
            "recommendations": [{"kind": "targeting", "action": "Give the Austin test line a core line.",
                                 "why": f"It brought leads at half the cost of {line.id}.", "entity_id": line.id}],
            "watchlist": [{"entity_id": line.id, "reason": "CTR fell 30% in a week."}],
            "creative_briefs": [{"ad_set_id": line.budget_id, "brief": "Open on the canopy at dusk.",
                                 "based_on": "Two winning tests"}],
            "assumptions": ["CRM imports are complete through yesterday."],
        },
    }
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads", params={"tab": "budgets"}).text.replace("&amp;", "&")
    analysis = page.split('id="ads-review"')[1].split('id="ads-recommendations"')[0]
    recommendations = page.split('id="ads-recommendations"')[1].split('id="ads-review-record"')[0]
    record = page.split('id="ads-review-record"')[1]
    assert "<h3>Weekly analysis</h3>" in analysis and f"<p>Spend held steady on {name}. Leads rose.</p>" in analysis
    assert "<li>One test is still running</li>" in analysis and "Lines to watch" in analysis
    assert "CTR fell 30% in a week." in analysis and line.id not in analysis
    assert "Give the Austin test line a core line." not in analysis and "<pre>" not in analysis
    assert "Give the Austin test line a core line." in recommendations
    assert f"It brought leads at half the cost of {name}." in recommendations
    assert f"New creative direction for {name}" in recommendations and "Open on the canopy at dusk." in recommendations
    assert "daily budget for" in recommendations or "Pause" in recommendations
    assert "<pre>" not in recommendations and line.id not in recommendations
    assert "CRM imports are complete through yesterday." in record and "Full record (JSON" in record
