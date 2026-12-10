"""Build ad-only creatives using reviewed Studio media and advertiser-scoped media identities."""

import base64
import json
from datetime import timedelta
from urllib.parse import quote, urlencode

from sqlalchemy import select

from social.db import now
from social.facts import Facts, active, content_digest, headline
from social.models import Account, FactSheet, RequestRecord
from social.storage import load_assets, storage

from ..data import locked_policy, require_registered, tracking
from ..events import event_flights
from ..models import AdExperiment, AdLine
from ..providers import MetaRequestRejected


def flight(db, p, line):
    tags = p.style_tags or {}
    if line.pool == "core" and p.ad_only and tags.get("studio_ad"):
        return {"pool": "core", "line_id": line.id, "daily_budget_cents": line.daily_cents}
    if line.pool == "core" and tags.get("experiment_id"):
        from .creative import winning_ad

        e = db.get(AdExperiment, tags["experiment_id"])
        # A winning ad, or the ad on a winning test line, runs on core lines once the experiment is promoted.
        if e and (e.arms.get("promoted") or {}).get("at") and (winning_ad(db, p) or line.id == e.arms["promoted"].get(
                "line")):
            return {"pool": "core", "line_id": line.id, "daily_budget_cents": line.daily_cents}
    if line.pool == "event" and tags.get("event_id") == line.event_id:
        f = next((f for f in event_flights(db, now().date()) if f["id"] == line.event_id), None)
        if not f or line.network not in f["targeting"] or not f["budget_cents"]:
            raise ValueError("The event needs a funded, confirmed flight and verified platform targeting.")
        lines = db.scalars(select(AdLine).where(AdLine.event_id == line.event_id, AdLine.deleted_at.is_(None))).all()
        from datetime import date

        days = (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days + 1
        if sum(r.daily_cents for r in lines) * days > f["budget_cents"]:
            raise ValueError("The registered event lines exceed the total flight budget.")
        return f
    if line.pool == "test" and tags.get("experiment_id"):
        from ..limits import stop_reason

        e = db.get(AdExperiment, tags["experiment_id"])
        if e and e.status == "running" and now().date() <= e.starts + timedelta(days=13):
            for arm in ("control", "variant"):
                if e.arms.get(arm) == p.id and e.arms.get(arm + "_line") == line.id:
                    if reason := stop_reason(db, line, now().date()):
                        raise ValueError(reason)
                    return {
                        "start": str(e.starts),
                        "end": str(e.starts + timedelta(days=13)),
                        "budget_cents": e.cap_cents // 2,
                        "audience": e.arms["audience"],
                    }
    raise ValueError("This paid draft needs a matching event or experiment flight.")


def landing_page(facts, fact_ids, at):
    for fact in facts.facts:
        if fact.id in fact_ids and fact.url and active(fact, at):
            return fact.url
    return next(iter(facts.canonical_urls), "")


def destination(db, p, line, row):
    facts = Facts.model_validate(db.get(FactSheet, p.facts_id).document)
    url = landing_page(facts, p.fact_ids, now())
    if not url:
        raise ValueError("Select a current approved destination in the Studio facts.")
    return tracking(line, url, row.id)


def checked_media(asset, line):
    record = (asset.tags.get("ads_media") or {}).get(line.network, {}).get(line.account, {})
    if record.get("checksum") != asset.checksum or not record.get("id"):
        raise ValueError("Link the advertiser's uploaded media ID to this exact Studio asset checksum.")
    return str(record["id"])


def promotion_media(db, settings, api, line, source, asset):
    """Reuse advertiser media or the media actually attached to this live, single-asset post."""
    linked = (asset.tags.get("ads_media") or {}).get(line.network, {}).get(line.account, {})
    if linked.get("id") and linked.get("checksum") == asset.checksum:
        return str(linked["id"])
    if line.network == "tiktok":
        url = storage(settings).url(asset.storage_key)
        if not url.startswith("https://"):
            raise ValueError("Set MEDIA_BASE_URL to a public HTTPS origin for the TikTok ad upload.")
        kind = "image" if asset.media["mime"].startswith("image/") else "video"
        uploaded = api.request("POST", f"/file/{kind}/ad/upload/", multipart={
            "advertiser_id": line.account, "upload_type": "UPLOAD_BY_URL", kind + "_url": url,
        })
        if isinstance(uploaded, list) and len(uploaded) == 1:
            uploaded = uploaded[0]
        if isinstance(uploaded, dict) and uploaded.get(kind + "_id"):
            return str(uploaded[kind + "_id"])
        raise ValueError("TikTok did not confirm the advertiser media upload.")
    record = db.scalar(select(RequestRecord).where(RequestRecord.post_id == source.id,
                       RequestRecord.step == "publish", RequestRecord.state == "done", RequestRecord.dry_run.is_(False)))
    if record and source.asset_ids == [asset.id] and source.approved_digest == content_digest(source, [asset]):
        body = record.request.get("json") or {}
        if line.network == "linkedin":
            media = body.get("content", {}).get("media", {}).get("id", "")
            if media.startswith(("urn:li:image:", "urn:li:video:")):
                return media
        if line.network == "x":
            ids = body.get("media", {}).get("media_ids", [])
            if len(ids) == 1 and str(ids[0]).isdigit():
                return str(ids[0])
        if line.network == "pinterest":
            media = body.get("media_source", {}).get("media_id", "")
            if str(media).isdigit():
                return str(media)
    return checked_media(asset, line)


def dark_payload(db, settings, api, row, line, p, *, meta_video=None, media_id=None):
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
                    "contentLandingPage": url,
                    "contentCallToActionLabel": "LEARN_MORE",
                    "visibility": "PUBLIC",
                    "lifecycleState": "PUBLISHED",
                    "distribution": {"feedDistribution": "NONE"},
                    "adContext": {
                        "dscAdAccount": "urn:li:sponsoredAccount:" + line.account,
                        "dscStatus": "ACTIVE",
                    },
                    "content": {"media": {"id": media_id or checked_media(a, line)}},
                }
            }
        }
    if p.platform == "x":
        tweet = api.request(
            "POST",
            f"/accounts/{line.account}/tweet",
            params={"text": p.caption + " " + url, "media_ids": media_id or checked_media(a, line), "nullcast": "true"},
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
            else {"source_type": "video_id", "media_id": media_id or checked_media(a, line), "cover_image_key_frame_time": 0}
        )
        pin = api.request(
            "POST",
            "/pins",
            params={"ad_account_id": line.account},
            body={"is_removable": True, "description": p.caption, "link": url, "media_source": source}
            | ({"title": title} if title else {}),
        )
        return {"pin_id": str(pin["id"]), "ad_group_id": line.report_id, "destination_url": url}
    if (p.style_tags or {}).get("automatic_promotion"):
        return {"ad_text": p.caption, "landing_page_url": url, "identity_type": "TT_USER", "dark_post_status": "ON",
                "ad_format": "SINGLE_IMAGE" if image else "SINGLE_VIDEO",
                **({"image_ids": [media_id]} if image else {"video_id": media_id})}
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


def verify_x_parent(api, line, *, active=False):
    r = api.request("GET", f"/accounts/{line.account}/line_items/{line.report_id}")["data"]
    expected = "ACTIVE" if active else "PAUSED"
    if r.get("entity_status") != expected or str(r.get("campaign_id")) != line.budget_id:
        raise ValueError(f"The registered X campaign needs a matching {expected.lower()} line item.")


def create_paused(db, settings, row, api, p, line, payload):
    return create_promotion(db, settings, row, api, p, line, payload)


def create_promotion(db, settings, row, api, p, line, payload, *, promotion=None):
    status = "ACTIVE" if promotion else "PAUSED"
    if line.network == "meta":
        path = "/act_" + line.account.removeprefix("act_")
        tags = urlencode(
            {
                "utm_source": line.platform,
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
        locked_policy(db)
        require_registered(db, line)
        if promotion:
            from .automatic import authorize

            try:
                authorize(db, settings, promotion, line)
                if api.budget(line, require_active=True) != line.daily_cents:
                    raise ValueError("Reconcile the destination budget before starting the ad.")
            except Exception:
                row.evidence = row.evidence | {"meta_stage": "prepared"}
                db.commit()  # No ad request was sent. A later attempt can reuse this creative.
                raise
        try:
            r = api.request(
                "POST", path + "/ads",
                form={"name": row.id, "adset_id": line.budget_id,
                      "creative": json.dumps({"creative_id": creative_id}), "status": status},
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
            body=[payload | {"name": row.id, "creative_type": kind, "status": status}],
        )
        return str(r["items"][0]["data"]["id"])
    if line.network == "linkedin":
        path = f"/adAccounts/{line.account}/creatives"
        body = payload | {
            "campaign": "urn:li:sponsoredCampaign:" + line.budget_id,
            "intendedStatus": status,
            "name": row.id,
        }
        return api.create_linkedin(path, body)
    if line.network == "x":
        verify_x_parent(api, line, active=bool(promotion))
        path = f"/accounts/{line.account}/promoted_tweets"
        r = api.request("POST", path, params=payload)
        remote = str(r["data"][0]["id"])
        if r["data"][0]["entity_status"] != status:
            api.request("PUT", path + "/" + remote, params={"entity_status": status})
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
                payload | {"ad_name": row.id, "identity_id": identity,
                           "operation_status": "ENABLE" if promotion else "DISABLE"}
            ],
        },
    )
    return str(r["ad_ids"][0])


def read_creative(api, line, remote, *, active=False):
    expected = "ACTIVE" if active else "PAUSED"
    if line.network == "meta":
        r = api.request("GET", "/" + remote, params={"fields": "id,status,effective_status"})
        return r["status"] == expected, r.get("effective_status", r["status"])
    if line.network == "pinterest":
        r = api.request("GET", f"/ad_accounts/{line.account}/ads/{remote}")
        return r["status"] == expected, r.get("review_status", r["status"])
    if line.network == "linkedin":
        r = api.request("GET", f"/adAccounts/{line.account}/creatives/" + quote(remote, safe=""))
        return r["intendedStatus"] == expected, r.get("review", {}).get("status", r["intendedStatus"])
    if line.network == "x":
        r = api.request("GET", f"/accounts/{line.account}/promoted_tweets/{remote}")["data"]
        return r["entity_status"] == expected, r["entity_status"]
    rows = api.request(
        "GET",
        "/ad/get/",
        params={"advertiser_id": line.account, "filtering": json.dumps({"ad_ids": [remote]})},
    )["list"]
    r = next(x for x in rows if str(x["ad_id"]) == remote)
    return r["operation_status"] == ("ENABLE" if active else "DISABLE"), r.get("secondary_status", r["operation_status"])
