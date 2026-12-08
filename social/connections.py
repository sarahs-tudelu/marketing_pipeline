import base64
import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlencode

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import select, update

from .config import PLATFORMS
from .db import now
from .models import Account, OAuthState
from .monitoring import alert
from .security import Vault, digest

OAUTH = {
    "google_ads": {
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "scope": "https://www.googleapis.com/auth/adwords",
    },
    "microsoft_ads": {
        "authorize": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "scope": "https://ads.microsoft.com/msads.manage offline_access",
    },
    "reddit_ads": {
        "authorize": "https://www.reddit.com/api/v1/authorize",
        "token": "https://www.reddit.com/api/v1/access_token",
        "scope": "adsread adsedit",
    },
    "linkedin_ads": {
        "authorize": "https://www.linkedin.com/oauth/v2/authorization",
        "token": "https://www.linkedin.com/oauth/v2/accessToken",
        "scope": "r_ads r_ads_reporting rw_ads",
    },
    "linkedin": {
        "authorize": "https://www.linkedin.com/oauth/v2/authorization",
        "token": "https://www.linkedin.com/oauth/v2/accessToken",
        "scope": "w_organization_social r_organization_social rw_organization_admin",
    },
    "x": {
        "authorize": "https://x.com/i/oauth2/authorize",
        "token": "https://api.x.com/2/oauth2/token",
        "scope": "tweet.read tweet.write users.read media.write offline.access",
    },
    "tiktok": {
        "authorize": "https://www.tiktok.com/v2/auth/authorize/",
        "token": "https://open.tiktokapis.com/v2/oauth/token/",
        "scope": "user.info.basic,video.upload",
    },
    "pinterest": {
        "authorize": "https://www.pinterest.com/oauth/",
        "token": "https://api.pinterest.com/v5/oauth/token",
        "scope": "boards:read,boards:write,pins:read,pins:write,user_accounts:read",
    },
    # Uploads to the channel and reads its videos. A separate grant from google_ads, which carries only
    # the advertising scope: the same Google Cloud OAuth client can serve both, each with its own consent.
    "youtube": {
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "scope": "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly",
    },
}


def ready(settings, platform):
    return platform in OAUTH and bool(
        settings.app_base_url
        and getattr(settings, platform + "_client_id")
        and getattr(settings, platform + "_client_secret").get_secret_value()
        and settings.token_encryption_key.get_secret_value()
        and (platform != "pinterest" or settings.pinterest_board_id)
        and (platform != "reddit_ads" or settings.reddit_ads_user_agent)
    )


def live_controls_available(settings):
    return bool(
        settings.auth_mode != "dev"
        and settings.session_secret.get_secret_value()
        and settings.token_encryption_key.get_secret_value()
    )


def account_connected(settings, account, credentials=None):
    """Check the stored account and platform configuration without creating an API client."""
    platform = account.platform
    if platform not in PLATFORMS:
        return False
    if credentials is None:
        credentials = Vault(settings).decrypt(account.credentials) if account.credentials else {}
    if not (
        account.validated_at
        and credentials.get("access_token")
        and settings.app_base_url
        and settings.media_base_url
    ):
        return False
    if platform in OAUTH and not (
        getattr(settings, platform + "_client_id")
        and getattr(settings, platform + "_client_secret").get_secret_value()
    ):
        return False
    if platform == "linkedin":
        return bool(settings.linkedin_organization_id)
    if platform == "pinterest":
        return bool(settings.pinterest_board_id)
    if platform == "tiktok" and settings.tiktok_transfer == "url":
        return bool(settings.tiktok_verified_url_prefix)
    return True


def requested_scopes(settings, platform):
    scope = OAUTH[platform]["scope"]
    if platform == "tiktok" and (settings.analytics_enabled or settings.post_availability_enabled):
        scope += ",video.list"
    return scope


def pinterest_scope_error(scope):
    required = set(OAUTH["pinterest"]["scope"].split(","))
    missing = required - set((scope or "").replace(",", " ").split())
    if missing:
        return "Reconnect Pinterest in Automation & connections to grant " + ", ".join(sorted(missing)) + "."
    return ""


def saved_pinterest_scope_error(settings, account):
    if account.platform == "pinterest" and account.credentials:
        return pinterest_scope_error(Vault(settings).decrypt(account.credentials).get("scope"))
    return ""


LINKEDIN_SPONSORED_SCOPE = "w_organization_social"
X_ADS_SCOPES = ("ads.read", "ads.write")
X_ADS_RECONNECT = "Open Ads Optimizer → Connections & CRM and select Authorize X Ads for the connected Studio X account."


def _stored_x_grant(settings, account):
    if not account or not account.credentials:
        return {}
    try:
        return Vault(settings).decrypt(account.credentials)
    except InvalidToken:
        return {}  # A fresh authorization can replace an unreadable grant.


def x_ads_grant(db, settings):
    account = db.get(Account, "x", populate_existing=True)
    if (not ready(settings, "x") or not account or not account.credentials or not account.validated_at
            or account.auth_error or not account.expires_at or account.expires_at <= now()):
        return {}
    return _stored_x_grant(settings, account)


def x_ads_allowed(grant, *, write=False):
    scopes = (grant.get("scope") or "").split()
    return bool(grant.get("access_token") and "ads.read" in scopes and (not write or "ads.write" in scopes))


def begin(db, settings, platform, browser_nonce, *, sponsored_posts=False):
    if not ready(settings, platform):
        raise ValueError("Not connected: configure app URL, client ID/secret and encryption key first")
    if not settings.app_base_url.startswith("https://"):
        raise ValueError("OAuth redirect requires HTTPS APP_BASE_URL")
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64) if platform == "x" else ""
    scope = requested_scopes(settings, platform)
    state_data = verifier
    if platform == "x":
        account = db.get(Account, "x")
        previous = _stored_x_grant(settings, account)
        granted = (previous.get("scope") or "").split()
        scope = " ".join([scope, *(s for s in X_ADS_SCOPES if sponsored_posts or s in granted)])
        state_data = {"code_verifier": verifier, "scope": scope, "ads_consent": sponsored_posts}
    if platform == "linkedin_ads" and sponsored_posts:
        scope += " " + LINKEDIN_SPONSORED_SCOPE
        state_data = LINKEDIN_SPONSORED_SCOPE
    db.add(
        OAuthState(
            state_hash=digest(state),
            platform=platform,
            browser_hash=digest(browser_nonce),
            verifier=Vault(settings).encrypt(state_data),
            expires_at=now() + timedelta(minutes=10),
        )
    )
    params = {
        "response_type": "code",
        "client_key" if platform == "tiktok" else "client_id": getattr(settings, platform + "_client_id"),
        "redirect_uri": settings.app_base_url.rstrip("/") + f"/oauth/{platform}/callback",
        "scope": scope,
        "state": state,
    }
    if platform in {"google_ads", "youtube"}:
        # Google returns a refresh token only for offline access, and again only when consent is shown.
        params.update(access_type="offline", prompt="consent")
    if platform == "reddit_ads":
        params["duration"] = "permanent"
    if platform == "x":
        params.update(
            code_challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("="),
            code_challenge_method="S256",
        )
    db.commit()
    return OAUTH[platform]["authorize"] + "?" + urlencode(params)


def token_call(settings, platform, data, client=None):
    if client is None:
        with httpx.Client(timeout=settings.http_timeout_seconds) as owned:
            return token_call(settings, platform, data, owned)
    data = dict(data)
    client_id = getattr(settings, platform + "_client_id")
    secret = getattr(settings, platform + "_client_secret").get_secret_value()
    auth = None
    if platform == "x":
        auth = httpx.BasicAuth(client_id, secret)
        data["client_id"] = client_id
    elif platform in {"pinterest", "reddit_ads"}:
        auth = httpx.BasicAuth(client_id, secret)
    else:
        data["client_key" if platform == "tiktok" else "client_id"] = client_id
        data["client_secret"] = secret
    headers = {"User-Agent": settings.reddit_ads_user_agent} if platform == "reddit_ads" else {}
    response = client.post(OAUTH[platform]["token"], data=data, auth=auth, headers=headers, follow_redirects=False)
    if not response.is_success:
        raise ValueError(f"Token exchange failed (HTTP {response.status_code}); reconnect the account")
    payload = response.json()
    if payload.get("error") or not payload.get("access_token") or not payload.get("expires_in"):
        raise ValueError("Token response is invalid")
    if platform in {"x", "pinterest"} and not payload.get("refresh_token"):
        raise ValueError(f"{platform.title()} did not return a refresh token; reconnect the account")
    if platform == "youtube" and data["grant_type"] == "authorization_code" and not payload.get("refresh_token"):
        # Access lasts an hour; without a refresh token the connection would stop working after it.
        raise ValueError("YouTube did not return a refresh token; reconnect the account")
    if platform.endswith("_ads") and platform != "linkedin_ads" and data["grant_type"] == "authorization_code" and not payload.get("refresh_token"):
        raise ValueError("Reconnect the advertising account and grant offline access.")
    return payload


def store_tokens(db, settings, account, payload, refreshing=False):
    vault = Vault(settings)
    old = vault.decrypt(account.credentials) if account.credentials else {}
    if account.platform == "pinterest":
        scope = payload.get("scope", old.get("scope") if refreshing else None)
        if reason := pinterest_scope_error(scope):
            raise ValueError(reason)
    elif payload.get("scope"):
        actual = set(payload["scope"].replace(",", " ").split())
        required = set(requested_scopes(settings, account.platform).replace(",", " ").split())
        if account.platform == "microsoft_ads":
            required = {"msads.manage"}
            actual = {scope.rsplit("/", 1)[-1].lower() for scope in actual}
        if not required <= actual:
            raise ValueError("Required publishing scopes were not granted")
    allowed = {
        k: payload[k]
        for k in ("access_token", "refresh_token", "scope", "open_id", "token_type")
        if k in payload
    }
    account.credentials = vault.encrypt(old | allowed)
    account.expires_at = now() + timedelta(seconds=int(payload["expires_in"]))
    ttl = payload.get("refresh_expires_in", payload.get("refresh_token_expires_in"))
    if ttl is not None:
        expiry = now() + timedelta(seconds=int(ttl))
        # LinkedIn refresh lifetimes do not restart on refresh.
        if refreshing and account.platform in {"linkedin", "linkedin_ads"} and account.refresh_expires_at:
            expiry = min(expiry, account.refresh_expires_at)
        account.refresh_expires_at = expiry
    account.auth_error = ""
    db.flush()


class OAuthStateError(ValueError):
    """The callback cannot exchange this authorization link for credentials."""


USED_AUTHORIZATION_LINK = (
    "Studio already used this authorization link. If the account shows Connected, you're done. "
    "If it shows Not connected, select Connect to start again."
)


def callback(db, settings, platform, state, code, browser_nonce, client=None):
    record = db.get(OAuthState, digest(state))
    if not record or record.platform != platform or record.browser_hash != digest(browser_nonce):
        raise OAuthStateError(
            "Studio couldn't match this authorization link to this browser session. "
            "Select Connect and finish authorization in the same browser."
        )
    if record.consumed:
        raise OAuthStateError(USED_AUTHORIZATION_LINK)
    if record.expires_at < now():
        raise OAuthStateError("This authorization link expired. Select Connect to get a fresh link.")
    changed = db.execute(
        update(OAuthState)
        .where(OAuthState.state_hash == record.state_hash, OAuthState.consumed.is_(False))
        .values(consumed=True)
    )
    if changed.rowcount != 1:
        raise OAuthStateError(USED_AUTHORIZATION_LINK)
    verifier = Vault(settings).decrypt(record.verifier)
    x_request = verifier if platform == "x" and isinstance(verifier, dict) else {}
    db.commit()
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.app_base_url.rstrip("/") + f"/oauth/{platform}/callback",
    }
    if platform == "x":
        data["code_verifier"] = x_request.get("code_verifier", verifier)
    payload = token_call(settings, platform, data, client)
    if platform == "x":
        scope = x_request.get("scope", requested_scopes(settings, platform))
        # OAuth may omit scope when the grant is identical to the request (RFC 6749 section 5.1).
        granted = (payload.setdefault("scope", scope) or "").split()
        if any(s in scope.split() and s not in granted for s in X_ADS_SCOPES):
            raise OAuthStateError("X did not grant the requested advertising permissions. Check Ads API access for the Studio X app and authorize X Ads again.")
    if platform == "linkedin_ads" and verifier == LINKEDIN_SPONSORED_SCOPE:
        # OAuth may omit scope when the grant is identical to the request (RFC 6749 section 5.1).
        granted = payload.setdefault("scope", requested_scopes(settings, platform) + " " + verifier)
        if verifier not in (granted or "").replace(",", " ").split():
            raise OAuthStateError("LinkedIn did not grant w_organization_social. Check the app's permissions and authorize sponsored posts again.")
    from .ads.platforms import AD_OAUTH

    if platform in AD_OAUTH:
        from .ads.authorization import save_authorization

        return save_authorization(db, settings, payload, platform)
    account = db.scalar(select(Account).where(Account.platform == platform).with_for_update()
                        .execution_options(populate_existing=True))
    connected_x_user = account.external_id if x_request.get("ads_consent") and account.credentials else None
    store_tokens(db, settings, account, payload)
    from .adapters import ADAPTERS

    probe = ADAPTERS[platform](settings, db, None, client=client)
    identity = probe.validate_credentials()
    if platform == "x":
        external_id = identity["data"]["id"]
        if connected_x_user and external_id != connected_x_user:
            db.rollback()
            raise OAuthStateError("Authorize X Ads while signed in to the X user already connected to Social Studio.")
    elif platform == "tiktok":
        external_id = identity["data"]["user"]["open_id"]
    elif platform == "pinterest":
        external_id = identity["user"]["id"]
    elif platform == "youtube":
        channels = [c["id"] for c in identity.get("items", []) if c.get("id")]
        if not channels:
            db.rollback()
            raise OAuthStateError(
                "The Google account you chose has no YouTube channel. Select Connect and choose the channel."
            )
        if settings.youtube_channel_id and settings.youtube_channel_id not in channels:
            db.rollback()
            raise OAuthStateError(
                "You chose a different channel than YOUTUBE_CHANNEL_ID. Select Connect and choose that channel."
            )
        external_id = settings.youtube_channel_id or channels[0]
    else:
        owner = "urn:li:organization:" + settings.linkedin_organization_id
        if not settings.linkedin_organization_id or not any(
            e.get("organization") == owner for e in identity.get("elements", [])
        ):
            raise ValueError("Configured organization is not administered by the connected LinkedIn user")
        external_id = settings.linkedin_organization_id
    account.external_id = external_id
    account.validated_at = now()
    db.commit()
    return account


def save_meta(db, settings, token, page_id, instagram_id, client=None):
    if not token or not page_id or not instagram_id:
        raise ValueError("System User token, Page ID and Instagram user ID are required")
    if client is None:
        with httpx.Client(timeout=settings.http_timeout_seconds, follow_redirects=False) as owned:
            return save_meta(db, settings, token, page_id, instagram_id, owned)
    base = f"https://graph.facebook.com/{settings.meta_api_version}"
    response = client.get(
        f"{base}/{page_id}",
        params={"fields": "id,access_token,instagram_business_account"},
        headers={"Authorization": "Bearer " + token},
    )
    if not response.is_success:
        raise ValueError("Meta System User validation failed")
    page = response.json()
    if (
        page.get("instagram_business_account", {}).get("id") != instagram_id
        or page.get("id") != page_id
        or not page.get("access_token")
    ):
        raise ValueError("Page token or linked Instagram account does not match")
    headers = {"Authorization": "Bearer " + page["access_token"]}
    for external_id in (page_id, instagram_id):
        result = client.get(f"{base}/{external_id}", params={"fields": "id"}, headers=headers)
        if not result.is_success or result.json().get("id") != external_id:
            raise ValueError("Meta Page/Instagram validation failed")
    vault = Vault(settings)
    for platform, external_id in (("facebook", page_id), ("instagram", instagram_id)):
        account = db.get(Account, platform)
        account.credentials = vault.encrypt({"access_token": page["access_token"], "system_token": token})
        account.external_id, account.validated_at, account.auth_error = external_id, now(), ""
    db.commit()


def import_meta_from_env(db, settings, client=None, *, force=False):
    """Validate configured Meta credentials on startup without reconnecting on every restart."""
    token = settings.meta_system_user_token.get_secret_value().strip()
    page_id, instagram_id = settings.meta_page_id.strip(), settings.instagram_user_id.strip()
    if not any((token, page_id, instagram_id)):
        return False

    # Serialize web/worker startup. A second process observes the first process's saved connection.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(
            update(Account).where(Account.platform == "facebook").values(auth_error=Account.auth_error)
        )
    else:
        db.scalar(select(Account).where(Account.platform == "facebook").with_for_update())
    accounts = [db.get(Account, p) for p in ("facebook", "instagram")]
    for account in accounts:
        db.refresh(account)
    if not force and any(a.auth_error == "Disconnected" for a in accounts):
        db.rollback()
        return False  # An explicit UI disconnect must survive restarts.

    complete = all((token, page_id, instagram_id))
    try:
        if not complete:
            raise ValueError(
                "Set META_SYSTEM_USER_TOKEN, META_PAGE_ID and INSTAGRAM_USER_ID together in .env"
            )
        if not settings.token_encryption_key.get_secret_value():
            raise ValueError("Set TOKEN_ENCRYPTION_KEY before importing Meta credentials")
        vault = Vault(settings)
        if not force:
            matches = []
            for account, external_id in zip(accounts, (page_id, instagram_id)):
                credentials = vault.decrypt(account.credentials) if account.credentials else {}
                matches.append(
                    bool(
                        account.validated_at
                        and not account.auth_error
                        and account.external_id == external_id
                        and credentials.get("access_token")
                        and secrets.compare_digest(credentials.get("system_token", ""), token)
                    )
                )
            if all(matches):
                db.rollback()
                return True
        save_meta(db, settings, token, page_id, instagram_id, client)
        return True
    except Exception as exc:
        db.rollback()
        if isinstance(exc, httpx.HTTPError):
            message = "Could not reach Meta to validate .env credentials. Restart or use Connect from environment to retry."
        elif isinstance(exc, ValueError):
            # JSON parsing errors can contain response content; only expose our fixed validation messages.
            allowed = {
                "Set META_SYSTEM_USER_TOKEN, META_PAGE_ID and INSTAGRAM_USER_ID together in .env",
                "Set TOKEN_ENCRYPTION_KEY before importing Meta credentials",
                "Meta System User validation failed",
                "Page token or linked Instagram account does not match",
                "Meta Page/Instagram validation failed",
            }
            message = str(exc) if str(exc) in allowed else "Meta returned an invalid validation response"
        else:
            message = "Meta environment import failed. Check credentials and TOKEN_ENCRYPTION_KEY."
        for account in accounts:
            db.refresh(account)
            # Partial env config must not invalidate a working UI-managed connection.
            if complete or not account.credentials:
                account.validated_at = None
                account.auth_error = message
        alert(db, "meta_connection", message, f"meta-env:{digest(message)}:{now().date()}")
        db.commit()
        return False


def refresh_account(db, settings, platform, client=None, force=False):
    account = db.scalar(select(Account).where(Account.platform == platform).with_for_update()
                        .execution_options(populate_existing=True))
    if not account.credentials or platform not in OAUTH:
        return False
    if not force and account.expires_at and account.expires_at > now() + timedelta(minutes=15):
        return False
    try:
        creds = Vault(settings).decrypt(account.credentials)
        if not creds.get("refresh_token"):
            raise ValueError("No refresh token available; reconnect")
        if account.refresh_expires_at and account.refresh_expires_at <= now():
            raise ValueError("Refresh token expired; reconnect")
        payload = token_call(
            settings,
            platform,
            {"grant_type": "refresh_token", "refresh_token": creds["refresh_token"]},
            client,
        )
        store_tokens(db, settings, account, payload, refreshing=True)
        account.validated_at = now()
        db.commit()
        return True
    except Exception as exc:
        db.rollback()
        account = db.get(Account, platform)
        account.auth_error = "Token refresh failed; reconnect via Connections"
        account.paused = True
        alert(
            db,
            "auth_failure",
            f"{platform}: token refresh failed ({type(exc).__name__}); publishing paused",
            f"refresh:{platform}:{now().date()}",
        )
        db.commit()
        return False


def refresh_all(db, settings):
    social_oauth = [platform for platform in PLATFORMS if platform in OAUTH]
    for account in db.scalars(select(Account).where(Account.platform.in_(social_oauth))):
        platform = account.platform
        expiry = account.refresh_expires_at or account.expires_at
        # YouTube access is renewed every hour from a refresh token that has no end date, unless Google
        # reports one (an OAuth consent screen left in Testing ends it after seven days).
        if platform == "youtube" and not account.refresh_expires_at:
            expiry = None
        if expiry and expiry <= now() + timedelta(days=settings.expiry_alert_days):
            alert(
                db,
                "auth_expiry",
                f"{platform}: authorization expires {expiry.isoformat()} UTC; reconnect if needed",
                f"expiry:{platform}:{expiry.date()}:{now().date()}",
            )
            db.commit()
        if not account.auth_error:
            refresh_account(db, settings, platform)
