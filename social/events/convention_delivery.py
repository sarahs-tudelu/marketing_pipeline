"""Schedule a reviewed Meta creative in an existing, USD awareness campaign."""

import json
import re
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select, update

from social.ads.models import AdCreative, AdLine
from social.ads.promotions.creative import paid_checks

from ..db import now
from ..facts import content_digest
from ..models import Account, Control, ConventionFlight, Post
from ..monitoring import alert
from ..storage import load_assets
from .convention_sources import fingerprint
from .conventions import listings, reviewable


def destination(settings):
    return "/".join(
        (settings.convention_meta_account_id, settings.convention_meta_campaign_id, settings.meta_page_id)
    )


def configured(settings):
    return bool(
        settings.auth_mode != "dev"
        and settings.paid_meta_token()
        and all(
            re.fullmatch(r"[1-9][0-9]*", v)
            for v in (
                settings.convention_meta_account_id,
                settings.convention_meta_campaign_id,
                settings.meta_page_id,
            )
        )
    )


class MetaRejection(ValueError):
    pass


def request(client, settings, method, path, **kwargs):
    r = client.request(
        method,
        f"https://graph.facebook.com/{settings.meta_api_version}/{path}",
        headers={"Authorization": "Bearer " + settings.paid_meta_token()},
        **kwargs,
    )
    if r.status_code != 200:
        message = f"Meta returned HTTP {r.status_code}"
        error = ValueError
        try:
            code = int(r.json()["error"]["code"])
            message += f" (code {code})"
            if 400 <= r.status_code < 500 and r.status_code != 408:
                error = MetaRejection
        except (ValueError, KeyError, TypeError):
            pass
        raise error(message + ".")
    data = r.json()
    if not isinstance(data, dict) or data.get("error"):
        raise ValueError("Meta returned an unrecognized response.")
    return data


def permitted(db, settings):
    if not configured(settings):
        raise ValueError(
            "Configure the Meta ad account, campaign, Page and ads token with Studio authentication."
        )
    if db.get(Control, 1, populate_existing=True).killed or db.scalar(
        select(Account.platform).where(
            Account.platform.in_(["facebook", "instagram"]), Account.paused.is_(True)
        )
    ):
        raise ValueError("Resume publishing and the Meta platforms before scheduling paid delivery.")


def studio_creatives(settings):
    query = (
        select(AdCreative, Post, AdLine)
        .join(Post, Post.id == AdCreative.post_id)
        .join(AdLine, AdLine.id == AdCreative.line_id)
        .where(AdLine.network == "meta", AdLine.pool == "core", AdLine.deleted_at.is_(None), AdCreative.status == "created_paused",
               AdCreative.evidence["review_mode"].as_string() == "live", Post.status != "deleted")
        .order_by(Post.created_at.desc(), AdCreative.id)
    )
    if settings.convention_meta_account_id:
        query = query.where(AdLine.account == settings.convention_meta_account_id)
    return query


def reviewed_creative(db, settings, client, key):
    result = db.execute(studio_creatives(settings).where(AdCreative.id == key)).first()
    if not result:
        raise ValueError("Choose a reviewed Studio ad for this Meta account.")
    row, post, line = result
    assets = load_assets(db, post.asset_ids)
    if (not assets or any(a is None or a.demo_only for a in assets)
            or content_digest(post, assets) != row.evidence.get("digest")
            or paid_checks(db, post, line, assets)):
        raise ValueError("The Studio content or its paid-use rights changed. Review the ad again.")
    creative_id = row.evidence.get("meta_creative_id")
    if not creative_id:
        # Older Studio placements stored the ad ID. Resolve its creative once from the same account.
        if not configured(settings):
            raise ValueError("Connect the Meta account to look up this Studio ad.")
        remote = request(client, settings, "GET", row.remote_id, params={"fields": "account_id,creative"})
        if str(remote.get("account_id")) != line.account:
            raise ValueError("The Studio ad belongs to another Meta account.")
        creative_id = remote_id(remote.get("creative") or {})
        row.evidence = row.evidence | {"meta_creative_id": creative_id}
    return str(creative_id), post.id


def preflight(client, settings, plan):
    account_id = settings.convention_meta_account_id
    account = request(
        client, settings, "GET", "act_" + account_id, params={"fields": "currency,account_status"}
    )
    if account.get("currency") != "USD" or account.get("account_status") != 1:
        raise ValueError("Select an active Meta ad account billed in USD.")
    campaign = request(
        client,
        settings,
        "GET",
        settings.convention_meta_campaign_id,
        params={
            "fields": "account_id,objective,effective_status,lifetime_budget,daily_budget,is_adset_budget_sharing_enabled"
        },
    )
    if (
        campaign.get("account_id") != account_id
        or campaign.get("objective") != "OUTCOME_AWARENESS"
        or campaign.get("effective_status") != "ACTIVE"
        or int(campaign.get("daily_budget") or 0)
        or int(campaign.get("lifetime_budget") or 0)
        or campaign.get("is_adset_budget_sharing_enabled") is not False
    ):
        raise ValueError(
            "Select an active awareness campaign in this account with ad-set budgets and budget sharing off."
        )
    creative = request(
        client, settings, "GET", plan["creative_id"], params={"fields": "id,account_id,status"}
    )
    if creative.get("account_id") != account_id or creative.get("status") != "ACTIVE":
        raise ValueError("Select an active ad creative belonging to the configured account.")


def remote_id(data):
    value = str(data.get("id", ""))
    if not re.fullmatch(r"[1-9][0-9]{0,39}", value):
        raise ValueError("Meta did not return a placement ID.")
    return value


def adset(settings, flight):
    plan = flight.plan
    start = max(datetime.fromisoformat(plan["start"]), now().replace(tzinfo=UTC) + timedelta(minutes=2))
    end = datetime.fromisoformat(plan["end"])
    if start >= end:
        raise ValueError("The convention’s delivery window has ended.")
    return {
        "name": f"{flight.event['name']} · {flight.event['starts']} · {flight.event_id}",
        "campaign_id": settings.convention_meta_campaign_id,
        "status": "PAUSED",
        "start_time": start.isoformat(timespec="seconds"),
        "end_time": end.isoformat(timespec="seconds"),
        "lifetime_budget": plan["budget_cents"],
        "billing_event": "IMPRESSIONS",
        "optimization_goal": "REACH",
        "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
        "promoted_object": json.dumps({"page_id": settings.meta_page_id}),
        "targeting": json.dumps(
            {
                "geo_locations": {
                    "custom_locations": [
                        {
                            "latitude": plan["latitude"],
                            "longitude": plan["longitude"],
                            "radius": plan["radius"],
                            "distance_unit": "mile",
                        }
                    ]
                },
                "publisher_platforms": ["facebook", "instagram"],
            }
        ),
    }


def verify(client, settings, flight, sent):
    row = request(
        client,
        settings,
        "GET",
        flight.adset_id,
        params={
            "fields": "campaign_id,status,start_time,end_time,lifetime_budget,targeting",
        },
    )
    child = request(client, settings, "GET", flight.ad_id, params={"fields": "adset_id,creative,status"})
    target = row["targeting"]
    geo = target["geo_locations"]
    pins = geo.get("custom_locations", [])
    match = (
        len(pins) == 1
        and not (set(geo) - {"custom_locations", "location_types"})
        and abs(float(pins[0]["latitude"]) - flight.plan["latitude"]) < 0.0001
        and abs(float(pins[0]["longitude"]) - flight.plan["longitude"]) < 0.0001
        and float(pins[0]["radius"]) == flight.plan["radius"]
        and pins[0]["distance_unit"] == "mile"
    )
    if not (
        match
        and row["campaign_id"] == sent["campaign_id"]
        and row["status"] == "PAUSED"
        and int(row["lifetime_budget"]) == sent["lifetime_budget"]
        and all(
            datetime.fromisoformat(row[k]) == datetime.fromisoformat(sent[k])
            for k in ("start_time", "end_time")
        )
        and set(target["publisher_platforms"]) == {"facebook", "instagram"}
        and child["adset_id"] == flight.adset_id
        and child["status"] == "ACTIVE"
        and child["creative"]["id"] == flight.plan["creative_id"]
    ):
        raise ValueError("Meta’s saved placement differs from the reviewed flight.")


def schedule(db, settings, client, key, revision, actor):
    permitted(db, settings)
    flight = db.get(ConventionFlight, key)
    if not flight or flight.state != "draft" or flight.revision != revision:
        raise ValueError("Reload the current flight before scheduling.")
    digest = fingerprint(flight.event)
    reviewable(db, key, digest)
    if not flight.plan.get("studio_creative_id"):
        raise ValueError("Select a staged Studio ad and save the flight before scheduling.")
    creative_id, _ = reviewed_creative(db, settings, client, flight.plan["studio_creative_id"])
    if creative_id != flight.plan["creative_id"]:
        raise ValueError("The selected Studio creative changed. Save the flight again.")
    payload = adset(settings, flight)
    preflight(client, settings, flight.plan)
    # Only one request may cross the remote-write boundary for this reviewed revision.
    claimed = db.execute(
        update(ConventionFlight)
        .where(
            ConventionFlight.event_id == key,
            ConventionFlight.state == "draft",
            ConventionFlight.revision == revision,
        )
        .values(
            state="submitting",
            plan=flight.plan | {"destination": destination(settings)},
            revision=revision + 1,
            updated_at=now(),
            actor=actor,
            detail="Submission started. Check Ads Manager before retrying an interrupted request.",
        )
    )
    if not claimed.rowcount:
        raise ValueError("This flight has already changed.")
    db.commit()
    path = "act_" + settings.convention_meta_account_id
    try:
        flight.adset_id = remote_id(request(client, settings, "POST", path + "/adsets", data=payload))
        db.commit()
        flight.ad_id = remote_id(
            request(
                client,
                settings,
                "POST",
                path + "/ads",
                data={
                    "name": payload["name"],
                    "adset_id": flight.adset_id,
                    "status": "ACTIVE",
                    "creative": json.dumps({"creative_id": flight.plan["creative_id"]}),
                },
            )
        )
        db.commit()
        verify(client, settings, flight, payload)
        db.expire_all()
        permitted(db, settings)
        reviewable(db, key, digest)
        if (
            request(client, settings, "POST", flight.adset_id, data={"status": "ACTIVE"}).get("success")
            is not True
        ):
            raise ValueError("Meta did not confirm activation.")
    except (ValueError, KeyError, TypeError, httpx.HTTPError) as exc:
        # A timeout can follow a successful write. Keep every known ID and never issue another create.
        flight.state = "draft" if isinstance(exc, MetaRejection) and not flight.adset_id else "needs_review"
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        flight.detail = f"{detail[:180]} Check the placement in Meta Ads Manager."
        db.commit()
        raise ValueError(flight.detail) from None
    flight.state, flight.detail, flight.updated_at = (
        "scheduled",
        "Meta accepted the delivery schedule.",
        now(),
    )
    db.commit()


def pause(db, settings, client, key, revision, actor, reason="Paused in Meta."):
    flight = db.get(ConventionFlight, key)
    if not configured(settings) or not flight or not flight.adset_id:
        raise ValueError("A configured Meta account and saved ad set are required.")
    claimed = db.execute(
        update(ConventionFlight)
        .where(
            ConventionFlight.event_id == key,
            ConventionFlight.state.in_(["scheduled", "needs_review"]),
            ConventionFlight.revision == revision,
        )
        .values(revision=revision + 1)
    )
    if not claimed.rowcount:
        raise ValueError("Reload the current placement before pausing.")
    # Pausing a known ad set is idempotent even if the response is lost.
    if (
        request(client, settings, "POST", flight.adset_id, data={"status": "PAUSED"}).get("success")
        is not True
    ):
        raise ValueError("Meta did not confirm the pause. Check Ads Manager.")
    flight.state, flight.detail, flight.actor, flight.updated_at = "paused", reason, actor, now()
    db.commit()


def check_schedules(db, settings, client):
    events, sources = listings(db)
    rows = db.scalars(select(ConventionFlight).where(ConventionFlight.state == "scheduled")).all()
    for flight in rows:
        if datetime.fromisoformat(flight.plan["end"]) <= now().replace(tzinfo=UTC):
            continue
        source = sources.get(flight.event["source"])
        event = events.get(flight.event_id)
        if source and not source.error and event == flight.event:
            continue
        reason = "The organizer calendar could not be verified. Check the scheduled ad in Studio."
        if source and not source.error:
            reason = "The organizer changed or removed the listing. Review the placement in Meta."
            try:
                pause(
                    db,
                    settings,
                    client,
                    flight.event_id,
                    flight.revision,
                    "calendar scan",
                    "Paused in Meta after the organizer listing changed.",
                )
            except (ValueError, httpx.HTTPError):
                db.rollback()
                reason += " Meta has not confirmed a pause."
        alert(
            db,
            "convention_flight",
            f"{flight.event['name']}: {reason}",
            f"convention:{flight.event_id}:{now().date()}:{flight.state}",
        )
        db.commit()
