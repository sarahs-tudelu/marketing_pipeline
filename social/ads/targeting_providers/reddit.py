"""Read and search Reddit ad group targeting."""

from copy import deepcopy
from urllib.parse import urljoin

from .criteria import DAYS, dates, described, hours, known, words

PLACEMENTS = {"FEED": "Reddit feeds", "COMMENTS_PAGE": "Reddit conversation pages"}
PLATFORMS = {"DESKTOP": "desktop", "MOBILE_NATIVE": "the Reddit apps", "MOBILE_WEB": "mobile web"}
AUDIENCE_TYPES = {
    "CUSTOMER_LIST": "Customer list", "LOOKALIKE": "Lookalike", "ENGAGEMENT_RETARGETING": "Engaged with your ads",
    "PIXEL_RETARGETING": "Website visitors", "THIRD_PARTY": "Third-party audience", "IN_MARKET": "In-market audience",
}
READY = {"VALID", "SUCCESSFUL"}


def reddit_slots(schedule):
    """Reddit's day-and-hour schedule: spans from a start day and hour to an end day and hour, Sunday as day 0."""
    slots = []
    for span in schedule or []:
        start_day, end_day = (int(span.get("start_day", 0)) - 1) % 7, (int(span.get("end_day", 0)) - 1) % 7
        start, end = int(span.get("start_hour", 0)) * 60, int(span.get("end_hour", 0)) * 60
        if start_day == end_day and end > start:
            slots.append((start_day, start, end))
            continue
        day = start_day
        slots.append((day, start, 1440))
        for _ in range(7):
            day = (day + 1) % 7
            if day == end_day:
                if end:
                    slots.append((day, 0, end))
                break
            slots.append((day, 0, 1440))
    return slots


def reddit_described(group, names):
    spec = group.get("targeting") or {}

    def named(values):
        return ", ".join(names.get(str(v), str(v)) for v in values)

    places = [names.get(str(g), str(g)) for g in spec.get("geolocations") or []]
    who = {"FEMALE": ["Women"], "MALE": ["Men"]}.get(spec.get("gender") or "", [])
    if spec.get("languages"):
        who.append("Languages: " + ", ".join(str(code).upper() for code in spec["languages"]))
    if spec.get("communities"):
        who.append("Communities: " + ", ".join(f"r/{names.get(str(c), str(c))}" for c in spec["communities"]))
    if spec.get("interests"):
        who.append("Interests: " + named(spec["interests"]))
    if spec.get("keywords"):
        who.append("Keywords: " + ", ".join(spec["keywords"]))
    if spec.get("custom_audience_ids"):
        who.append("Audiences: " + named(spec["custom_audience_ids"]))
    for key, label in (("excluded_custom_audience_ids", "Audiences"), ("excluded_communities", "Communities"),
                       ("excluded_keywords", "Keywords")):
        if spec.get(key):
            who.append(f"not {label.lower()}: " + named(spec[key]))
    if spec.get("excluded_geolocations"):
        who.append("not in " + named(spec["excluded_geolocations"]))
    shows = [PLACEMENTS.get(p, words(p)) for p in spec.get("locations") or []] or ["Reddit's feeds and conversation pages"]
    chosen = [PLATFORMS.get(p, words(p)) for p in spec.get("platforms") or [] if p != "ALL"]
    if chosen:
        shows.append("on " + ", ".join(chosen))
    notes = []
    if spec.get("expand_targeting"):
        notes.append("Reddit's targeting expansion is on, so Reddit may show these ads beyond this targeting.")
    runs = dates(group.get("start_time"), group.get("end_time")) + hours(reddit_slots(group.get("schedule")),
                                                                          "the ad account's time")
    return described(places, who, notes, shows, runs)


def reddit_pages(api, url, limit=5000):
    rows, seen = [], set()
    while url and url not in seen and len(rows) < limit:
        seen.add(url)
        page = api.request("GET", url)
        rows += page.get("data") or []
        following = (page.get("pagination") or {}).get("next_url")
        url = urljoin(url, following) if following else None
    return rows[:limit]


def reddit_names(db, api, groups):
    geos = {str(g) for group in groups for key in ("geolocations", "excluded_geolocations")
            for g in (group.get("targeting") or {}).get(key) or []}
    interests = {str(i) for group in groups for i in (group.get("targeting") or {}).get("interests") or []}
    names, learned = known(db, "reddit", geos | interests), []
    missing = sorted(geos - set(names))
    if missing:
        try:
            rows = api.request("POST", api.base + "/targeting/geolocations_validations",
                               json={"data": {"geolocation_ids": missing}}).get("data") or []
        except ValueError:
            rows = []
        for row in rows:
            geo = row.get("geolocation") or {}
            if geo.get("id") and geo.get("name"):
                names[str(geo["id"])] = geo["name"]
                learned.append(dict(kind="location", remote_id=str(geo["id"]), name=geo["name"],
                                    detail=", ".join(filter(None, [geo.get("region"), geo.get("country")]))))
    if interests - set(names):
        try:
            rows = api.request("GET", api.base + "/targeting/interests").get("data") or []
        except ValueError:
            rows = []
        for row in rows:
            if str(row.get("id")) in interests and row.get("name"):
                names[str(row["id"])] = row["name"]
                learned.append(dict(kind="interest", remote_id=str(row["id"]), name=row["name"],
                                    detail=row.get("category") or ""))
    return names, learned


def reddit_account(db, api, lines):
    account = lines[0].account
    found = {"lines": {}, "audiences": {}, "options": [], "problems": []}
    groups = {}
    for line in lines:
        try:
            group = api.request("GET", f"{api.base}/ad_groups/{line.report_id}")["data"]
            if group.get("ad_account_id") and str(group["ad_account_id"]) != account:
                raise ValueError("it belongs to another ad account")
            groups[line.id] = group
        except (ValueError, TypeError, KeyError) as exc:
            found["problems"].append(f"Ad group {line.report_id}: {exc}")
    try:
        audiences = reddit_pages(api, f"{api.base}/ad_accounts/{account}/custom_audiences?page.size=1000")
        found["audiences"]["custom"] = [
            dict(remote_id=str(r["id"]), name=r.get("name"), size=r.get("size_range_lower"),
                 detail=AUDIENCE_TYPES.get(r.get("type")) or words(r.get("type")), usable=r.get("status") in READY)
            for r in audiences if r.get("id") and r.get("status") != "DELETED"
        ]
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Custom audiences: {exc}")
    names, found["options"] = reddit_names(db, api, list(groups.values()))
    names |= {r["remote_id"]: r["name"] for r in found["audiences"].get("custom", []) if r.get("name")}
    for key, group in groups.items():
        found["lines"][key] = reddit_described(group, names)
    return found


def reddit_search(api, line, kind, query):
    if not query:
        raise ValueError("Say what to search for.")
    if kind == "location":
        rows = api.request("GET", api.base + "/targeting/geolocations",
                           params={"country": "US", "cities_search": query}).get("data") or []
        wanted = query.casefold()
        return [dict(kind="location", remote_id=str(r["id"]), name=r.get("name") or r["id"],
                     detail=", ".join(filter(None, [r.get("region"), r.get("country")])))
                for r in rows if r.get("id") and wanted in str(r.get("name", "")).casefold()][:20]
    if kind == "community":
        rows = api.request("GET", api.base + "/targeting/communities/search",
                           params={"query": query, "page.size": 20}).get("data") or []
        return [dict(kind="community", remote_id=str(r.get("name") or r["id"]), name="r/" + str(r.get("name") or r["id"]),
                     detail=f"{r['subscriber_count']:,} members" if r.get("subscriber_count") else "")
                for r in rows if r.get("id") or r.get("name")]
    rows = api.request("GET", api.base + "/targeting/interests").get("data") or []
    wanted = query.casefold()
    return [dict(kind="interest", remote_id=str(r["id"]), name=r.get("name") or r["id"], detail=r.get("category") or "")
            for r in rows if r.get("id") and wanted in f"{r.get('name', '')} {r.get('category', '')}".casefold()][:20]


# A test line on Reddit is a new paused ad group with its own daily budget, in the copied ad group's campaign.
REDDIT_BIDS = ("bid_strategy", "bid_type", "bid_value", "optimization_goal", "view_through_conversion_type",
               "conversion_pixel_id")
REDDIT_COPIED = ("app_id", "optimization_strategy_type", "schedule")
REDDIT_TARGETING = ("carriers", "communities", "custom_audience_ids", "devices", "excluded_communities",
                    "excluded_custom_audience_ids", "excluded_geolocations", "excluded_interests", "excluded_keywords",
                    "gender", "geolocations", "interests", "keywords", "locations", "platforms",
                    "suppression_event_types", "view_modes", "languages")
REDDIT_WHO = {"community": "communities", "interest": "interests", "custom": "custom_audience_ids"}
CAMPAIGN_COPIED = ("objective", "funding_instrument_id", "special_ad_categories")


def reddit_source(api, line):
    group = api.group()  # Also checks the account and its currency
    campaign = api.parent_campaign(group)
    if campaign.get("is_max") or group.get("type") == "AUTOMATED":
        raise ValueError("Reddit Max campaigns choose their own targeting. Copy an ad group from a Standard campaign.")
    if campaign.get("use_catalog"):
        raise ValueError("Studio doesn't copy Reddit catalog campaigns. Copy an ad group from a Standard campaign.")
    bids = {key: group.get(key) if group.get(key) is not None else campaign.get(key) for key in REDDIT_BIDS}
    if not bids["bid_strategy"] or not bids["bid_type"]:
        raise ValueError("Reddit didn't say how that ad group bids, so Studio can't copy it.")
    return group, campaign, bids


def reddit_schedule(hours):
    """The days and hours a line runs, as Reddit's weekly windows: whole hours, Sunday as day 0."""
    if any(t.endswith("30") for span in hours for t in (span.start, span.end)):
        raise ValueError("Reddit schedules ads in whole hours, so start and end each span on the hour.")
    windows = []
    for span in hours:
        for day in span.days:
            start = (DAYS.index(day) + 1) % 7
            end, hour = (start, int(span.end[:2])) if span.end != "24:00" else ((start + 1) % 7, 0)
            windows.append({"start_day": start, "start_hour": int(span.start[:2]), "end_day": end, "end_hour": hour})
    return windows


def reddit_targeting(spec, places, include, exclude):
    """A new ad group's targeting: the copied one's, with where or who replaced."""
    if len(include) > 1:
        raise ValueError("Reddit reaches anyone in one of an ad group's communities, interests or audiences, so give "
                         "include as one group.")
    if any(t.kind == "interest" for t in exclude):
        raise ValueError("On Reddit, exclude communities or custom audiences.")
    spec = {key: value for key, value in deepcopy(spec or {}).items()
            if key in REDDIT_TARGETING and value not in (None, "", [])}
    if places:
        spec["geolocations"] = [t.remote_id for t in places]
    if include:
        for key in (*REDDIT_WHO.values(), "keywords"):
            spec.pop(key, None)
        for t in include[0]:
            spec.setdefault(REDDIT_WHO[t.kind], []).append(t.remote_id)
    for t in exclude:
        key = "excluded_custom_audience_ids" if t.kind == "custom" else "excluded_communities"
        spec[key] = list(dict.fromkeys([*spec.get(key, []), t.remote_id]))
    spec["expand_targeting"] = False  # So it reaches the people it is labelled with
    return spec


def reddit_create(api, line, group, campaign, bids, name, daily_cents, targeting):
    from datetime import datetime, timezone

    from ..campaign_providers import CampaignRejected
    from .criteria import Refused

    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {key: value for key, value in bids.items() if value is not None} | {
        key: group[key] for key in REDDIT_COPIED if group.get(key) not in (None, "", [])} | {
        "name": name, "configured_status": "PAUSED", "goal_type": "DAILY_SPEND", "goal_value": daily_cents * 10000,
        "targeting": targeting}
    if (end := group.get("end_time")) and str(end) > at:
        body |= {"start_time": max(str(group.get("start_time") or at), at), "end_time": end}
    elif (start := group.get("start_time")) and str(start) > at:
        body["start_time"] = start
    # A campaign that shares one budget across its ad groups can't hold one with its own. The line then gets a
    # campaign of its own, like the copied one but without the shared budget.
    shared = bool(campaign.get("is_campaign_budget_optimization"))

    def send():
        owner = str(campaign["id"])
        made = None
        try:
            if shared:
                made = api.request("POST", f"{api.base}/ad_accounts/{line.account}/campaigns", json={"data": {
                    key: campaign[key] for key in CAMPAIGN_COPIED if campaign.get(key) not in (None, "", [])
                } | {"name": name, "configured_status": "ACTIVE", "is_campaign_budget_optimization": False}})["data"]
                owner = str(made["id"])  # It has no budget, and its one ad group is paused.
            created = api.request("POST", f"{api.base}/ad_accounts/{line.account}/ad_groups",
                                  json={"data": body | {"campaign_id": owner}})["data"]
        except CampaignRejected as exc:
            if made:
                api.request("PATCH", f"{api.base}/campaigns/{owner}", json={"data": {"configured_status": "ARCHIVED"}})
            raise Refused(f"Reddit refused the line: {exc}") from None
        return str(created["id"])

    return send


def reddit_build(db, api, line, name, daily_cents, places, include, exclude, placements=(), hours=()):
    group, campaign, bids = reddit_source(api, line)
    shared = campaign.get("is_campaign_budget_optimization")
    # A campaign that shares its budget also sets every ad group's schedule. The line's ad group takes it over.
    group = group | {"schedule": reddit_schedule(hours) if hours else group.get("schedule")
                     or (campaign.get("schedule") if shared else None)}
    targeting = reddit_targeting(group.get("targeting"), places, include, exclude)
    if placements:
        targeting["locations"] = list(placements)
    picked = places + exclude + [t for rows in include for t in rows]
    ids = [v for key in ("geolocations", "excluded_geolocations", "interests", "custom_audience_ids",
                         "excluded_custom_audience_ids") for v in targeting.get(key) or []]
    # Communities are named by their own names; reddit_described adds the r/.
    names = known(db, "reddit", ids, line.account) | {t.remote_id: t.name for t in picked if t.kind != "community"}
    notes = ["Its campaign shares one budget across its ad groups, so this line is an ad group in a new campaign of "
             "its own with the same objective."] if shared else []
    if not shared and campaign.get("configured_status") not in (None, "ACTIVE"):
        notes.append("Its campaign is paused, so the line runs only once someone turns the campaign on in Reddit Ads.")
    planned = group | {"targeting": targeting, "start_time": None}
    return targeting, names, reddit_create(api, line, group, campaign, bids, name, daily_cents, targeting), \
        reddit_described(planned, names), notes


def reddit_stored(api, line, sent, names):
    group = api.request("GET", f"{api.base}/ad_groups/{line.report_id}")["data"]
    spec = group.get("targeting") or {}

    def values(found, key):
        return {str(v).casefold() for v in found.get(key) or []}

    kept = all(values(sent, key) <= values(spec, key) for key in (
        "geolocations", "communities", "interests", "custom_audience_ids", "excluded_custom_audience_ids",
        "excluded_communities"))
    return reddit_described(group, names), kept


def reddit_holds_ads(api, line):
    ads = api.request("GET", f"{api.base}/ad_accounts/{line.account}/ads",
                      params={"ad_group_id": line.report_id, "page.size": 10}).get("data") or []
    return [ad for ad in ads if ad.get("configured_status") not in ("ARCHIVED", "DELETED")]
