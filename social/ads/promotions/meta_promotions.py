"""Media and delivery controls for Studio's registered Meta ad sets."""

from social.storage import storage

from ..data import audit


def enabled(settings, line):
    return (
        settings.meta_promotions_enabled
        and settings.auth_mode != "dev"
        and line.network == "meta"
        and line.pool == "core"
    )


def video_data(db, settings, api, row, line, asset):
    """Reuse the exact reviewed video while Meta processes it, across requests."""
    account = line.account.removeprefix("act_")
    stored = row.evidence.get("meta_video", {})
    if stored.get("account") != account or stored.get("checksum") != asset.checksum:
        stored = {}
    linked = (asset.tags.get("ads_media") or {}).get("meta", {}).get(account, {})
    video_id = stored.get("id")
    if (
        not video_id
        and linked.get("checksum") == asset.checksum
        and linked.get("id") != row.evidence.get("failed_meta_video_id")
    ):
        video_id = linked.get("id")
    if not video_id:
        url = storage(settings).url(asset.storage_key)
        if not url.startswith("https://"):
            raise ValueError("Set MEDIA_BASE_URL to Studio's public HTTPS media origin for video upload.")
        uploaded = api.request("POST", f"/act_{account}/advideos", form={"file_url": url, "title": row.id})
        video_id = uploaded.get("id") or uploaded.get("video_id")
    if not str(video_id or "").isdigit():
        raise ValueError("Meta did not return a video ID. Retry the upload in Studio.")

    row.evidence = row.evidence | {
        "meta_video": {"id": str(video_id), "account": account, "checksum": asset.checksum}
    }
    try:
        status = api.request("GET", f"/{video_id}", params={"fields": "status"})["status"]["video_status"]
        if status in {"error", "expired", "upload_failed"}:
            row.evidence = {k: v for k, v in row.evidence.items() if k != "meta_video"} | {
                "failed_meta_video_id": video_id,
            }
            raise ValueError("Meta could not process this video. Check the reviewed file and retry.")
        if status != "ready":
            raise ValueError("Meta is processing the video. Click Prepare paused ad again in a moment.")
        thumbs = api.request("GET", f"/{video_id}/thumbnails", params={"fields": "uri,is_preferred"})
        choices = [t for t in thumbs.get("data", []) if str(t.get("uri", "")).startswith("https://")]
        if not choices:
            raise ValueError(
                "Meta is preparing the video thumbnail. Click Prepare paused ad again in a moment."
            )
        thumb = next((t for t in choices if t.get("is_preferred")), choices[0])
        return {"video_id": str(video_id), "image_url": thumb["uri"]}
    except Exception:
        db.commit()  # Save the upload ID even when processing or thumbnail readback needs another request.
        raise


AD_FIELDS = "id,name,status,effective_status,adset_id,account_id,creative{id}"


def verify_ad(row, line, ad):
    creative_id = row.evidence.get("meta_creative_id")
    if (
        not str(ad.get("id", "")).isdigit()
        or str(ad.get("adset_id")) != line.budget_id
        or str(ad.get("account_id")) != line.account.removeprefix("act_")
        or (creative_id and str(ad.get("creative", {}).get("id")) != creative_id)
        or (row.remote_id and str(ad.get("id")) != row.remote_id)
    ):
        raise ValueError(
            "Meta returned a different ad, creative or ad set. Refresh the promotion before continuing."
        )
    return ad


def read_ad(api, row, line):
    if row.remote_id:
        return verify_ad(row, line, api.request("GET", "/" + row.remote_id, params={"fields": AD_FIELDS}))
    # A create request may have succeeded before Studio received its response. Never resubmit that POST.
    params = {"fields": AD_FIELDS, "limit": 100}
    matches, cursors = [], set()
    while True:
        result = api.request("GET", "/" + line.budget_id + "/ads", params=params)
        matches.extend(ad for ad in result["data"] if ad.get("name") == row.id)
        paging = result.get("paging", {})
        if not paging.get("next"):
            break
        after = paging.get("cursors", {}).get("after")
        if not after or after in cursors:
            raise ValueError("Meta returned an incomplete ad list. Refresh the promotion again.")
        cursors.add(after)
        params["after"] = after
    if len(matches) != 1:
        raise ValueError(
            "Meta has not returned one matching ad yet. Refresh its status again before retrying."
        )
    return verify_ad(row, line, matches[0])


def record_status(db, row, ad, actor):
    states = {"ACTIVE": "active", "PAUSED": "created_paused", "ARCHIVED": "archived", "DELETED": "deleted"}
    status = states.get(ad.get("status"), "uncertain")
    effective = ad.get("effective_status") or ad.get("status")
    if (row.remote_id, row.status, row.evidence.get("delivery_state")) == (str(ad["id"]), status, effective):
        return
    row.remote_id = str(ad["id"])
    row.status = status
    row.evidence = row.evidence | {"delivery_state": effective}
    audit(db, actor, "meta_ad_status", row.id, {"ad": row.remote_id, "status": row.status})
