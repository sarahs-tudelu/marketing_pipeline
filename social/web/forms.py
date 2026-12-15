"""Validation messages and form values for media uploads and edits."""

import json

from pydantic import ValidationError

from social.assets.rights import owner_value, usage_rights
from social.studio.generation.video_rules import MUSIC_TAG


def friendly(exc):
    if isinstance(exc, ValidationError):
        return " ".join(
            str(e["msg"]).removeprefix("Value error, ").rstrip(".") + "." for e in exc.errors()[:3]
        )
    return str(exc)


def media_form_values(form):
    return {
        key: str(form.get(key, ""))
        for key in (
            "source",
            "rights",
            "owner",
            "rights_expire_at",
            "generator",
            "prompt",
            "tags",
            "customer_permission",
            "permission_reference",
            "key",
            "brand_logo",
            "ad_logo",
            "screen_recording",
            MUSIC_TAG,
        )
    }


def media_form_arguments(values):
    from datetime import datetime

    try:
        tags = json.loads(values["tags"] or "{}")
    except ValueError:
        raise ValueError('Tags must be a JSON object, for example {"product": "company"}.') from None
    if not isinstance(tags, dict):
        raise ValueError("Tags must be a JSON object")
    if values.get("screen_recording") == "on":
        if values["source"] == "ai_generated":
            raise ValueError("Only captured software demonstrations can be marked as screen recordings.")
        tags["capture_type"] = "screen_recording"
    if values.get("brand_logo") == "on":
        # Marks the official logo used for video end cards.
        tags = tags | {"brand_logo": True}
    if values.get("ad_logo") == "on":
        # The square logo ads carry. Videos end on another tagged logo when there is one.
        tags = tags | {"brand_logo": True, "ad_logo": True}
    if values.get(MUSIC_TAG) == "on":
        # Real ambient music that silent real videos can use.
        tags = tags | {MUSIC_TAG: True}
    try:
        expiry = datetime.fromisoformat(values["rights_expire_at"]) if values["rights_expire_at"] else None
    except ValueError:
        raise ValueError("Enter a valid rights expiry date and time, or leave it blank") from None
    return {
        "source": values["source"] or "company",
        "rights": usage_rights(values["rights"]),
        "owner": owner_value(values["owner"]),
        "rights_expire_at": expiry,
        "generator": values["generator"] or None,
        "prompt": values["prompt"] or None,
        "tags": tags,
        "customer_permission": values["customer_permission"] == "on",
        "permission_reference": values["permission_reference"],
    }
