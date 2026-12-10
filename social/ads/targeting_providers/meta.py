"""Read, search and create Meta ad targeting."""

import json
from collections import defaultdict
from copy import deepcopy

from ..providers import MetaRequestRejected
from .criteria import (
    KIND_LABELS,
    META_AUTOMATION,
    META_COPIED,
    META_COPIED_JSON,
    META_DEMOGRAPHICS,
    META_DETAIL,
    META_GEO,
    META_PLACEMENT,
    META_PLACES,
    META_SUBTYPES,
    Refused,
    dates,
    described,
    hours,
    words,
)

META_PLATFORMS = {
    "facebook": "Facebook", "instagram": "Instagram", "messenger": "Messenger",
    "audience_network": "Audience Network", "threads": "Threads", "whatsapp": "WhatsApp",
}


def meta_list(api, path, fields, limit=300):
    rows, after = [], None
    while len(rows) < limit:
        data = api.request(
            "GET", path, params={"fields": fields, "limit": 100} | ({"after": after} if after else {})
        )
        rows += data.get("data") or []
        paging = data.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not after:
            break
    return rows[:limit]


def meta_places(spec, names=None):
    geo = spec.get("geo_locations") or {}
    places = [str(code) for key in ("countries", "country_groups") for code in geo.get(key) or []]
    for key in ("regions", "cities", "geo_markets", "zips", "places", "custom_locations"):
        for item in geo.get(key) or []:
            if not isinstance(item, dict):
                places.append(str(item))
                continue
            name = str(
                item.get("name")
                or item.get("address_string")
                or (names or {}).get(str(item.get("key")))
                or item.get("key")
                or ""
            )
            if key == "custom_locations" and not name:
                name = f"around {item.get('latitude')}, {item.get('longitude')}"
            if item.get("radius") and key in {"cities", "custom_locations"}:
                name += f" +{item['radius']} {item.get('distance_unit', 'mile')}"
            places.append(name)
    return places


def meta_people(spec):
    def names(items):
        return ", ".join(str(i.get("name") or i.get("id")) if isinstance(i, dict) else str(i) for i in items)

    def group(entry):
        kinds = {key: kind for kind, key in META_DETAIL.items()}
        return " or ".join(
            f"{KIND_LABELS.get(kinds.get(key)) or words(key)}: {names(items)}"
            for key, items in entry.items()
            if isinstance(items, list) and items
        )

    who = []
    low, high = spec.get("age_min") or 18, spec.get("age_max") or 65
    if low > 18 or high < 65:
        who.append(f"Ages {low}–{high}" if high < 65 else f"Ages {low}+")
    if spec.get("genders") in ([1], [2]):
        who.append("Men" if spec["genders"] == [1] else "Women")
    loose = {key: spec[key] for key in META_DETAIL.values() if spec.get(key)}
    who += [text for entry in [*(spec.get("flexible_spec") or []), loose] if (text := group(entry))]
    if spec.get("custom_audiences"):
        who.append("Audiences: " + names(spec["custom_audiences"]))
    left_out = group(spec.get("exclusions") or {})
    if spec.get("excluded_custom_audiences"):
        left_out = " or ".join(
            filter(None, [left_out, "Audiences: " + names(spec["excluded_custom_audiences"])])
        )
    if left_out:
        who.append("not " + left_out)
    return who


def meta_shows(spec):
    """Where an ad set's ads appear: Meta's apps and their positions, or Meta's automatic placements."""
    chosen = spec.get("publisher_platforms") or []
    if not chosen:
        return ["Meta's automatic placements"]
    shows = []
    for app in chosen:
        positions = [words(p).lower() for p in spec.get(app + "_positions") or []]
        shows.append(META_PLATFORMS.get(app, words(app)) + (f" ({', '.join(positions)})" if positions else ""))
    devices = spec.get("device_platforms") or []
    if len(devices) == 1:
        shows.append(words(devices[0]) + " only")
    return shows


def meta_runs(adset):
    """When an ad set runs: its dates, and the days and hours of a schedule (Meta counts days from Sunday)."""
    slots = [((day - 1) % 7, s.get("start_minute", 0), s.get("end_minute", 1440))
             for s in adset.get("adset_schedule") or [] for day in s.get("days") or []]
    zones = {s.get("timezone_type") for s in adset.get("adset_schedule") or []}
    zone = "each viewer's time" if zones == {"USER"} else "the ad account's time"
    return dates(adset.get("start_time"), adset.get("end_time")) + hours(slots, zone)


def meta_described(spec, names=None, adset=None):
    """An ad set's or saved audience's targeting in words. With the ad set, also where and when it shows."""
    notes = []
    if (spec.get("targeting_automation") or {}).get("advantage_audience") == 1:
        notes.append("Meta's Advantage+ audience is on, so Meta may show these ads beyond this targeting.")
    if adset is None:
        return described(meta_places(spec, names), meta_people(spec), notes)
    return described(meta_places(spec, names), meta_people(spec), notes, meta_shows(spec), meta_runs(adset))


def meta_atoms(spec):
    """Every place key, option ID and audience ID a Meta targeting spec names."""
    if isinstance(spec, dict):
        own = {str(spec[k]) for k in ("id", "key") if isinstance(spec.get(k), (str, int))}
        return own.union(
            {str(c) for c in spec.get("countries") or []}, *(meta_atoms(v) for v in spec.values())
        )
    return set().union(*(meta_atoms(v) for v in spec)) if isinstance(spec, list) else set()


def meta_line(api, line, names=None):
    """What an ad set targets, as Meta reports it: the description and the spec."""
    row = api.request("GET", "/" + line.budget_id,
                      params={"fields": "account_id,targeting,start_time,end_time,adset_schedule"})
    if str(row.get("account_id")) != line.account:
        raise ValueError("it belongs to another ad account")
    spec = row.get("targeting") or {}
    return meta_described(spec, names, row), spec


def meta_account(db, api, lines):
    account = lines[0].account
    found = {"lines": {}, "audiences": {}, "options": [], "problems": []}
    for line in lines:
        try:
            found["lines"][line.id] = meta_line(api, line)[0]
        except (ValueError, TypeError, KeyError) as exc:
            found["problems"].append(f"Ad set {line.budget_id}: {exc}")
    try:
        saved = meta_list(
            api,
            f"/act_{account}/saved_audiences",
            "id,name,run_status,targeting,approximate_count_lower_bound",
        )
        found["audiences"]["saved"] = [
            dict(
                remote_id=r["id"],
                name=r.get("name"),
                spec=r["targeting"],
                size=r.get("approximate_count_lower_bound"),
                detail=meta_described(r["targeting"])["summary"],
            )
            for r in saved
            if isinstance(r.get("targeting"), dict) and str(r.get("run_status", "")).lower() != "deleted"
        ]
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Saved audiences: {exc}")
    try:
        custom = meta_list(
            api,
            f"/act_{account}/customaudiences",
            "id,name,subtype,approximate_count_lower_bound,delivery_status",
        )
        found["audiences"]["custom"] = [
            dict(
                remote_id=r["id"],
                name=r.get("name"),
                size=r.get("approximate_count_lower_bound"),
                detail=META_SUBTYPES.get(r.get("subtype")) or words(r.get("subtype")),
                usable=(r.get("delivery_status") or {}).get("code", 200) == 200,
            )
            for r in custom
        ]
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Custom audiences: {exc}")
    return found


def meta_search(api, account, kind, query):
    if not query:
        raise ValueError("Say what to search for.")
    if kind == "location":
        data = api.request(
            "GET",
            "/search",
            params={
                "type": "adgeolocation",
                "q": query,
                "location_types": json.dumps(list(META_PLACES)),
                "limit": 15,
            },
        )
        return [
            dict(
                kind="location",
                remote_id=r["key"],
                name=r.get("name") or r["key"],
                spec={"type": r["type"]},
                detail=f"{words(r['type'])} · "
                + ", ".join(v for v in (r.get("region"), r.get("country_name")) if v),
            )
            for r in data.get("data") or []
            if r.get("type") in META_PLACES and r.get("key")
        ]
    wanted = META_DETAIL[kind]
    data = api.request(
        "GET", f"/act_{account}/targetingsearch", params={"q": query, "limit_type": wanted, "limit": 20}
    )
    return [
        dict(
            kind=kind,
            remote_id=r["id"],
            name=r["name"],
            size=r.get("audience_size_lower_bound"),
            detail=" > ".join(str(p) for p in r.get("path") or []) or r.get("description") or "",
        )
        for r in data.get("data") or []
        if r.get("id") and r.get("name") and r.get("type", wanted) == wanted
    ]


def meta_placed(spec, platform, positions):
    """Targeting that shows ads only in these positions of the line's own app."""
    spec = {k: v for k, v in spec.items() if not k.endswith("_positions") and k != "publisher_platforms"}
    return spec | {"publisher_platforms": [platform], platform + "_positions": list(positions)}


def meta_targeting(base, saved, places, include, exclude):
    """A new ad set's targeting: the copied ad set's, with who or where replaced."""
    spec = {key: value for key, value in deepcopy(base).items() if key not in META_AUTOMATION}
    if saved:
        theirs = {k: v for k, v in deepcopy(saved.spec).items() if k not in META_PLACEMENT | META_AUTOMATION}
        spec = {k: v for k, v in spec.items() if k in META_PLACEMENT} | theirs
    if places:
        geo = defaultdict(list)
        for place in places:
            key = META_PLACES[place.spec["type"]]
            geo[key].append(place.remote_id if key == "countries" else {"key": place.remote_id})
        spec.pop("excluded_geo_locations", None)
        spec["geo_locations"] = dict(geo)
    if include or exclude:
        spec = {k: v for k, v in spec.items() if k in META_PLACEMENT | META_GEO | META_DEMOGRAPHICS}
        for group in include:
            custom = [t for t in group if t.kind == "custom"]
            if custom and (len(custom) != len(group) or "custom_audiences" in spec):
                raise ValueError("On Meta, put the custom audiences together in one group of their own.")
            if custom:
                spec["custom_audiences"] = [{"id": t.remote_id} for t in custom]
                continue
            entry = defaultdict(list)
            for t in group:
                entry[META_DETAIL[t.kind]].append({"id": t.remote_id, "name": t.name})
            spec.setdefault("flexible_spec", []).append(dict(entry))
        for t in exclude:
            if t.kind == "custom":
                spec.setdefault("excluded_custom_audiences", []).append({"id": t.remote_id})
            else:
                spec.setdefault("exclusions", {}).setdefault(META_DETAIL[t.kind], []).append(
                    {"id": t.remote_id, "name": t.name}
                )
    if not spec.get("geo_locations"):
        raise ValueError("The new line needs a place to run in.")
    spec["targeting_automation"] = {"advantage_audience": 0}
    return spec


def meta_create(api, line, source, name, daily_cents, targeting):
    if not int(source.get("daily_budget") or 0):
        raise ValueError(
            "That ad set's campaign holds the budget, so a new ad set can't have a daily budget of its own. "
            "Copy a line whose ad set has its own daily budget."
        )
    payload = {
        "name": name,
        "campaign_id": source["campaign_id"],
        "daily_budget": daily_cents,
        "status": "PAUSED",
        "billing_event": source["billing_event"],
        "optimization_goal": source["optimization_goal"],
        "targeting": json.dumps(targeting),
    }
    payload |= {key: source[key] for key in META_COPIED if source.get(key) not in (None, "")}
    payload |= {key: json.dumps(source[key]) for key in META_COPIED_JSON if source.get(key)}

    def send():
        try:
            return str(api.request("POST", "/act_" + line.account + "/adsets", form=payload)["id"])
        except MetaRequestRejected as exc:
            raise Refused(f"Meta refused the line: {exc.explanation or exc}") from None

    return send
