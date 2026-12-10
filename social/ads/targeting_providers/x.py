"""Read and search X ad targeting. On X a line is one line item, in a campaign that holds its budget."""

from collections import defaultdict

from .criteria import dates, described, words

PLACEMENTS = {
    "ALL_ON_TWITTER": "everywhere on X",
    "TWITTER_TIMELINE": "X home timelines",
    "TWITTER_SEARCH": "X search results",
    "TWITTER_PROFILE": "X profiles",
    "TWITTER_REPLIES": "X replies",
    "PUBLISHER_NETWORK": "X's publisher network (partner apps)",
}
# What each kind of criterion says about who sees the ads. Location, devices and platforms are said apart.
WHO = {
    "AGE": "Ages",
    "GENDER": "Gender",
    "LANGUAGE": "Languages",
    "INTEREST": "Interests",
    "BROAD_KEYWORD": "Keywords",
    "PHRASE_KEYWORD": "Keywords",
    "EXACT_KEYWORD": "Keywords",
    "UNORDERED_KEYWORD": "Keywords",
    "FOLLOWERS_OF_USER": "Followers of",
    "SIMILAR_TO_FOLLOWERS_OF_USER": "People like the followers of",
    "CUSTOM_AUDIENCE": "Audiences",
    "CUSTOM_AUDIENCE_EXPANDED": "People like the audiences",
    "CONVERSATION": "Conversation topics",
    "EVENT": "Events",
    "TV_SHOW": "TV shows",
    "ENGAGEMENT_TYPE": "Engagement",
    "USER_ENGAGEMENT": "People who engaged with posts",
    "CAMPAIGN_ENGAGEMENT": "People who engaged with campaigns",
}
DEVICES = {"PLATFORM", "DEVICE", "PLATFORM_VERSION", "NETWORK_OPERATOR", "WIFI_ONLY"}


def cursor_pages(api, path, params, limit=2000):
    rows, cursor = [], None
    while len(rows) < limit:
        data = api.request("GET", path, params=params | ({"cursor": cursor} if cursor else {}))
        rows += data.get("data") or []
        cursor = data.get("next_cursor")
        if not cursor:
            break
    return rows[:limit]


def x_described(item, criteria):
    """A line item's targeting in words: its criteria, placements and dates."""
    places, left, who, shows = [], [], defaultdict(list), []
    for c in criteria:
        kind, name = c.get("targeting_type"), str(c.get("name") or c.get("targeting_value") or "")
        excluded = c.get("operator_type") == "NE"
        if kind == "LOCATION":
            (left if excluded else places).append(name)
        elif kind in DEVICES:
            shows.append(("not on " if excluded else "on ") + name)
        elif kind in WHO:
            if kind == "GENDER":
                name = {"1": "Men", "2": "Women"}.get(str(c.get("targeting_value")), name)
            label = WHO[kind] if not excluded else "not " + WHO[kind].lower()
            if kind == "EXACT_KEYWORD":
                name += " (exact)"
            elif kind == "PHRASE_KEYWORD":
                name = f"“{name}”"
            who[label].append(name)
        elif kind:
            who[words(kind)].append(name)
    lines = [f"{label}: {', '.join(names)}" if label != "Gender" else ", ".join(names) for label, names in who.items()]
    if left:
        lines.append("not in " + ", ".join(left))
    chosen = item.get("placements") or []
    chosen = chosen.split(",") if isinstance(chosen, str) else chosen
    where = [PLACEMENTS.get(p, words(p)) for p in chosen] or ["everywhere on X"]
    notes = []
    if str(item.get("audience_expansion") or "").upper() in {"BROAD", "DEFINED", "EXPANDED"}:
        notes.append("X's audience expansion is on, so X may show these ads beyond this targeting.")
    return described(places, lines, notes, where + shows, dates(item.get("start_time"), item.get("end_time")))


def x_account(db, api, lines):
    account = lines[0].account
    found = {"lines": {}, "audiences": {}, "options": [], "problems": []}
    items = {}
    for line in lines:
        try:
            items[line.id] = api.request("GET", f"/accounts/{account}/line_items/{line.report_id}")["data"]
        except (ValueError, TypeError, KeyError) as exc:
            found["problems"].append(f"Line item {line.report_id}: {exc}")
    criteria = defaultdict(list)
    if items:
        ids = [line.report_id for line in lines if line.id in items]
        try:
            for c in cursor_pages(api, f"/accounts/{account}/targeting_criteria",
                                  {"line_item_ids": ",".join(ids), "count": 1000}):
                if not c.get("deleted"):
                    criteria[str(c.get("line_item_id"))].append(c)
        except (ValueError, TypeError, KeyError) as exc:
            found["problems"].append(f"Targeting: {exc}")
            items = {}
    for line in lines:
        if line.id in items:
            found["lines"][line.id] = x_described(items[line.id], criteria[line.report_id])
    try:
        audiences = cursor_pages(api, f"/accounts/{account}/custom_audiences", {"count": 1000})
        found["audiences"]["custom"] = [
            dict(remote_id=r["id"], name=r.get("name"), size=r.get("audience_size"),
                 detail=words(r.get("audience_type")) or "Custom audience", usable=bool(r.get("targetable")))
            for r in audiences if r.get("id") and not r.get("deleted")
        ]
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Custom audiences: {exc} X shares them only with apps that have Custom Audiences "
                                 "access.")
    return found


def x_search(api, line, kind, query):
    if not query:
        raise ValueError("Say what to search for.")
    path = {"location": "/targeting_criteria/locations", "interest": "/targeting_criteria/interests"}[kind]
    rows = api.request("GET", path, params={"q": query, "count": 20}).get("data") or []
    return [
        dict(kind=kind, remote_id=r["targeting_value"], name=r.get("name") or r["targeting_value"],
             detail=" · ".join(filter(None, [words(r.get("location_type")), r.get("country_code")])))
        for r in rows if r.get("targeting_value")
    ]
