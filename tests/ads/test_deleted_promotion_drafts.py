from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from social.ads.models import AdAudit, AdCreative, PostPromotion, PromotionRule
from social.ads.promotions import automatic
from social.ads.promotions.promotion_content import DELETED_DRAFT, recent_groups
from social.app import create_app
from social.db import now
from social.models import Asset
from social.publishing.pipeline import delete_draft
from tests.ads.test_native_promotions import launch, published_copy, tick  # noqa: F401


@pytest.fixture
def google_draft(db, settings, post, launch, house_logo):  # noqa: F811
    advertiser = launch("google")
    asset = db.get(Asset, post.asset_ids[0])
    asset.tags = asset.tags | {"source_asset_ids": [house_logo.id]}
    rule = db.get(PromotionRule, "google")
    rule.source_platform = ""
    automatic.discover(db, settings)
    job = db.scalars(select(PostPromotion)).one()
    paid = automatic.paid_copy(db, settings, post, rule, job)
    db.commit()
    return job, paid, advertiser


@pytest.mark.parametrize("path", ["delete", "legacy worker", "legacy recheck"])
def test_deleting_google_draft_cancels_only_its_promotion(db, settings, post, google_draft, path):
    job, paid, advertiser = google_draft
    job.status = "held"
    job.detail = "The source or adapted media no longer has current rights for paid use."
    if path.startswith("legacy"):
        paid.status = "deleted"  # Old releases left this job held, with no creative.
        db.commit()
        if path == "legacy recheck":
            with TestClient(create_app(settings), base_url="https://studio.example.test") as studio:
                studio.auth = ("tester", "test-password")
                response = studio.post("/forms/ads/retry_post_promotion", data={
                    "id": job.id, "tab": "pending", "csrf": studio.get("/api/session").json()["csrf"],
                })
                assert DELETED_DRAFT in response.text and "Queued for a recheck." not in response.text
            db.refresh(job)
            assert job.status == "cancelled"
    else:
        delete_draft(db, paid, "tester")
        assert job.status == "cancelled"
    published_copy(db, post, "facebook")
    assert [job] == tick(db, settings)
    assert (job.status, job.detail, job.post_id) == ("cancelled", DELETED_DRAFT, paid.id)
    assert post.status == "published" and not advertiser.writes
    [group] = recent_groups(db)
    assert not group["pending"] and paid.id in group["deleted_drafts"]
    assert [job] == tick(db, settings)
    assert db.scalar(select(func.count(AdAudit.id)).where(AdAudit.action == "promotion_draft_withdrawn")) == 1


@pytest.mark.parametrize(("creative_state", "job_state"), [
    ("reviewed", "cancelled"), ("uncertain", "unconfirmed"), ("active", "launched"),
])
def test_deleted_paid_draft_preserves_delivery_evidence(db, settings, google_draft, creative_state, job_state):
    job, paid, advertiser = google_draft
    remote = "existing-ad" if creative_state != "reviewed" else ""
    row = AdCreative(post_id=paid.id, line_id=job.line_id, status=creative_state, remote_id=remote,
                     evidence={"automatic_promotion": job.id})
    db.add(row)
    db.flush()
    job.creative_id = row.id
    delete_draft(db, paid, "tester")
    assert [job] == tick(db, settings)
    assert job.status == job_state and row.remote_id == remote and not advertiser.writes
    assert row.status == ("superseded" if creative_state == "reviewed" else creative_state)


@pytest.mark.parametrize(("issue", "expected"), [
    ("permission", "Customer media needs a recorded permission."),
    ("expired", "The recorded usage rights have expired."),
    ("audio", "The soundtrack isn't licensed for business use in ads."),
])
def test_adapted_media_hold_names_the_failed_check(db, settings, google_draft, house_logo, issue, expected):
    job, paid, advertiser = google_draft
    if issue == "permission":
        house_logo.tags = house_logo.tags | {"real_customer_content": True}
    elif issue == "expired":
        house_logo.rights_expire_at = now() - timedelta(days=1)
    else:
        house_logo.tags = house_logo.tags | {"commercial_music_restricted": True}
    db.commit()
    assert [job] == tick(db, settings)
    assert job.status == "held" and expected in job.detail and not advertiser.writes
    if issue != "audio":
        assert house_logo.id in job.detail
