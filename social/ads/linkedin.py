"""Member-authorized LinkedIn Advertising access for reporting and campaign management."""

from datetime import timedelta

from ..connections import store_tokens, token_call
from ..db import now
from ..security import Vault
from .data import locked_policy
from .models import AdAuthorization

PLATFORM = "linkedin_ads"


def save_authorization(db, settings, payload):
    locked_policy(db)
    row = db.get(AdAuthorization, PLATFORM) or AdAuthorization(platform=PLATFORM)
    row.credentials, row.refresh_expires_at = "", None
    db.add(row)
    store_tokens(db, settings, row, payload)
    db.commit()
    return row


def access_token(db, settings):
    row = db.get(AdAuthorization, PLATFORM)
    if not row or not row.expires_at or row.expires_at <= now():
        raise ValueError("Connect LinkedIn Advertising in Ads optimizer.")
    return Vault(settings).decrypt(row.credentials)["access_token"]


def refresh(db, settings, client):
    if settings.ads_linkedin_token.get_secret_value():
        return
    renew_by = now() + timedelta(days=2)
    row = db.get(AdAuthorization, PLATFORM)
    if not row or (row.expires_at and row.expires_at > renew_by):
        return
    # Serialize rotating grants with reauthorization and other daily syncs on PostgreSQL and SQLite.
    locked_policy(db)
    row = db.get(AdAuthorization, PLATFORM, populate_existing=True)
    if not row or (row.expires_at and row.expires_at > renew_by):
        return
    token = Vault(settings).decrypt(row.credentials).get("refresh_token")
    if not token or (row.refresh_expires_at and row.refresh_expires_at <= now()):
        raise ValueError("Reconnect LinkedIn Advertising to renew member authorization.")
    result = token_call(settings, PLATFORM, {"grant_type": "refresh_token", "refresh_token": token}, client)
    store_tokens(db, settings, row, result, refreshing=True)
