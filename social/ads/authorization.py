"""Encrypted member grants for paid advertising accounts."""

from datetime import timedelta

from ..connections import store_tokens, token_call
from ..db import now
from ..security import Vault
from .data import locked_policy
from .models import AdAuthorization
from .platforms import AD_OAUTH


def save_authorization(db, settings, payload, platform="linkedin_ads"):
    locked_policy(db)
    row = db.get(AdAuthorization, platform, populate_existing=True) or AdAuthorization(platform=platform)
    row.credentials, row.refresh_expires_at = "", None
    db.add(row)
    store_tokens(db, settings, row, payload)
    db.commit()
    return row


def advertiser_token(db, settings, client, network):
    if network == "chatgpt":
        token = settings.openai_ads_api_key.get_secret_value()
        if not token:
            raise ValueError("Set OPENAI_ADS_API_KEY from the advertiser's Ads Manager.")
        return token
    platform = network + "_ads"
    refresh(db, settings, client, platform)
    return access_token(db, settings, platform)


def access_token(db, settings, platform="linkedin_ads"):
    row = db.get(AdAuthorization, platform)
    if not row or not row.expires_at or row.expires_at <= now():
        raise ValueError(f"Connect {AD_OAUTH[platform]} in Ads Optimizer.")
    return Vault(settings).decrypt(row.credentials)["access_token"]


def refresh(db, settings, client, platform="linkedin_ads"):
    if platform == "linkedin_ads" and settings.ads_linkedin_token.get_secret_value():
        return
    renew_by = now() + (timedelta(days=2) if platform == "linkedin_ads" else timedelta(minutes=5))
    row = db.get(AdAuthorization, platform)
    if not row or (row.expires_at and row.expires_at > renew_by):
        return
    locked_policy(db)
    row = db.get(AdAuthorization, platform, populate_existing=True)
    if not row or (row.expires_at and row.expires_at > renew_by):
        return
    token = Vault(settings).decrypt(row.credentials).get("refresh_token")
    if not token or (row.refresh_expires_at and row.refresh_expires_at <= now()):
        raise ValueError(f"Reconnect {AD_OAUTH[platform]} to renew authorization.")
    result = token_call(settings, platform, {"grant_type": "refresh_token", "refresh_token": token}, client)
    store_tokens(db, settings, row, result, refreshing=True)
    # A rotated refresh token must survive a later reporting or budget-read failure.
    db.commit()
