"""Manage the exact object acknowledged by the original platform delivery."""

import re
from urllib.parse import quote

import httpx
from sqlalchemy import select

from ..models import RequestRecord
from ..publishing.gate import URL_RE, delivery_caption
from .base import PublishError


def object_kind(db, post):
    if post.platform == "facebook":
        if re.fullmatch(r"[0-9]+_[0-9]+", post.remote_id):
            return "page_post"
        reel = db.scalar(
            select(RequestRecord.id).where(
                RequestRecord.post_id == post.id,
                RequestRecord.step == "reel-start",
                RequestRecord.state == "done",
            )
        )
        if reel and post.remote_id.isdecimal():
            return "video"
        return "native"
    if post.platform == "linkedin" and re.fullmatch(r"urn:li:(share|ugcPost):[0-9]+", post.remote_id):
        return "linkedin"
    if post.platform in {"pinterest", "x"} and re.fullmatch(r"[0-9]+", post.remote_id):
        return post.platform
    # Studio uses a Meta system-user connection and TikTok's inbox API.
    return "native"


def x_media(db, post):
    audit = db.scalar(
        select(RequestRecord.request).where(
            RequestRecord.post_id == post.id, RequestRecord.step == "publish", RequestRecord.state == "done"
        )
    )
    ids = ((audit or {}).get("json") or {}).get("media", {}).get("media_ids", [])
    return ids if ids and all(isinstance(i, str) and i.isdecimal() for i in ids) else []


def supports(db, post, action):
    if post.dry_run:
        return True
    kind = object_kind(db, post)
    if kind == "x" and action == "caption" and post.asset_ids:
        return bool(x_media(db, post))
    return kind != "native"


def change(selected, post, action, caption):
    db = selected.db
    kind = object_kind(db, post)
    if not supports(db, post, action) or kind == "native":
        raise ValueError("Complete this change on the platform.")
    remote = post.remote_id
    url = selected.base + "/" + quote(remote, safe="")
    headers = selected.headers()
    deleting = action == "delete"
    method, payload = "DELETE" if deleting else "POST", None
    if not deleting:
        caption = delivery_caption(post, caption)
    if kind in {"page_post", "video"}:
        if not deleting:
            payload = {"description" if kind == "video" else "message": caption}
    elif kind == "linkedin":
        url = selected.base + "/posts/" + quote(remote, safe="")
        headers["X-RestLi-Method"] = "DELETE" if deleting else "PARTIAL_UPDATE"
        if not deleting:
            payload = {"patch": {"$set": {"commentary": caption}}}
    elif kind == "pinterest":
        url = selected.base + "/pins/" + remote
        if not deleting:
            method, payload = "PATCH", {"description": caption}
            if links := URL_RE.findall(caption):
                payload["link"] = links[0]
    elif kind == "x":
        url = selected.base + "/tweets"
        if deleting:
            url += "/" + remote
        else:
            payload = {
                "text": caption,
                "edit_options": {"previous_post_id": remote},
                "made_with_ai": post.ai_disclosure,
            }
            if post.asset_ids:
                payload["media"] = {"media_ids": x_media(db, post)}
    selected._validate_host(url, True)
    try:
        response = selected.client.request(method, url, headers=headers, json=payload)
    except httpx.RequestError:
        raise PublishError(
            "ambiguous", "The connection ended before the platform confirmed the change."
        ) from None
    if 400 <= response.status_code < 500 and response.status_code != 408:
        raise PublishError(
            "rejected",
            f"The platform declined this change (HTTP {response.status_code}). Check the account permissions and the post's editing eligibility.",
        )
    uncertain = PublishError("ambiguous", "The platform did not confirm the change. Check the original post.")
    if response.status_code not in {200, 201, 204}:
        raise uncertain
    if response.status_code == 204 and (kind == "linkedin" or (kind == "pinterest" and deleting)):
        return remote
    try:
        body = response.json()
    except ValueError:
        raise uncertain from None
    if kind in {"page_post", "video"} and (
        body is True or isinstance(body, dict) and body.get("success") is True
    ):
        return remote
    if isinstance(body, dict):
        if kind == "pinterest" and not deleting and str(body.get("id")) == remote:
            return remote
        if kind == "x" and isinstance(body.get("data"), dict):
            if deleting and body["data"].get("deleted") is True:
                return remote
            new = body["data"].get("id")
            if not deleting and isinstance(new, str) and re.fullmatch(r"[0-9]{1,19}", new):
                return new
    raise uncertain
