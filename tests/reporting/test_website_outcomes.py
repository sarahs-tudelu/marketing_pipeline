import hashlib
from datetime import timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from social.ads.models import AdCreative, AdLine, WebsiteOutcome
from social.app import create_app
from social.db import now
from social.publishing.gate import delivery_caption, post_link
from social.reporting.website import PATH, report


@pytest.fixture
def studio(settings, db, post):
    settings.website_events_token = SecretStr("abc123" * 8)
    post.dry_run = False
    post.status = "published"
    post.remote_id = "live-id"
    post.published_at = now() - timedelta(days=45)
    db.commit()
    with TestClient(create_app(settings)) as client:
        client.headers["Authorization"] = "Bearer " + settings.website_events_token.get_secret_value()
        yield client


def example(post, **changes):
    yesterday = (now() - timedelta(days=1)).replace(tzinfo=timezone.utc)
    return dict(
        kind="plan_quote", receipt="a" * 64, utm_source="linkedin", utm_campaign="studio",
        utm_medium="organic_social", utm_content=post.id, click_id=str(uuid4()),
        clicked_at=(yesterday - timedelta(hours=1)).isoformat(), completed_at=yesterday.isoformat(),
        adStorage="granted", adUserData="granted",
    ) | changes


def test_post_links_preserve_destinations_and_caption(post):
    url = "https://www.tudelu.com/shop?design=abc#shop"
    tracked = f"https://www.tudelu.com/shop?design=abc&td_post=linkedin.{post.id}#shop"
    original = "Open " + url + " or https://tudelu.com.example/"
    assert delivery_caption(post, original) == original.replace(url, tracked)
    assert post_link(post, tracked) == tracked
    assert post_link(post, "https://other.site") == "https://other.site"
    post.ad_only = True
    assert delivery_caption(post, original) == original


def test_only_trusted_completed_receipts(studio, settings, post, db):
    event = example(post)
    assert studio.post(PATH, headers={"Authorization": "Bearer other"}, json=event).status_code == 401
    for change in [
        {"kind": "email"}, {"kind": "shop_purchase"}, {"kind": "view"}, {"amount_cents": 23},
        {"utm_source": "facebook"}, {"utm_content": str(uuid4())}, {"adUserData": "denied"},
        {"utm_medium": "paid_social"}, {"email": "abc@example.com"},
        {"clicked_at": (now() - timedelta(days=33)).replace(tzinfo=timezone.utc).isoformat()},
        {"clicked_at": now().replace(tzinfo=timezone.utc).isoformat()},
    ]:
        assert studio.post(PATH, json=event | change).status_code == 422, change
    for flag in ("dry_run", "simulation_only"):
        setattr(post, flag, True)
        db.commit()
        assert studio.post(PATH, json=event).status_code == 422
        setattr(post, flag, False)
    settings.website_events_token = SecretStr("")
    assert studio.post(PATH, json=event).status_code == 401
    assert db.query(WebsiteOutcome).count() == 0


def test_results_follow_click_and_paid_sales_once(studio, post, db):
    organic = example(post)
    line = AdLine(platform="linkedin", network="linkedin", account="acc", budget_id="b",
                  report_id="r", daily_cents=300)
    db.add(line)
    db.flush()
    ad = AdCreative(post_id=post.id, line_id=line.id, evidence={}, status="active", remote_id="paid-id")
    db.add(ad)
    db.commit()
    paid = example(post, kind="shop_purchase", receipt="b" * 64, amount_cents=123456,
                   currency="USD", utm_medium="paid_social", utm_campaign=line.id, utm_content=ad.id)
    for kind in ("plan_quote", "project_inquiry", "consultation"):
        assert studio.post(PATH, json=organic | {"kind": kind}).json() == {"recorded": True}
    assert studio.post(PATH, json=paid | {"click_id": organic["click_id"]}).status_code == 409
    assert studio.post(PATH, json=paid | {"utm_campaign": str(uuid4())}).status_code == 422
    assert studio.post(PATH, json=paid).json() == {"recorded": True}
    assert studio.post(PATH, json=paid | {"click_id": str(uuid4())}).json() == {"recorded": False}
    day = now().date() - timedelta(days=1)
    assert report(db, day, day)["totals"] == {
        "plan_quote": 1, "project_inquiry": 1, "consultation": 1, "shop_purchase": 1,
        "amount_cents": 123456, "email": 0, "email_click": 0,
    }
    assert report(db, day, day, paid=True)["totals"]["plan_quote"] == 0
    assert not report(db, now().date(), now().date())["rows"]
    both = studio.get("/admin/analytics").text
    ads = studio.get("/admin/ads?tab=overview").text
    assert "Post live-id" in both and "Post live-id" not in ads
    for page in [both, ads]:
        assert "Ad paid-id" in page and "$1,234.56" in page


def test_mailto_is_separate_until_team_records_receipt(studio, post, db):
    ref = str(uuid4())
    digest = hashlib.sha256(f"email_click:{ref}".encode()).hexdigest()
    assert studio.post(PATH, json=example(post, kind="email_click", receipt=digest)).status_code == 200
    assert db.get(WebsiteOutcome, ("email", digest)) is None
    path = "/forms/website/confirm-email"
    assert studio.post(path, data={"reference": ref}).status_code == 403
    csrf = studio.get("/api/session").json()["csrf"]
    assert studio.post(path, data={"csrf": csrf, "reference": str(uuid4())}).status_code == 404
    for _ in range(2):
        response = studio.post(path, data={"reference": ref, "csrf": csrf}, follow_redirects=False)
        assert response.status_code == 303
    assert db.query(WebsiteOutcome).count() == 2
    assert db.get(WebsiteOutcome, ("email", digest)).post_id == post.id
