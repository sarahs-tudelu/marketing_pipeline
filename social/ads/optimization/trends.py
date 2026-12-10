"""Dated creative research from official platform feeds and operator observations."""

import json
from datetime import timedelta

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import func, select

from social.models import Account
from social.security import Vault

from ..data import audit
from ..events import signal_id
from ..models import AdLine, AdSignal


def record_signal(db, source, value, day, *, key=None):
    value = value.strip()[:1500]
    if value:
        db.merge(AdSignal(id=signal_id(source, key or value), source=source, signal=value, observed=day))


def recent_signals(db, today):
    # Give every feed space even if an advertiser returns many observations on the same day.
    rank = func.row_number().over(
        partition_by=AdSignal.source, order_by=(AdSignal.observed.desc(), AdSignal.id)
    )
    rows = db.scalars(
        select(AdSignal)
        .where(AdSignal.observed.between(today - timedelta(days=30), today))
        .order_by(rank, AdSignal.observed.desc(), AdSignal.id)
        .limit(100)
    )
    return [dict(id=r.id, source=r.source, signal=r.signal, observed=r.observed.isoformat()) for r in rows]


def trends(db, settings, client, today):
    def read(source, url, headers, params, *, tiktok=False):
        try:
            response = client.get(url, headers=headers, params=params)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or "error" in payload:
                raise ValueError("Provider returned an error")
            if tiktok:
                if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
                    raise ValueError("TikTok returned an error")
                rows = payload["data"].get("list")
            else:
                rows = payload.get("trends", payload.get("data"))
            if not isinstance(rows, list):
                raise ValueError("Expected a list of trend observations")
            return [row for row in rows if isinstance(row, dict)]
        except (httpx.HTTPError, ValueError) as exc:
            details = {"error": type(exc).__name__}
            if isinstance(exc, httpx.HTTPStatusError):
                details["http"] = exc.response.status_code
            audit(db, "worker", "trend_read_failed", source, details)
            return []

    for platform in ("pinterest", "x"):
        account = db.get(Account, platform)
        token = settings.ads_pinterest_token.get_secret_value() if platform == "pinterest" else ""
        if not token and account and account.credentials:
            try:
                token = Vault(settings).decrypt(account.credentials).get("access_token")
            except (InvalidToken, ValueError) as exc:
                audit(db, "worker", "trend_read_failed", platform, {"error": type(exc).__name__})
                continue
        if platform == "pinterest":
            url = f"https://api.pinterest.com/{settings.ads_pinterest_version}/trends/keywords/US/top/growing"
            params = {"limit": 20}
        else:
            url = "https://api.x.com/2/trends/by/woeid/23424977"
            params = {"max_trends": 20}
        if token:
            for row in read(platform, url, {"Authorization": "Bearer " + token}, params):
                record_signal(db, platform, row.get("keyword") or row.get("trend_name") or "", today)

    accounts = select(AdLine.account).where(AdLine.deleted_at.is_(None)).distinct().order_by(AdLine.account)
    advertiser = settings.ads_tiktok_trend_advertiser_id or db.scalar(
        accounts.where(AdLine.network == "tiktok")
    )
    if advertiser and (token := settings.ads_tiktok_token.get_secret_value()):
        source = "TikTok · US trending hashtags"
        data = read(
            source,
            f"https://business-api.tiktok.com/open_api/{settings.ads_tiktok_version}/discovery/trending_list/",
            {"Access-Token": token},
            {
                "advertiser_id": advertiser,
                "discovery_type": "HASHTAG",
                "country_code": "US",
                "date_range": "7DAY",
            },
            tiktok=True,
        )
        for rank, row in enumerate(data[:20], start=1):
            if name := row.get("hashtag_name"):
                record_signal(
                    db,
                    source,
                    f"#{name.lstrip('#')}, rank {row.get('rank_position') or rank} "
                    "in the US seven-day trending list",
                    today,
                    key=str(row.get("hashtag_id") or name),
                )

    graph = f"https://graph.facebook.com/{settings.meta_api_version}"
    if token := settings.paid_meta_token():
        source = "Meta · own ad performance"
        start, end = today - timedelta(days=7), today - timedelta(days=1)
        prior = start - timedelta(days=7)
        windows = [
            {"since": str(prior), "until": str(start - timedelta(days=1))},
            {"since": str(start), "until": str(end)},
        ]
        meta_accounts = db.scalars(accounts.where(AdLine.network == "meta"))
        for account in dict.fromkeys(value.removeprefix("act_") for value in meta_accounts):
            data = read(
                source,
                f"{graph}/act_{account}/insights",
                {"Authorization": "Bearer " + token},
                {
                    "level": "ad",
                    "fields": "ad_id,ad_name,date_start,impressions,clicks",
                    "limit": 100,
                    "time_ranges": json.dumps(windows),
                },
            )
            measured = {}
            for row in data:
                views, clicks = str(row.get("impressions", "")), str(row.get("clicks", ""))
                if row.get("ad_id") and views.isdecimal() and clicks.isdecimal() and int(views) > 0:
                    measured[(row["ad_id"], row.get("date_start"))] = (
                        row.get("ad_name"),
                        int(views),
                        int(clicks),
                    )
            for (ad_id, since), (name, views, clicks) in measured.items():
                if since != str(start):
                    continue
                observation = f"{name or ad_id} ({ad_id}), {start} to {end}: {views} impressions, {clicks} clicks, {clicks / views:.2%} CTR"
                if before := measured.get((ad_id, str(prior))):
                    observation += (
                        f"; previous seven days {before[2] / before[1]:.2%} CTR on {before[1]} impressions"
                    )
                record_signal(db, source, observation, today, key=f"{account}/{ad_id}")

    if token := settings.meta_ad_library_token.get_secret_value():
        country = settings.ads_meta_trend_country.upper()
        source = f"Meta Ad Library · {country}"
        for term in dict.fromkeys(t.strip() for t in settings.ads_meta_trend_terms.split(",") if t.strip()):
            data = read(
                source,
                f"{graph}/ads_archive",
                {"Authorization": "Bearer " + token},
                {
                    "ad_type": "ALL",
                    "ad_active_status": "ACTIVE",
                    "ad_reached_countries": json.dumps([country]),
                    "ad_delivery_date_min": str(today - timedelta(days=7)),
                    "search_terms": term,
                    "limit": 10,
                    "fields": "id,ad_creative_link_titles,publisher_platforms",
                },
            )
            for row in data:
                if row.get("id") and row.get("ad_creative_link_titles"):
                    record_signal(
                        db,
                        source,
                        f"Ad {row['id']} matched {term!r} on "
                        f"{', '.join(row.get('publisher_platforms') or ['Meta'])}. "
                        f"Observed headline: {row['ad_creative_link_titles'][0]}",
                        today,
                        key=str(row["id"]),
                    )
