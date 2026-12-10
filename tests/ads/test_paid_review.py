"""The paid-use review: it doesn't ask the AI reviewers twice in a row, and a hold says why in words."""

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from social.ads.data import LineInput, register
from social.ads.promotions import creative
from social.app import create_app
from social.facts import content_digest
from social.models import CheckResult
from social.publishing import gate
from social.publishing.gate import run_gate
from social.publishing.human_review import approve
from social.publishing.pipeline import generate
from social.storage import load_assets
from social.studio.recovery import check_details


def approved_ad(db, settings, post):
    ad = creative.from_studio_post(db, post, "tester", "google", settings=settings)
    generate(db, settings, ad)
    run_gate(db, settings, ad)
    approve(db, settings, ad, "tester", content_digest(ad, load_assets(db, ad.asset_ids)))
    assert ad.status == "approved"
    line = register(db, LineInput(platform="google", account="1234567890", report_id="123", budget_id="123",
                                  daily_cents=1200, currency="USD"), "tester")
    row = creative.propose(db, line, ad, "tester")
    db.commit()
    return ad, row


def age(db, ad, hours):
    for check in db.scalars(select(CheckResult).where(CheckResult.post_id == ad.id)):
        check.created_at -= timedelta(hours=hours)
    db.commit()


def test_paid_review_uses_the_checks_studio_just_ran_on_the_same_ad(db, settings, post, monkeypatch):
    ad, row = approved_ad(db, settings, post)

    def asked_again(*args, **kwargs):
        raise AssertionError("The paid review asked the reviewers again.")

    monkeypatch.setattr(creative, "evaluate", asked_again)
    creative.review(db, settings, row, "tester")
    assert row.status == "reviewed" and row.evidence["checks_reused"] and row.evidence["reasons"] == []
    # Checks older than an hour are run again, and so are checks on content that changed since.
    age(db, ad, 2)
    runs = []
    monkeypatch.setattr(creative, "evaluate", lambda *args, **kwargs: runs.append(1) or gate.evaluate(*args, **kwargs))
    creative.review(db, settings, row, "tester")
    assert runs and row.status == "reviewed" and not row.evidence["checks_reused"]


def test_a_paid_review_hold_says_why_in_words_where_people_look(db, settings, post, monkeypatch):
    ad, row = approved_ad(db, settings, post)
    age(db, ad, 2)
    # The reviewer found nothing wrong but didn't confirm every paragraph's citations.
    unconfirmed = CheckResult(post_id=ad.id, run_id="paid", name="model_review", passed=False, details={
        "score": 0.95, "reasons": ["Paragraph 1 matches its facts."], "unsupported_claims": [],
        "part_checks": [], "complete_citation_review": False})
    monkeypatch.setattr(creative, "evaluate", lambda *args, **kwargs: ([unconfirmed], load_assets(db, ad.asset_ids)))
    monkeypatch.setattr(creative, "paid_checks", lambda *args: ["business_audio_license"])
    creative.review(db, settings, row, "tester")
    assert row.status == "held" and row.evidence["failed"] == ["model_review", "business_audio_license"]
    message = creative.held_message(row)
    assert message.startswith("The paid-use review held this ad. The caption reviewer couldn't confirm every "
                              "paragraph against its cited facts. It didn't return a verdict with matching "
                              "citations for every paragraph. Rechecking asks it again.")
    assert "found a claim" not in message and "Paragraph 1 matches its facts." not in message
    assert "The soundtrack isn't licensed for business use in ads." in message
    assert "model_review" not in message and "business_audio_license" not in message
    with TestClient(create_app(settings)) as client:
        page = client.get(f"/posts/{ad.id}").text
        assert "Why the paid review held this ad" in page and "licensed for business use in ads" in page
        assert "Google Ads · reporting ID 123" in page and "Ad drafts" in page
        assert "licensed for business use in ads" in client.get("/admin/ads?tab=creative").text
    # A review saved before reasons were kept still reads in words.
    row.evidence = {k: v for k, v in row.evidence.items() if k != "reasons"} | {"failed": ["paid_media_rights"]}
    assert creative.held_message(row) == (
        "The paid-use review held this ad. A photo or video was removed, is marked not public, or its rights "
        "have expired.")


def test_held_check_details_lead_with_what_the_caption_reviewer_objected_to():
    check = CheckResult(name="model_review", passed=False, details={
        "score": 0.6, "reasons": ["The hook is lovely."], "unsupported_claims": ["Fully waterproof"],
        "part_checks": [{"part_index": 1, "supported": False, "reasons": ["No fact says it is waterproof."]}],
        "complete_citation_review": False})
    assert check_details(check) == ["Unsupported: Fully waterproof", "Paragraph 2: No fact says it is waterproof."]
    paid = CheckResult(name="paid_media", passed=False, details={"errors": ["paid_media_rights"]})
    assert check_details(paid) == ["A photo or video was removed, is marked not public, or its rights have expired."]
