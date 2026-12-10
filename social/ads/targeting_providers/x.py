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


# Creating a test line: a paused campaign holding one line item, copied from a registered line.

X_COPIED = ("objective", "product_type", "bid_strategy", "bid_amount_local_micro", "goal", "pay_by", "advertiser_domain",
            "primary_web_event_tag", "frequency_cap", "duration_in_days", "standard_delivery")
# Audience expansion isn't copied, so a new line reaches the audience it is labelled with.
# Targeting X adds together: a person matching any one of these is reached, within the line's places and ages.
X_UNION = set(WHO) - {"AGE", "GENDER", "LANGUAGE"}
X_KINDS = {"custom": "CUSTOM_AUDIENCE", "interest": "INTEREST", "location": "LOCATION"}


def x_source(api, line):
    """The registered line item, its campaign and its targeting, as X reports them."""
    from ...connections import X_ADS_RECONNECT

    if not api.x_can_write:
        raise ValueError(X_ADS_RECONNECT)
    item = api.request("GET", f"/accounts/{line.account}/line_items/{line.report_id}")["data"]
    campaign = api.request("GET", f"/accounts/{line.account}/campaigns/{line.budget_id}")["data"]
    if not campaign.get("funding_instrument_id"):
        raise ValueError("X didn't say how that campaign is paid for, so Studio can't copy it.")
    criteria = [c for c in cursor_pages(api, f"/accounts/{line.account}/targeting_criteria",
                                        {"line_item_ids": line.report_id, "count": 1000}) if not c.get("deleted")]
    return item, campaign, criteria


def x_targeting(criteria, places, include, exclude):
    """The new line item's criteria: the copied one's, with where or who replaced."""
    if len(include) > 1:
        raise ValueError("X reaches anyone who matches one of a line's audiences or interests, so give include as "
                         "one group.")
    if any(t.kind != "custom" for t in exclude):
        raise ValueError("On X, exclude custom audiences only.")
    kept = []
    for c in criteria:
        kind, excluded = c.get("targeting_type"), c.get("operator_type") == "NE"
        if (places and kind == "LOCATION" and not excluded) or (include and kind in X_UNION and not excluded) \
                or (exclude and kind == "CUSTOM_AUDIENCE" and excluded):
            continue
        kept.append({"targeting_type": kind, "targeting_value": str(c.get("targeting_value")),
                     "operator_type": c.get("operator_type") or "EQ", "name": c.get("name") or ""})
    for operator, rows in (("EQ", places + (include[0] if include else [])), ("NE", exclude)):
        kept += [{"targeting_type": X_KINDS[t.kind], "targeting_value": t.remote_id, "operator_type": operator,
                  "name": t.name} for t in rows]
    return kept


def later(value, at):
    """A copied end time, if it is still ahead."""
    return value if value and str(value) > at else None


def x_create(api, line, item, campaign, name, daily_cents, criteria):
    from datetime import datetime, timezone

    from .criteria import Refused

    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    chosen = item.get("placements") or []
    params = {key: item[key] for key in X_COPIED if item.get(key) not in (None, "", [])} | {
        "name": name, "entity_status": "ACTIVE", "start_time": at,  # Its campaign is paused, so nothing runs.
        "placements": ",".join(chosen) if isinstance(chosen, list) else chosen,
    }
    if item.get("categories"):
        params["categories"] = ",".join(item["categories"]) if isinstance(item["categories"], list) else item["categories"]
    if end := later(item.get("end_time"), at):
        params["end_time"] = end

    def send():
        try:
            made = api.request("POST", f"/accounts/{line.account}/campaigns", params={
                "funding_instrument_id": campaign["funding_instrument_id"], "name": name, "entity_status": "PAUSED",
                "daily_budget_amount_local_micro": daily_cents * 10000})["data"]
        except ValueError as exc:
            if "HTTP 4" in str(exc):
                raise Refused(f"X refused the line's campaign: {exc}") from None
            raise
        # From here a paused campaign exists, so a failure leaves the request uncertain.
        made_item = api.request("POST", f"/accounts/{line.account}/line_items",
                                params=params | {"campaign_id": made["id"]})["data"]
        if criteria:
            api.request("POST", f"/batch/accounts/{line.account}/targeting_criteria", body=[
                {"operation_type": "Create", "params": {k: v for k, v in c.items() if k != "name"}
                 | {"line_item_id": made_item["id"]}} for c in criteria])
        return str(made_item["id"]), str(made["id"])

    return send


def x_build(db, api, line, name, daily_cents, places, include, exclude, placements=(), hours=()):
    item, campaign, criteria = x_source(api, line)
    if placements:
        item = item | {"placements": list(placements)}
    sent = x_targeting(criteria, places, include, exclude)
    return sent, {}, x_create(api, line, item, campaign, name, daily_cents, sent), x_described(item, sent), []


def x_stored(api, line, sent, names):
    item = api.request("GET", f"/accounts/{line.account}/line_items/{line.report_id}")["data"]
    found = [c for c in cursor_pages(api, f"/accounts/{line.account}/targeting_criteria",
                                     {"line_item_ids": line.report_id, "count": 1000}) if not c.get("deleted")]

    def atoms(rows):
        return {(c.get("targeting_type"), str(c.get("targeting_value")), c.get("operator_type") or "EQ") for c in rows}

    return x_described(item, found), atoms(sent) <= atoms(found)


def x_holds_ads(api, line):
    return api.request("GET", f"/accounts/{line.account}/promoted_tweets",
                       params={"line_item_ids": line.report_id, "count": 1}).get("data")
