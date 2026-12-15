from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from social.app import create_app
from social.db import now, uid
from social.facts import content_digest
from social.models import CheckResult, MediaJob, Post, RequestRecord, Transition
from social.providers import Providers, Review, VisionReview
from social.publishing import editorial
from social.publishing.gate import evaluate, run_gate
from social.publishing.human_review import approve, stop
from social.publishing.pipeline import draft, generate, publish_due
from social.publishing.post_actions import apply_action
from social.publishing.scheduler import schedule


def warning(self, context):
    return Review(score=0.15, reasons=["Check phrasing"])


def checks(db, post, name):
    return db.scalars(select(CheckResult).where(
        CheckResult.post_id == post.id, CheckResult.name == name,
    ).order_by(CheckResult.id)).all()


def test_held_post_accepts_findings_through_delivery_and_retains_history(db, settings, post, assets, monkeypatch):
    monkeypatch.setattr(Providers, "review", warning)
    run_gate(db, settings, post)
    assert post.status == "held"
    with TestClient(create_app(settings)) as client:
        path = f"/forms/posts/{post.id}/approve_anyway"
        page = client.get(f"/posts/{post.id}")
        assert path in page.text and ">Approve anyway</button>" in page.text
        assert client.post(path).status_code == 403
        fields = {"csrf": page.context["csrf"], "reviewed_digest": page.context["reviewed_digest"],
                  "note": "  Checked  against the drawing. "}
        assert client.post(path, data=fields | {"reviewed_digest": "stale"}).status_code == 400
        result = client.post(path, data=fields)
        assert result.status_code == 200 and "ACCEPTED" in result.text
        assert "Checked against the drawing." in result.text and path not in result.text
        assert client.post(path, data=fields).status_code == 400
    db.refresh(post)
    assert post.status == "scheduled" and post.human_review_required
    assert post.human_approved_digest == post.approved_digest == content_digest(post, assets)
    [approval] = checks(db, post, "editorial_approval")
    assert approval.details["accepted"] == ["model_review"]
    assert approval.details["note"] == "Checked against the drawing."
    decision = db.get(Transition, approval.details["approval_id"])
    assert decision.actor == approval.details["by"] and decision.to_status == "approved"
    publish_due(db, settings, at=post.scheduled_at)
    assert post.status == "published" and post.dry_run
    original, reviewed, delivery = checks(db, post, "model_review")
    assert not original.passed and "admin_approval" not in original.details
    for c in (reviewed, delivery):
        assert c.passed and not c.details["automated_passed"] and c.details["score"] == 0.15
        assert c.details["admin_approval"]["approval_id"] == decision.id


def test_accept_all_five_editorial_checks_on_one_version(db, settings, post, assets, monkeypatch):
    assets[0].tags = assets[0].tags | {"repair_routes": ["test"]}
    other = draft(db, "instagram", "Related", post.asset_ids, post.facts_id)
    other.caption = post.caption
    db.commit()
    monkeypatch.setattr(Providers, "review", warning)
    monkeypatch.setattr(Providers, "vision", lambda *args: VisionReview(
        passed=False, reasons=["Unclear lettering"], garbled_text=True,
        misused_logos=False, unexpected_people=False,
    ))
    monkeypatch.setattr("social.publishing.gate.review_audio", lambda *args: (False, {"uncertain_tracks": [1]}))
    monkeypatch.setattr("social.publishing.gate.video_rule_errors", lambda assets: ["Missing logo"])
    approve(db, settings, post, "admin", content_digest(post, assets), anyway=True)
    assert post.status == "approved"
    [decision] = checks(db, post, "editorial_approval")
    assert set(decision.details["accepted"]) == editorial.EDITORIAL
    assert not checks(db, other, "editorial_approval")
    schedule(db, settings, post)
    publish_due(db, settings, at=post.scheduled_at)
    assert post.status == "published" and post.dry_run


@pytest.mark.parametrize("state", ["draft", "generated", "held", "awaiting_review"])
def test_finished_posts_offer_the_action_in_each_review_state(db, settings, post, state):
    post.status = state
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get(f"/posts/{post.id}?source=posts")
        assert "/approve_anyway?source=posts" in page.text
        reply = client.post(f"/api/posts/{post.id}/approve_anyway",
                            headers={"x-csrf-token": page.context["csrf"]},
                            params={"reviewed_digest": page.context["reviewed_digest"]})
        assert reply.json()["status"] == "scheduled"


@pytest.mark.parametrize("problem", ["rights", "disclosure", "grounding", "provider"])
def test_required_checks_still_hold(db, settings, post, assets, problem, monkeypatch):
    monkeypatch.setattr(Providers, "review", warning)
    if problem == "rights":
        assets[0].rights_expire_at = now() - timedelta(minutes=1)
    elif problem == "disclosure":
        post.ai_disclosure = True
    elif problem == "grounding":
        post.caption += " Unreviewed text"
    else:
        def offline(*args):
            raise TimeoutError
        monkeypatch.setattr(Providers, "review", offline)
    db.commit()
    apply_action(db, settings, post, "approve_anyway", "admin", reviewed_digest=content_digest(post, assets))
    assert post.status == "held" and not post.human_approved_digest and not post.scheduled_at
    assert not checks(db, post, "editorial_approval")
    assert not checks(db, post, "model_review" if problem == "provider" else problem)[-1].passed


def test_repost_verification_and_explicit_brand_bans_do_not_become_editorial():
    for name, details in [
        ("duplicates", {"repost_sources": [{"state": "unknown"}]}),
        ("duplicates", {"repost_sources": [{"state": "available"}]}),
        ("audio_review", {"errors": [{"error_type": "TimeoutError"}]}),
        ("audio_review", {"banned_phrases": ["banned"]}),
        ("vision_review", {"error_type": "ProviderError"}),
        ("new_check", {}),
    ]:
        assert not editorial.can_accept(CheckResult(name=name, details=details))


@pytest.mark.parametrize("problem", ["started", "replacement", "missing_caption", "failed", "published"])
def test_no_approval_for_closed_incomplete_or_busy_post(db, settings, post, assets, problem):
    if problem == "started":
        db.add(RequestRecord(post_id=post.id, step="publish", state="pending", request={}, dry_run=False))
    elif problem == "replacement":
        db.add(MediaJob(platform=post.platform, batch_key=uid(), brief={"replaces": {"post_id": post.id}}))
    elif problem == "missing_caption":
        post.caption = ""
    else:
        post.status = problem
    db.commit()
    with TestClient(create_app(settings)) as client:
        page = client.get(f"/posts/{post.id}")
        assert "/approve_anyway" not in page.text
        reply = client.post(f"/forms/posts/{post.id}/approve_anyway", data={
            "csrf": page.context["csrf"], "reviewed_digest": content_digest(post, assets),
        })
        assert reply.status_code == 400
    assert not checks(db, post, "editorial_approval")


def test_normal_reapproval_cannot_inherit_an_old_exception(db, settings, post, assets, monkeypatch):
    digest = content_digest(post, assets)
    with pytest.raises(ValueError, match="administrator"):
        approve(db, settings, post, "automation", digest, anyway=True)
    db.rollback()
    approve(db, settings, post, "admin", digest, anyway=True)
    stop(db, post, "admin")
    approve(db, settings, post, "admin", digest)
    schedule(db, settings, post)
    monkeypatch.setattr(Providers, "review", warning)
    publish_due(db, settings, at=post.scheduled_at)
    assert post.status == "held" and not checks(db, post, "model_review")[-1].passed


def test_changed_content_or_lapsed_rights_still_block_delivery(db, settings, post, assets, monkeypatch):
    monkeypatch.setattr(Providers, "review", warning)
    approve(db, settings, post, "admin", content_digest(post, assets), anyway=True)
    schedule(db, settings, post)
    assets[0].rights_expire_at = post.scheduled_at - timedelta(minutes=1)
    db.commit()
    publish_due(db, settings, at=post.scheduled_at)
    assert post.status == "held" and not checks(db, post, "rights")[-1].passed
    assert not checks(db, post, "model_review")[-1].passed


def test_ad_approval_keeps_paid_review_separate(db, settings, post, assets, monkeypatch):
    ad = draft(db, "linkedin", "Ad", post.asset_ids, post.facts_id, product="demo", ad_only=True)
    generate(db, settings, ad)
    monkeypatch.setattr(Providers, "review", warning)
    apply_action(db, settings, ad, "approve_anyway", "admin", reviewed_digest=content_digest(ad, assets))
    assert ad.status == "approved" and ad.ad_only and not ad.scheduled_at
    result, _ = evaluate(db, settings, ad)
    assert all(c.passed for c in result)
    assert not db.scalar(select(Post).where(Post.status == "scheduled"))
