from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from social.ads.models import AdLine
from social.ads.providers import AdsAPI
from social.ads.reporting.insights import credentials_ready
from social.app import create_app
from social.connections import (
    OAuthStateError,
    begin,
    callback,
    refresh_account,
    requested_scopes,
    save_meta,
    store_tokens,
)
from social.db import now
from social.models import Account, Alert, OAuthState
from social.security import Vault, digest


def configured(settings):
    return settings.model_copy(
        update={
            "app_base_url": "https://social.example.org",
            "x_client_id": "test-client",
            "x_client_secret": settings.token_encryption_key,
        }
    )


def test_oauth_pkce_state_is_bound_expiring_and_one_use(db, settings):
    settings = configured(settings)
    url = begin(db, settings, "x", "browser-a")
    params = parse_qs(urlparse(url).query)
    assert params["code_challenge_method"] == ["S256"]
    assert "ads.read" not in params["scope"][0].split()
    assert "code_verifier" not in params
    state = params["state"][0]
    with pytest.raises(ValueError, match="browser session"):
        callback(db, settings, "x", state, "code", "browser-b")
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("token"):
            assert "code_verifier=" in request.content.decode()
            return httpx.Response(
                200, json={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 7200}
            )
        return httpx.Response(200, json={"data": {"id": "company-x"}})

    callback(
        db, settings, "x", state, "code", "browser-a", httpx.Client(transport=httpx.MockTransport(handler))
    )
    account = db.get(Account, "x")
    assert account.external_id == "company-x"
    assert "new-access" not in account.credentials
    assert Vault(settings).decrypt(account.credentials)["refresh_token"] == "new-refresh"
    with pytest.raises(ValueError, match="already used"):
        callback(db, settings, "x", state, "code", "browser-a")


@pytest.mark.parametrize(("consumed", "message"), [(True, "already used"), (False, "link expired")])
def test_stale_oauth_callback_returns_browser_to_connections(db, settings, consumed, message):
    settings = configured(settings)
    with TestClient(create_app(settings), base_url=settings.app_base_url) as browser:
        csrf = browser.get("/api/session").json()["csrf"]
        handoff = browser.post("/oauth/x/connect", data={"csrf": csrf})
        state = parse_qs(urlparse(handoff.context["authorize_url"]).query)["state"][0]
        record = db.get(OAuthState, digest(state))
        record.consumed = consumed
        record.expires_at = now() - timedelta(seconds=1)
        db.commit()

        params = {"code": "private-fixture-code", "state": state}
        response = browser.get("/oauth/x/callback", params=params, headers={"Accept": "text/html"})
        assert response.history[0].status_code == 303
        assert response.history[0].headers["referrer-policy"] == "no-referrer"
        assert response.url == settings.app_base_url + "/admin/connections"
        assert response.status_code == 200 and message in response.text
        assert state not in response.text and params["code"] not in response.text
        assert db.get(Account, "x").validated_at is None

        browser.cookies.clear()
        unmatched = browser.get("/oauth/x/callback", params=params, headers={"Accept": "application/json"})
        assert unmatched.status_code == 400 and "browser session" in unmatched.json()["detail"]


@pytest.mark.parametrize("outcome", ["success", "partial", "wrong-user"])
def test_x_ads_consent_upgrades_the_same_studio_account(db, settings, outcome):
    settings = configured(settings)
    account = db.get(Account, "x")
    account.external_id, account.validated_at = "studio-user", now()
    base = requested_scopes(settings, "x")
    store_tokens(db, settings, account, {"access_token": "organic", "refresh_token": "old",
                                         "expires_in": 3600, "scope": base})
    db.commit()
    assert not credentials_ready(db, settings, "x")
    url = begin(db, settings, "x", "browser", sponsored_posts=True)
    params = parse_qs(urlparse(url).query)
    assert params["client_id"] == [settings.x_client_id]
    assert params["redirect_uri"] == [settings.app_base_url + "/oauth/x/callback"]
    assert set(params["scope"][0].split()) == set(base.split()) | {"ads.read", "ads.write"}

    def exchange(req):
        if req.url.path.endswith("/token"):
            assert "code_verifier" in parse_qs(req.content.decode())
            payload = {"access_token": "shared", "refresh_token": "new", "expires_in": 7200}
            if outcome == "partial":
                payload["scope"] = base + " ads.read"
            return httpx.Response(200, json=payload)
        assert req.url.path.endswith("/users/me") and req.headers["Authorization"] == "Bearer shared"
        return httpx.Response(200, json={"data": {"id": "other" if outcome == "wrong-user" else "studio-user"}})

    with httpx.Client(transport=httpx.MockTransport(exchange)) as client:
        if outcome == "success":
            callback(db, settings, "x", params["state"][0], "code", "browser", client)
            assert credentials_ready(db, settings, "x", write=True)
            assert Vault(settings).decrypt(account.credentials)["refresh_token"] == "new"
            renewed = begin(db, settings, "x", "organic-reconnect")
            assert parse_qs(urlparse(renewed).query)["scope"] == params["scope"]
        else:
            with pytest.raises(OAuthStateError):
                callback(db, settings, "x", params["state"][0], "code", "browser", client)
            assert Vault(settings).decrypt(account.credentials)["access_token"] == "organic"
            assert account.external_id == "studio-user" and not credentials_ready(db, settings, "x")


def test_x_ads_read_only_and_rotated_shared_grant(db, settings, connect_x_ads):
    account = connect_x_ads()
    old = Vault(settings).decrypt(account.credentials)
    old["scope"] = old["scope"].replace(" ads.write", "")
    account.credentials = Vault(settings).encrypt(old)
    db.commit()
    assert credentials_ready(db, settings, "x") and not credentials_ready(db, settings, "x", write=True)
    line = AdLine(network="x", account="advertiser", budget_id="campaign")

    def exchange(req):
        assert req.url.path.endswith("/token") and "shared-x-refresh" in req.content.decode()
        return httpx.Response(200, json={"access_token": "renewed", "refresh_token": "rotated", "expires_in": 7200})

    with httpx.Client(transport=httpx.MockTransport(exchange)) as client:
        with pytest.raises(ValueError, match="Authorize X Ads"):
            AdsAPI(db, settings, line, client).request("POST", "/never-submitted")
        account.expires_at = now() - timedelta(seconds=1)
        db.commit()
        assert not credentials_ready(db, settings, "x")
        assert refresh_account(db, settings, "x", client)
        assert AdsAPI(db, settings, line, client).headers["Authorization"] == "Bearer renewed"
        assert not credentials_ready(db, settings, "x", write=True)


def test_authorize_x_ads_from_optimizer_returns_to_shared_connection(db, settings, monkeypatch):
    settings = configured(settings)
    monkeypatch.setattr("social.connections.token_call", lambda *args: {
        "access_token": "paid-and-organic", "refresh_token": "refresh", "expires_in": 7200})
    monkeypatch.setattr("social.adapters.platforms.X.validate_credentials", lambda self: {"data": {"id": "studio-user"}})
    with TestClient(create_app(settings), base_url=settings.app_base_url) as browser:
        assert "Authorize X Ads" in browser.get("/admin/ads?tab=connections").text
        csrf = browser.get("/api/session").json()["csrf"]
        handoff = browser.post("/oauth/x/connect?sponsored_posts=true", data={"csrf": csrf})
        params = parse_qs(urlparse(handoff.context["authorize_url"]).query)
        response = browser.get("/oauth/x/callback", params={"state": params["state"][0], "code": "ok"})
        assert response.url.path == "/admin/ads" and response.url.params["tab"] == "connections"
        assert "authorized for ad reporting and promotion" in response.text
    assert db.get(Account, "x").external_id == "studio-user"


def test_x_rotating_refresh_token_persisted_encrypted(db, settings):
    settings = configured(settings)
    account = db.get(Account, "x")
    store_tokens(
        db,
        settings,
        account,
        {"access_token": "old-access", "refresh_token": "old-refresh", "expires_in": 10},
    )
    db.commit()

    def handler(request):
        assert "old-refresh" in request.content.decode()
        assert request.headers["authorization"].startswith("Basic ")
        return httpx.Response(
            200, json={"access_token": "new-access", "refresh_token": "rotated-refresh", "expires_in": 7200}
        )

    assert refresh_account(db, settings, "x", httpx.Client(transport=httpx.MockTransport(handler)))
    assert Vault(settings).decrypt(account.credentials)["refresh_token"] == "rotated-refresh"
    assert "rotated-refresh" not in account.credentials


def test_linkedin_refresh_expiry_not_extended(db, settings):
    a = db.get(Account, "linkedin")
    a.refresh_expires_at = now() + timedelta(days=10)
    previous = a.refresh_expires_at
    store_tokens(
        db,
        settings,
        a,
        {"access_token": "new", "expires_in": 100, "refresh_token_expires_in": 365 * 86400},
        refreshing=True,
    )
    assert a.refresh_expires_at == previous


def test_refresh_failure_pauses_alerts_preserves_token(db, settings):
    a = db.get(Account, "tiktok")
    store_tokens(db, settings, a, {"access_token": "old", "refresh_token": "old-refresh", "expires_in": 10})
    db.commit()
    old = a.credentials
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(401, json={"error": "invalid_grant"}))
    )
    assert not refresh_account(db, settings, "tiktok", client)
    assert a.paused and a.credentials == old and a.auth_error
    assert db.scalar(select(Alert).where(Alert.kind == "auth_failure"))


def test_meta_validates_linkage_before_saving(db, settings):
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "id": "page",
                    "access_token": "page-token",
                    "instagram_business_account": {"id": "wrong"},
                },
            )
        )
    )
    with pytest.raises(ValueError):
        save_meta(db, settings, "system-token", "page", "ig", client)
    assert not db.get(Account, "facebook").credentials


def test_missing_config_cannot_start_oauth(db, settings):
    with pytest.raises(ValueError):
        begin(db, settings, "linkedin", "nonce")
