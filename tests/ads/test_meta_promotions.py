import json
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from social.ads import web
from social.ads.data import LineInput, policy, register
from social.ads.promotions import creative
from social.app import create_app
from social.models import Account, Control, FactSheet, MediaCampaign


@pytest.fixture
def promotion(db, settings, post, assets, monkeypatch):
    settings.ai_mode = "live"
    settings.auth_mode = "basic"
    settings.media_base_url = "https://media.example.com/media"
    settings.meta_ads_token = SecretStr("test-token")
    settings.meta_promotions_enabled = True
    policy(db).monthly_cents = 50000
    post.ad_only, post.platform, post.status = True, "instagram", "approved"
    post.style_tags = {"studio_ad": True}
    facts = db.get(FactSheet, post.facts_id)
    facts.document = facts.document | {"canonical_urls": ["https://tudelu.com/pergolas"]}
    assets[0].media = assets[0].media | {"mime": "video/mp4"}
    db.get(Account, "facebook").external_id = "123"
    db.get(Account, "instagram").external_id = "124"
    campaign = MediaCampaign(name=post.campaign, brief={})
    db.add(campaign)
    db.flush()
    line = register(
        db,
        LineInput(
            campaign_ids=[campaign.id],
            platform=post.platform,
            account="120",
            report_id="420",
            budget_id="420",
            daily_cents=3500,
            currency="USD",
        ),
        "admin",
    )
    row = creative.propose(db, line, post, "admin")
    monkeypatch.setattr(creative, "evaluate", lambda *args, **kwargs: ([], assets))
    creative.review(db, settings, row, "admin")
    assert row.status == "reviewed"

    state = SimpleNamespace(
        video="processing", ad_status="PAUSED", budget=3500, account="120", lose_response=False, calls=[]
    )

    def graph(req):
        path = req.url.path.split("/", 2)[-1]
        form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
        state.calls.append((req.method, path, form))
        ad = dict(
            id="94",
            name=row.id,
            account_id=state.account,
            adset_id="420",
            creative={"id": "93"},
            status=state.ad_status,
            effective_status="PENDING_REVIEW" if state.ad_status == "ACTIVE" else "PAUSED",
        )
        if path == "act_120":
            data = {"currency": "USD"}
        elif path == "420":
            data = {"account_id": "120", "daily_budget": str(state.budget), "status": "ACTIVE"}
        elif path == "act_120/advideos":
            assert form["file_url"].startswith(settings.media_base_url + "/")
            data = {"id": "92"}
        elif path == "92":
            data = {"status": {"video_status": state.video}}
        elif path == "92/thumbnails":
            data = {"data": [{"uri": "https://example.com/preview.jpg"}]}
        elif path == "act_120/adcreatives":
            video = json.loads(form["object_story_spec"])["video_data"]
            assert video["video_id"] == "92" and video["image_url"].endswith("preview.jpg")
            data = {"id": "93"}
        elif path == "act_120/ads":
            assert form["adset_id"] == "420" and form["status"] == "PAUSED"
            if state.lose_response:
                raise httpx.ReadTimeout("response lost", request=req)
            data = {"id": "94"}
        elif path == "420/ads":
            data = {"data": [ad]}
        elif path == "94" and req.method == "GET":
            data = ad
        else:
            assert req.method == "POST" and path == "94"
            state.ad_status = form["status"]
            if state.lose_response:
                raise httpx.ReadTimeout("response lost", request=req)
            data = {"success": True}
        return httpx.Response(200, json=data)

    monkeypatch.setattr(web.crm, "client", lambda: httpx.Client(transport=httpx.MockTransport(graph)))

    def action(name, **fields):
        try:
            web.perform(
                db,
                settings,
                name,
                {"id": row.id, **fields},
                SimpleNamespace(state=SimpleNamespace(actor="admin")),
            )
            db.commit()
        except ValueError:
            db.rollback()
            raise

    return action, row, state


def test_reviewed_video_can_be_started_and_paused_without_enabling_budget_automation(db, settings, promotion):
    action, row, state = promotion
    assert not settings.ads_writes_enabled and policy(db).mode == "recommend" and not policy(db).started
    settings.meta_promotions_enabled = False
    with pytest.raises(ValueError, match="approved live ad access"):
        action("deliver")
    assert not state.calls
    settings.meta_promotions_enabled = True
    with pytest.raises(ValueError, match="processing"):
        action("deliver")
    assert row.status == "reviewed" and row.evidence["meta_video"]["id"] == "92"
    state.video = "ready"
    action("deliver")
    assert row.status == "created_paused" and row.remote_id == "94"
    assert sum(path.endswith("advideos") for _, path, _ in state.calls) == 1
    with pytest.raises(ValueError, match="previous delivery"):
        action("deliver")
    state.budget = 4000
    with pytest.raises(ValueError, match="budget changed"):
        action("start_meta", daily_cents=3500)
    state.budget = 3500
    with pytest.raises(ValueError, match="budget changed"):
        action("start_meta", daily_cents=3000)
    state.account = "999"
    with pytest.raises(ValueError, match="different ad"):
        action("start_meta", daily_cents=3500)
    state.account = "120"
    assert state.ad_status == "PAUSED"
    action("start_meta", daily_cents=3500)
    action("start_meta", daily_cents=3500)
    assert row.status == "active" and row.evidence["delivery_state"] == "PENDING_REVIEW"
    assert sum(form.get("status") == "ACTIVE" for _, _, form in state.calls) == 1
    db.get(Control, 1).killed = True
    db.commit()
    action("pause_meta")
    assert state.ad_status == "PAUSED" and row.status == "created_paused"
    with pytest.raises(ValueError, match="approved live ad access"):
        action("start_meta", daily_cents=3500)


def test_lost_meta_create_response_can_be_recovered_in_studio(promotion):
    action, row, state = promotion
    state.lose_response, state.video = True, "ready"
    with pytest.raises(ValueError, match="unconfirmed"):
        action("deliver")
    assert row.status == "uncertain" and not row.remote_id
    assert row.evidence["meta_creative_id"] == "93"
    action("refresh_meta")
    assert row.remote_id == "94" and row.status == "created_paused"
    assert sum(path == "act_120/ads" for _, path, _ in state.calls) == 1


def test_launch_requires_current_review_and_can_recover_a_lost_activation(db, post, promotion):
    action, row, state = promotion
    state.video = "ready"
    action("deliver")
    caption = post.caption
    post.caption += " changed"
    db.commit()
    with pytest.raises(ValueError, match="approved post"):
        action("start_meta", daily_cents=3500)
    assert state.ad_status == "PAUSED"
    post.caption = caption
    db.commit()
    state.lose_response = True
    with pytest.raises(ValueError, match="Refresh Meta status"):
        action("start_meta", daily_cents=3500)
    assert row.status == "uncertain" and state.ad_status == "ACTIVE"
    action("refresh_meta")
    assert row.status == "active" and row.evidence["delivery_state"] == "PENDING_REVIEW"


def test_meta_promotion_buttons_follow_the_confirmed_ad_state(settings, promotion):
    _, row, state = promotion
    state.video = "ready"
    settings.admin_username = "operator"
    settings.admin_password = SecretStr("test-password")
    with TestClient(create_app(settings)) as client:
        client.auth = ("operator", "test-password")
        form = {"id": row.id, "tab": "creative", "csrf": client.get("/api/session").json()["csrf"]}
        page = client.get("/admin/ads?tab=creative")
        assert "Prepare paused ad" in page.text and 'action="/forms/ads/start_meta"' not in page.text
        assert client.post("/forms/ads/deliver", data={"id": row.id}).status_code == 403
        page = client.post("/forms/ads/deliver", data=form)
        assert "Start Meta ad · $35.00/day ad set" in page.text
        page = client.post("/forms/ads/start_meta", data=form | {"daily_cents": "3500"})
        assert "Pause Meta ad" in page.text and "pending review" in page.text
        page = client.post("/forms/ads/pause_meta", data=form)
        assert "Start Meta ad · $35.00/day ad set" in page.text
