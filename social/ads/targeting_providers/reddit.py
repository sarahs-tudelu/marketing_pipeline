"""Read and search Reddit ad group targeting."""

from urllib.parse import urljoin

from .criteria import dates, described, hours, known, words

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
