"""Stage confirmed event placements in a provider's existing advertising hierarchy."""

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import select

from ..db import now
from ..models import Account, Control, MediaCampaign
from .data import Identifier, Input, LineInput, audit, locked_policy, register
from .events import event_flights
from .models import AdEvent, AdLine
from .providers import AdsAPI


class FlightInput(Input):
    event_id: Identifier
    campaign_id: str
    platform: str
    account: Identifier
    parent_id: Identifier
    venue_timezone: str
    geo_ids: dict[str, Identifier] = Field(default_factory=dict)
    industry_id: Identifier | None = None
    title_ids: dict[str, Identifier] = Field(default_factory=dict)


def prepare(db, spec, today):
    event = db.get(AdEvent, spec.event_id)
    if not event or not db.get(MediaCampaign, spec.campaign_id):
        raise ValueError("Select a confirmed event and a Studio campaign.")
    f = next((f for f in event_flights(db, today) if f["id"] == event.id), None)
    network = "meta" if spec.platform in ("facebook", "instagram") else spec.platform
    if not f or network not in f["targeting"] or not f["budget_cents"]:
        raise ValueError("This event needs confirmed dates, verified targeting and event funds.")
    try:
        zone = ZoneInfo(spec.venue_timezone)
    except (ValueError, KeyError):
        raise ValueError("Select the venue's IANA time zone.") from None
    start = datetime.combine(date.fromisoformat(f["start"]), time.min, zone)
    end = datetime.combine(date.fromisoformat(f["end"]) + timedelta(days=1), time.min, zone)
    # One envelope for the event, divided across its eligible networks.
    days = (end.date() - start.date()).days
    daily = f["budget_cents"] // (days * len(f["targeting"]))
    existing = sum(db.scalars(select(AdLine.daily_cents).where(AdLine.event_id == event.id, AdLine.deleted_at.is_(None))))
    if daily <= 0 or (existing + daily) * days > f["budget_cents"]:
        raise ValueError("This placement would exceed the event's available budget.")
    account = spec.account.removeprefix("act_") if network == "meta" else spec.account
    common = {
        "name": event.name[:150],
        "daily_cents": daily,
        "account": account,
        "network": network,
        "target": f["targeting"][network],
        "start": start.isoformat(),
        "end": end.isoformat(),
        "parent": spec.parent_id,
    }
    if network == "meta":
        g = common["target"]
        payload = {
            "name": event.name,
            "campaign_id": spec.parent_id,
            "daily_budget": daily,
            "status": "PAUSED",
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
            "billing_event": "IMPRESSIONS",
            "optimization_goal": "LINK_CLICKS",
            "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            "targeting": json.dumps(
                {
                    "geo_locations": {
                        "custom_locations": [
                            {
                                "latitude": g["latitude"],
                                "longitude": g["longitude"],
                                "radius": g["radius_miles"],
                                "distance_unit": "mile",
                            }
                        ]
                    },
                    "publisher_platforms": [spec.platform],
                }
            ),
        }
    elif network == "linkedin":
        g = common["target"]
        if (
            g["city"] not in spec.geo_ids
            or not spec.industry_id
            or set(spec.title_ids) != set(g["job_titles"])
        ):
            raise ValueError(
                "Match the confirmed city, industry and each job title to LinkedIn targeting IDs."
            )
        facets = [
            ("locations", ["urn:li:geo:" + spec.geo_ids[g["city"]]]),
            ("industries", ["urn:li:industry:" + spec.industry_id]),
            ("titles", ["urn:li:title:" + v for v in spec.title_ids.values()]),
        ]
        payload = {
            "name": event.name,
            "account": "urn:li:sponsoredAccount:" + account,
            "campaignGroup": "urn:li:sponsoredCampaignGroup:" + spec.parent_id,
            "type": "SPONSORED_UPDATES",
            "objectiveType": "WEBSITE_VISITS",
            "costType": "CPM",
            "optimizationTargetType": "MAX_CLICK",
            "dailyBudget": {"amount": format(Decimal(daily) / 100, ".2f"), "currencyCode": "USD"},
            "runSchedule": {"start": int(start.timestamp() * 1000), "end": int(end.timestamp() * 1000)},
            "targetingCriteria": {
                "include": {"and": [{"or": {"urn:li:adTargetingFacet:" + k: v}} for k, v in facets]}
            },
            "status": "PAUSED",
        }
    elif network == "x":
        payload = {
            "name": event.name,
            "funding_instrument_id": spec.parent_id,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
            "entity_status": "PAUSED",
            "daily_budget_amount_local_micro": daily * 10000,
            "total_budget_amount_local_micro": daily * days * 10000,
        }
    elif network == "tiktok":
        if set(spec.geo_ids) != set(common["target"]["postal_codes"]):
            raise ValueError("Resolve each confirmed venue zip code to its advertiser location ID.")
        # TikTok schedule strings use the advertiser time zone. Translate the venue's local midnights explicitly.
        payload = {
            "campaign_id": spec.parent_id,
            "advertiser_id": account,
            "adgroup_name": event.name,
            "location_ids": list(spec.geo_ids.values()),
            "placement_type": "PLACEMENT_TYPE_NORMAL",
            "placements": ["PLACEMENT_TIKTOK"],
            "promotion_type": "WEBSITE",
            "budget_mode": "BUDGET_MODE_DAY",
            "budget": daily / 100,
            "schedule_type": "SCHEDULE_START_END",
            "optimization_goal": "CLICK",
            "billing_event": "CPC",
            "bid_type": "BID_TYPE_NO_BID",
            "pacing": "PACING_MODE_SMOOTH",
            "operation_status": "DISABLE",
        }
    else:
        payload = {
            "name": event.name,
            "campaign_id": spec.parent_id,
            "budget_type": "DAILY",
            "budget_in_micro_currency": daily * 10000,
            "start_time": int(start.timestamp()),
            "end_time": int(end.timestamp()),
            "status": "PAUSED",
            "billable_event": "CLICKTHROUGH",
            "bid_strategy_type": "AUTOMATIC_BID",
            "targeting_spec": {"GEO": common["target"]["verified_geo_ids"]},
        }
    return common | {"payload": payload}


def stage(db, settings, spec, actor, client):
    state = locked_policy(db)
    today = now().date()
    if not (
        settings.ads_enabled
        and settings.ads_writes_enabled
        and state.mode == "managed"
        and state.event_cents
        and state.started
        and today >= state.started + timedelta(days=14)
    ) or (
        state.killed
        or db.get(Control, 1).killed
        or db.get(Account, spec.platform) is None
        or db.get(Account, spec.platform).paused
    ):
        raise ValueError("Event staging requires a funded, approved rollout with ad writes enabled.")
    plan = prepare(db, spec, today)
    event = db.get(AdEvent, spec.event_id)
    key = plan["network"]
    stages = event.details.get("placements", {})
    if key in stages:
        raise ValueError("A placement already exists or needs provider reconciliation.")
    # Persist before any remote mutation. A failed response cannot duplicate a funded placement.
    proposed = dict(
        platform=spec.platform, network=key, account=plan["account"], budget_id="pending", report_id="pending"
    )
    api = AdsAPI(db, settings, AdLine(**proposed), client)
    api.check_currency()
    payload = plan["payload"]
    if key == "tiktok":
        account = api.request(
            "GET", "/advertiser/info/", params={"advertiser_ids": json.dumps([spec.account])}
        )["list"][0]
        zone = ZoneInfo(account["timezone"])
        for field, when in (("schedule_start_time", "start"), ("schedule_end_time", "end")):
            payload[field] = datetime.fromisoformat(plan[when]).astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")
    event.details = event.details | {"placements": stages | {key: {"state": "sending", "plan": plan}}}
    audit(db, actor, "event_stage_claim", event.id, plan)
    db.commit()
    try:
        state = locked_policy(db)
        db.refresh(event)
        if (
            state.killed
            or db.get(Control, 1).killed
            or state.mode != "managed"
            or prepare(db, spec, today)["daily_cents"] != plan["daily_cents"]
        ):
            raise ValueError("Event approval changed.")
        report_id = None
        if key == "meta":
            remote = str(api.request("POST", "/act_" + plan["account"] + "/adsets", form=payload)["id"])
        elif key == "linkedin":
            remote = api.create_linkedin("/adAccounts/" + spec.account + "/adCampaigns", payload).rsplit(
                ":", 1
            )[-1]
        elif key == "x":
            path = f"/accounts/{spec.account}"
            remote = str(api.request("POST", path + "/campaigns", params=payload)["data"]["id"])
            group = api.request(
                "POST",
                path + "/line_items",
                params={
                    "campaign_id": remote,
                    "name": event.name,
                    "objective": "WEBSITE_CLICKS",
                    "product_type": "PROMOTED_TWEETS",
                    "placements": "ALL_ON_TWITTER",
                    "bid_type": "AUTO",
                    "entity_status": "PAUSED",
                },
            )
            report_id = str(group["data"]["id"])
            for location in plan["target"]["verified_geo_ids"]:
                api.request(
                    "POST",
                    path + "/targeting_criteria",
                    params={
                        "line_item_id": report_id,
                        "targeting_type": "LOCATION",
                        "targeting_value": location,
                    },
                )
        elif key == "tiktok":
            remote = str(api.request("POST", "/adgroup/create/", body=payload)["adgroup_id"])
        else:
            remote = str(
                api.request("POST", f"/ad_accounts/{spec.account}/ad_groups", body=[payload])["items"][0][
                    "data"
                ]["id"]
            )
        event.details = event.details | {
            "placements": event.details["placements"]
            | {key: {"state": "verifying", "remote": remote, "plan": plan}}
        }
        db.commit()
        locked_policy(db)
        row = register(
            db,
            LineInput(
                campaign_ids=[spec.campaign_id],
                platform=spec.platform,
                account=plan["account"],
                report_id=report_id or remote,
                budget_id=remote,
                daily_cents=plan["daily_cents"],
                currency="USD",
                pool="event",
                event_id=event.id,
                location=event.details.get("city") or event.details.get("venue") or event.name,
            ),
            actor,
        )
        verified = AdsAPI(db, settings, row, client)
        if verified.budget(row) != 0 or verified.budget(row, include_paused=True) != plan["daily_cents"]:
            raise ValueError("Provider did not confirm the paused placement.")
        row.active = False
        event.details = event.details | {
            "placements": event.details["placements"]
            | {key: {"state": "staged", "remote": remote, "line": row.id, "plan": plan}}
        }
        audit(db, actor, "event_staged", event.id, {"network": key, "line": row.id, "remote": remote})
        db.commit()
        return row
    except Exception:
        db.rollback()
        locked_policy(db)
        db.refresh(event)
        evidence = event.details["placements"][key] | {"state": "uncertain"}
        event.details = event.details | {"placements": event.details["placements"] | {key: evidence}}
        audit(db, actor, "event_stage_unverified", event.id, {"network": key})
        db.commit()
        raise ValueError("Check this placement in the ad account before continuing.") from None
