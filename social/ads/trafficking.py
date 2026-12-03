"""Build ad-only creatives using reviewed Studio media and advertiser-scoped media identities."""

import base64
import json
from datetime import timedelta
from urllib.parse import quote, urlencode

from sqlalchemy import select

from ..db import now
from ..facts import Facts, active, headline
from ..models import Account, FactSheet
from ..storage import load_assets, storage
from .data import tracking
from .events import event_flights
from .models import AdExperiment, AdLine
from .providers import MetaRequestRejected


def flight(db, p, line):
    tags = p.style_tags or {}
    if line.pool == "core" and p.ad_only and tags.get("studio_ad"):
        return {"pool": "core", "line_id": line.id, "daily_budget_cents": line.daily_cents}
    if line.pool == "event" and tags.get("event_id") == line.event_id:
        f = next((f for f in event_flights(db, now().date()) if f["id"] == line.event_id), None)
        if not f or line.network not in f["targeting"] or not f["budget_cents"]:
            raise ValueError("The event needs a funded, confirmed flight and verified platform targeting.")
        lines = db.scalars(select(AdLine).where(AdLine.event_id == line.event_id)).all()
        from datetime import date

        days = (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days + 1
        if sum(r.daily_cents for r in lines) * days > f["budget_cents"]:
            raise ValueError("The registered event lines exceed the total flight budget.")
        return f
    if line.pool == "test" and tags.get("experiment_id"):
        e = db.get(AdExperiment, tags["experiment_id"])
        if e and e.status == "running" and now().date() <= e.starts + timedelta(days=13):
            for arm in ("control", "variant"):
                if e.arms.get(arm) == p.id and e.arms.get(arm + "_line") == line.id:
                    return {
                        "start": str(e.starts),
                        "end": str(e.starts + timedelta(days=13)),
                        "budget_cents": e.cap_cents // 2,
                        "audience": e.arms["audience"],
                    }
    raise ValueError("This paid draft needs a matching event or experiment flight.")


def destination(db, p, line, row):
    facts = Facts.model_validate(db.get(FactSheet, p.facts_id).document)
    urls = [
        f.url for f in facts.facts if f.id in p.fact_ids and f.url and active(f, now())
    ] or facts.canonical_urls
    if not urls:
        raise ValueError("Select a current approved destination in the Studio facts.")
    return tracking(line, urls[0], row.id)


def checked_media(asset, line):
    record = (asset.tags.get("ads_media") or {}).get(line.network, {}).get(line.account, {})
    if record.get("checksum") != asset.checksum or not record.get("id"):
        raise ValueError("Link the advertiser's uploaded media ID to this exact Studio asset checksum.")
    return str(record["id"])


def dark_payload(db, settings, api, row, line, p, *, meta_video=None):
    assets = load_assets(db, p.asset_ids)
    if len(assets) != 1:
        raise ValueError("This ad format needs a single reviewed image or video.")
    a = assets[0]
    url = destination(db, p, line, row)
    image = a.media["mime"].startswith("image/")
    title = headline(p.parts)
    button = {"type": "LEARN_MORE", "value": {"link": url}}
    if line.network == "meta":
        story = {"page_id": db.get(Account, "facebook").external_id or settings.meta_page_id}
        if p.platform == "instagram":
            story["instagram_user_id"] = (
                db.get(Account, "instagram").external_id or settings.instagram_user_id
            )
        if image:
            result = api.request(
                "POST",
                "/act_" + line.account + "/adimages",
                form={"bytes": base64.b64encode(storage(settings).read(a.storage_key)).decode()},
            )
            [image_data] = result["images"].values()
            story["link_data"] = {
                "message": p.caption, "image_hash": image_data["hash"], "link": url, "call_to_action": button,
            } | ({"name": title} if title else {})
        else:
            story["video_data"] = {
                **(meta_video or {"video_id": checked_media(a, line)}),
                "message": p.caption,
                "call_to_action": button,
            } | ({"title": title} if title else {})
        return {"object_story_spec": json.dumps(story)}
    if p.platform == "linkedin":
        org = db.get(Account, p.platform).external_id or settings.linkedin_organization_id
        author = org if org.startswith("urn:li:organization:") else "urn:li:organization:" + org
        return {
            "inlineContent": {
                "post": {
                    "author": author,
                    "commentary": p.caption + "\n" + url,
                    "visibility": "PUBLIC",
                    "lifecycleState": "PUBLISHED",
                    "distribution": {"feedDistribution": "NONE"},
                    "adContext": {
                        "dscAdAccount": "urn:li:sponsoredAccount:" + line.account,
                        "dscStatus": "ACTIVE",
                    },
                    "content": {"media": {"id": checked_media(a, line)}},
                }
            }
        }
    if p.platform == "x":
        tweet = api.request(
            "POST",
            f"/accounts/{line.account}/tweet",
            params={"text": p.caption + " " + url, "media_ids": checked_media(a, line), "nullcast": "true"},
        )
        return {"tweet_ids": str(tweet["data"]["id_str"]), "line_item_id": line.report_id}
    if p.platform == "pinterest":
        source = (
            {
                "source_type": "image_base64",
                "content_type": a.media["mime"],
                "data": base64.b64encode(storage(settings).read(a.storage_key)).decode(),
            }
            if image
            else {"source_type": "video_id", "media_id": checked_media(a, line)}
        )
        pin = api.request(
            "POST",
            "/pins",
            body={"is_removable": True, "description": p.caption, "link": url, "media_source": source}
            | ({"title": title} if title else {}),
        )
        return {"pin_id": str(pin["id"]), "ad_group_id": line.report_id, "destination_url": url}
    return (
        {
            "ad_text": p.caption,
            "landing_page_url": url,
            "identity_type": "CUSTOMIZED_USER",
            "image_ids": [checked_media(a, line)],
        }
        if image
        else {
            "ad_text": p.caption,
            "landing_page_url": url,
            "identity_type": "CUSTOMIZED_USER",
            "video_id": checked_media(a, line),
        }
    )


def verify_x_parent(api, line):
    r = api.request("GET", f"/accounts/{line.account}/line_items/{line.report_id}")["data"]
    if r.get("entity_status") != "PAUSED" or str(r.get("campaign_id")) != line.budget_id:
        raise ValueError("Stage X creative in a paused line item belonging to the registered campaign.")


def create_paused(db, settings, row, api, p, line, payload):
    if line.network == "meta":
        path = "/act_" + line.account.removeprefix("act_")
        tags = urlencode(
            {
                "utm_source": p.platform,
                "utm_medium": "paid_social",
                "utm_campaign": line.id,
                "utm_content": row.id,
            }
        )
        creative_id = row.evidence.get("meta_creative_id")
        if not creative_id:
            creative = api.request(
                "POST", path + "/adcreatives", form={"name": row.id, "url_tags": tags, **payload}
            )
            creative_id = str(creative["id"])
        row.evidence = row.evidence | {"meta_creative_id": creative_id, "meta_stage": "creating_ad"}
        db.commit()  # Keep the creative ID when a response to ad creation is lost.
        try:
            r = api.request(
                "POST", path + "/ads",
                form={"name": row.id, "adset_id": line.budget_id,
                      "creative": json.dumps({"creative_id": creative_id}), "status": "PAUSED"},
            )
        except MetaRequestRejected:
            row.evidence = row.evidence | {"meta_stage": "rejected"}
            db.commit()
            raise
        return str(r["id"])
    if line.network == "pinterest":
        assets = load_assets(db, p.asset_ids)
        kind = "VIDEO" if assets[0].media["mime"].startswith("video/") else "REGULAR"
        r = api.request(
            "POST",
            f"/ad_accounts/{line.account}/ads",
            body=[payload | {"name": row.id, "creative_type": kind, "status": "PAUSED"}],
        )
        return str(r["items"][0]["data"]["id"])
    if line.network == "linkedin":
        path = f"/adAccounts/{line.account}/creatives"
        body = payload | {
            "campaign": "urn:li:sponsoredCampaign:" + line.budget_id,
            "intendedStatus": "PAUSED",
            "name": row.id,
        }
        return api.create_linkedin(path, body)
    if line.network == "x":
        verify_x_parent(api, line)
        path = f"/accounts/{line.account}/promoted_tweets"
        r = api.request("POST", path, params=payload)
        remote = str(r["data"][0]["id"])
        if r["data"][0]["entity_status"] != "PAUSED":
            api.request("PUT", path + "/" + remote, params={"entity_status": "PAUSED"})
        return remote
    identity = settings.ads_tiktok_identity_id
    if not identity:
        raise ValueError("Configure the TikTok advertiser's authorized creative identity.")
    r = api.request(
        "POST",
        "/ad/create/",
        body={
            "advertiser_id": line.account,
            "adgroup_id": line.report_id,
            "creatives": [
                payload | {"ad_name": row.id, "identity_id": identity, "operation_status": "DISABLE"}
            ],
        },
    )
    return str(r["ad_ids"][0])


def read_creative(api, line, remote):
    if line.network == "meta":
        r = api.request("GET", "/" + remote, params={"fields": "id,status,effective_status"})
        return r["status"] == "PAUSED", r.get("effective_status", r["status"])
    if line.network == "pinterest":
        r = api.request("GET", f"/ad_accounts/{line.account}/ads/{remote}")
        return r["status"] == "PAUSED", r.get("review_status", r["status"])
    if line.network == "linkedin":
        r = api.request("GET", f"/adAccounts/{line.account}/creatives/" + quote(remote, safe=""))
        return r["intendedStatus"] == "PAUSED", r.get("review", {}).get("status", r["intendedStatus"])
    if line.network == "x":
        r = api.request("GET", f"/accounts/{line.account}/promoted_tweets/{remote}")["data"]
        return r["entity_status"] == "PAUSED", r["entity_status"]
    rows = api.request(
        "GET",
        "/ad/get/",
        params={"advertiser_id": line.account, "filtering": json.dumps({"ad_ids": [remote]})},
    )["list"]
    r = next(x for x in rows if str(x["ad_id"]) == remote)
    return r["operation_status"] == "DISABLE", r.get("secondary_status", r["operation_status"])
