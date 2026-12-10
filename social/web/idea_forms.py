"""Read idea submissions and edited shot selections from the plan page."""

import json
import math

from social.studio.editing.real_edit import room_for
from social.studio.editing.renditions import MAX_SPEED
from social.studio.planning.idea_plan import IdeaPlan, Shot
from social.studio.planning.idea_signals import END_CARD_SECONDS, MAX_CLIPS, MIN_CLIP_SECONDS

from ..config import PLATFORMS, profiles
from .studio_pages import MAX_IDEA_PICKS, MAX_IDEA_UPLOADS


def idea_values(form):
    values = {
        key: str(form.get(key, ""))
        for key in ("prompt", "format", "kind", "facts_id", "product", "rights", "owner")
    }
    values["product"] = "" if values["product"].strip() == "company" else values["product"].strip()
    values["website"] = "on" if form.get("website") == "on" else ""
    values["ad_only"] = "on" if form.get("ad_only") == "on" else ""
    values["platforms"] = form.getlist("platforms")
    # Files chosen from the asset library; they're used like files added with the idea.
    values["reference_ids"] = list(dict.fromkeys(str(i) for i in form.getlist("reference_ids")))[
        :MAX_IDEA_PICKS
    ]
    # Files added on the idea page, already saved in the asset library.
    values["upload_ids"] = list(dict.fromkeys(str(i) for i in form.getlist("upload_ids")))[:MAX_IDEA_UPLOADS]
    use = str(form.get("upload_use", ""))
    # Without a choice (older pages and API clients), library picks guide AI media as before.
    default = "reference" if values["reference_ids"] and not values["upload_ids"] else "as_is"
    values["upload_use"] = use if use in {"as_is", "reference", "real"} else default
    return values


def plan_from_form(form):
    places, systems = form.getlist("shot_setting"), form.getlist("shot_system")
    configurations = form.getlist("shot_configuration")
    # A page opened before the configuration field existed still submits its clips.
    configurations += [""] * (len(places) - len(configurations))
    shots = [
        Shot(setting=setting, system=system, configuration=configuration)
        for setting, system, configuration in zip(places, systems, configurations, strict=False)
        if str(setting).strip() or str(system).strip()
    ]
    operation = str(form.get("operation", ""))
    try:
        duration = int(str(form.get("duration", "10")))
    except ValueError:
        duration = 10
    silent = form.get("silent_video") == "on"
    real_format = str(form.get("real_format", ""))
    real_format = real_format if operation == "real" and real_format in {"photo", "video"} else ""

    def saved(name, default):
        # The plan page carries the planned edit and the search's matches back unchanged.
        try:
            value = json.loads(str(form.get(name) or "null"))
        except ValueError:
            return default
        return value if isinstance(value, type(default)) else default

    return IdeaPlan(
        real_format=real_format,
        real_edit=saved("real_plan", {}) if real_format else {},
        real_matches=[m for m in saved("real_matches", []) if isinstance(m, dict)][:40]
        if real_format
        else [],
        real_sounds=[str(s) for s in form.getlist("real_sounds")][:3] if real_format else [],
        as_uploaded=form.get("as_uploaded") == "on",
        ambient_music=silent or form.get("sound") == "ambient",
        silent_video=silent,
        title=str(form.get("campaign", "")),
        operation=operation if operation in {"image", "video", "video_edit"} or real_format else "image",
        duration=max(3, min(90, duration)),
        kind="non_promotional" if form.get("plan_kind") == "non_promotional" else "promotional",
        shots=shots[:MAX_CLIPS],
        soundtrack=str(form.get("soundtrack", ""))[:1800],
        # Every video ends with a cut to the logo.
        end_card=operation in {"video", "video_edit"} or real_format == "video",
        available_systems=[str(s) for s in form.getlist("available_systems")][:40],
        notes=[str(n) for n in form.getlist("notes")][:8],
        conflicts=[str(c) for c in form.getlist("conflicts")][:6],
        planner=str(form.get("planner", ""))[:100],
    )


def real_selection(settings, form, plan):
    """The real project media chosen on the plan page: (asset IDs, the planned edit with the admin's
    trims, or {} when the edit must be planned again, the finished length in seconds, and the planned
    edit with the admin's trims and left-out clips whatever else changed)."""
    planned = plan.real_edit if isinstance(plan.real_edit, dict) else {}
    # Sent back by the browser: anything that isn't an item is kept as it is, so the edit fails
    # validation when it's queued and is planned again.
    items = planned.get("items", []) if isinstance(planned.get("items"), list) else []
    picks = [str(i) for i in form.getlist("real_media")]
    listed = "clip_rows" in form  # A page from before clips could be trimmed sends real_media only.
    ticked = {str(v) for v in form.getlist("real_clip")}

    def seconds(name):
        try:
            value = float(str(form.get(name, "")))
        except ValueError:
            return None
        return value if math.isfinite(value) and 0 <= value <= 3600 else None

    def number(value):
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    kept, edited = [], False
    for index, item in enumerate(items):
        asset_id = item.get("asset_id") if isinstance(item, dict) else None
        selected = str(index) in ticked if listed else asset_id in picks
        if not selected:
            edited = True
            continue
        if isinstance(item, dict):
            item = dict(item)
            for key in ("start", "end", "speed"):
                value, current = seconds(f"clip_{key}_{index}"), number(item.get(key))
                if key == "speed":
                    # Edits planned before clips could be sped up play at normal speed.
                    value = None if value is None else min(MAX_SPEED, max(1.0, value))
                    current = max(1.0, current)
                # The page shows times and speeds to a tenth, so smaller differences are rounding.
                if value is not None and abs(value - current) > 0.06:
                    item[key], edited = round(value, 2), True
        kept.append(item)
    planned_ids = {i.get("asset_id") for i in items if isinstance(i, dict)}
    added = [i for i in picks if i not in planned_ids]
    chosen = list(
        dict.fromkeys([str(i["asset_id"]) for i in kept if isinstance(i, dict) and i.get("asset_id")] + picks)
    )[:MAX_IDEA_PICKS]
    same_shape = str(form.get("planned_format", "")) == plan.real_format
    duration = plan.duration
    length_kept = str(form.get("planned_duration", "")) == str(plan.duration)
    if added and length_kept and plan.real_format == "video":
        # The planned length fitted the planned clips; added files get room, up to the idea's length.
        duration = room_for(settings, str(form.get("prompt", "")), plan_platforms(form), plan.duration)
    trimmed = planned | {"items": kept}
    if kept and not added and same_shape and edited:
        # Clips trimmed or left out by hand: the edit is kept, and the video is as long as its clips.
        if plan.real_format == "video":
            footage = sum(
                max(0.0, number(i.get("end")) - number(i.get("start"))) / max(1.0, number(i.get("speed")))
                for i in kept
                if isinstance(i, dict)
            )
            platform_profiles = profiles(settings)
            longest = min(platform_profiles[p].max_duration for p in plan_platforms(form))
            duration = int(
                max(END_CARD_SECONDS + MIN_CLIP_SECONDS, min(longest, math.ceil(footage) + END_CARD_SECONDS))
            )
        return chosen, trimmed, duration, trimmed
    unchanged = bool(kept) and not added and same_shape and length_kept
    return chosen, trimmed if unchanged else {}, duration, trimmed


def plan_platforms(form):
    return [p for p in form.getlist("platforms") if p in PLATFORMS] or ["instagram"]


def real_idea_plan(found, title, kind):
    return IdeaPlan(
        title=title,
        operation="real",
        real_format=found["real_format"],
        duration=found["duration"],
        kind=kind,
        end_card=found["real_format"] == "video",
        notes=found["notes"],
        planner=found["planner"],
        real_edit=found["edit"],
        real_matches=found["matches"],
        real_sounds=found["sounds"],
    )
