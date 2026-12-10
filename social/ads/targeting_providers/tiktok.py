"""Read and search TikTok ad group targeting."""

import json

from .criteria import dates, described, hours, known, words

PLACEMENTS = {
    "PLACEMENT_TIKTOK": "TikTok",
    "PLACEMENT_PANGLE": "Pangle (partner apps)",
    "PLACEMENT_GLOBAL_APP_BUNDLE": "TikTok's partner app bundle",
}
AGES = {
    "AGE_13_17": "13–17", "AGE_18_24": "18–24", "AGE_25_34": "25–34", "AGE_35_44": "35–44", "AGE_45_54": "45–54",
    "AGE_55_100": "55+",
}


def dayparts(code):
    """TikTok's day-and-hour schedule: 336 characters, a half hour each, Monday to Sunday, 1 where ads run."""
    code = str(code or "")
    if len(code) != 336 or set(code) <= {"0"} or set(code) <= {"1"}:
        return []
    slots = []
    for day in range(7):
        half, start = code[day * 48:(day + 1) * 48], None
        for i, on in enumerate(half + "0"):
            if on == "1" and start is None:
                start = i
            elif on != "1" and start is not None:
                slots.append((day, start * 30, i * 30))
                start = None
    return hours(slots)


def tiktok_described(group, names):
    def named(values):
        return ", ".join(names.get(str(v), str(v)) for v in values)

    places = [names.get(str(v), str(v)) for v in (group.get("location_ids") or []) + (group.get("zipcode_ids") or [])]
    who = []
    chosen = [AGES.get(a, words(a)) for a in group.get("age_groups") or []]
    if chosen and len(chosen) < len(AGES) - 1:
        who.append("Ages " + ", ".join(chosen))
    who += {"GENDER_MALE": ["Men"], "GENDER_FEMALE": ["Women"]}.get(group.get("gender"), [])
    if group.get("languages"):
        who.append("Languages: " + ", ".join(str(code).upper() for code in group["languages"]))
    if group.get("interest_category_ids"):
        who.append("Interests: " + named(group["interest_category_ids"]))
    if group.get("interest_keyword_ids"):
        who.append("Interest keywords: " + named(group["interest_keyword_ids"]))
    if group.get("audience_ids"):
        who.append("Audiences: " + named(group["audience_ids"]))
    if group.get("excluded_audience_ids"):
        who.append("not Audiences: " + named(group["excluded_audience_ids"]))
    if group.get("placement_type") == "PLACEMENT_TYPE_AUTOMATIC":
        shows = ["TikTok's automatic placements"]
    else:
        shows = [PLACEMENTS.get(p, words(p)) for p in group.get("placements") or []] or ["TikTok"]
    if group.get("search_result_enabled"):
        shows.append("TikTok search results")
    systems = [words(s) if s != "IOS" else "iOS" for s in group.get("operating_systems") or []]
    if systems:
        shows.append(", ".join(systems) + " only")
    end = group.get("schedule_end_time") if group.get("schedule_type") == "SCHEDULE_START_END" else None
    runs = dates(group.get("schedule_start_time"), end) + dayparts(group.get("dayparting"))
    return described(places, who, [], shows, runs)


def tiktok_names(db, api, account, groups):
    """Names for the places, interests and keywords the ad groups use, asking TikTok for those not yet read."""
    places = {str(v) for g in groups for v in (g.get("location_ids") or []) + (g.get("zipcode_ids") or [])}
    interests = {str(v) for g in groups for v in g.get("interest_category_ids") or []}
    keywords = {str(v) for g in groups for v in g.get("interest_keyword_ids") or []}
    names, learned = known(db, "tiktok", places | interests | keywords), []
    missing = sorted(places - set(names))
    for group in groups:
        asked = [p for p in missing if p in {str(v) for v in (group.get("location_ids") or [])
                                              + (group.get("zipcode_ids") or [])}]
        if not asked:
            continue
        try:
            campaign = api.request("GET", "/campaign/get/", params={
                "advertiser_id": account, "filtering": json.dumps({"campaign_ids": [str(group["campaign_id"])]})
            })["list"][0]
            found = api.request("POST", "/tool/targeting/info/", body={
                "advertiser_id": account, "targeting_ids": asked, "scene": "GEO",
                "objective_type": campaign["objective_type"], "placements": group.get("placements") or ["PLACEMENT_TIKTOK"],
            })
        except (ValueError, TypeError, KeyError, IndexError):
            break  # IDs still say where. Names are a courtesy.
        for tag in found.get("targeting_tag_list") or []:
            geo = tag.get("geo") or {}
            if geo.get("geo_id") and tag.get("name"):
                names[str(geo["geo_id"])] = tag["name"]
                learned.append(dict(kind="location", remote_id=str(geo["geo_id"]), name=tag["name"],
                                    detail=words(geo.get("geo_type"))))
        missing = [p for p in missing if p not in names]
    if interests - set(names):
        try:
            listed = api.request("GET", "/tool/interest_category/", params={
                "advertiser_id": account, "version": 2, "language": "en"}).get("interest_categories") or []
        except ValueError:
            listed = []
        for row in listed:
            key = str(row.get("interest_category_id"))
            if key in interests and row.get("interest_category_name"):
                names[key] = row["interest_category_name"]
                learned.append(dict(kind="interest", remote_id=key, name=row["interest_category_name"]))
    asked = sorted(keywords - set(names))[:50]
    if asked:
        try:
            listed = api.request("GET", "/tool/interest_keyword/get/", params={
                "advertiser_id": account,
                "keyword_query": json.dumps([{"keyword_id": k, "language": "en"} for k in asked]),
            }).get("keywords") or []
        except ValueError:
            listed = []
        for row in listed:
            if row.get("keyword_id") and row.get("keyword"):
                names[str(row["keyword_id"])] = row["keyword"]
                learned.append(dict(kind="interest_keyword", remote_id=str(row["keyword_id"]), name=row["keyword"]))
    return names, learned


def numbered_pages(api, path, params, key, limit=1000):
    rows = []
    for page in range(1, 50):
        data = api.request("GET", path, params=params | {"page": page, "page_size": 100})
        rows += data.get(key) or []
        if page >= int((data.get("page_info") or {}).get("total_page") or 1) or len(rows) >= limit:
            break
    return rows[:limit]


def tiktok_account(db, api, lines):
    account = lines[0].account
    found = {"lines": {}, "audiences": {}, "options": [], "problems": []}
    groups = {}
    try:
        listed = api.request("GET", "/adgroup/get/", params={
            "advertiser_id": account, "page_size": 1000,
            "filtering": json.dumps({"adgroup_ids": [line.budget_id for line in lines]}),
        }).get("list") or []
        by_id = {str(g.get("adgroup_id")): g for g in listed}
        for line in lines:
            if line.budget_id in by_id:
                groups[line.id] = by_id[line.budget_id]
            else:
                found["problems"].append(f"Ad group {line.budget_id}: TikTok didn't return it.")
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Ad groups: {exc}")
    try:
        audiences = numbered_pages(api, "/dmp/custom_audience/list/", {"advertiser_id": account}, "list")
        found["audiences"]["custom"] = [
            dict(remote_id=str(r["audience_id"]), name=r.get("name"), size=r.get("cover_num"),
                 detail=r.get("audience_type") or "Custom audience", usable=bool(r.get("is_valid")))
            for r in audiences if r.get("audience_id")
        ]
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Custom audiences: {exc} TikTok shares them only with apps that have its "
                                 "Audience Management permission.")
    names, found["options"] = tiktok_names(db, api, account, list(groups.values()))
    names |= {r["remote_id"]: r["name"] for r in found["audiences"].get("custom", []) if r.get("name")}
    for key, group in groups.items():
        found["lines"][key] = tiktok_described(group, names)
    return found


def tiktok_search(api, line, kind, query):
    if not query:
        raise ValueError("Say what to search for.")
    if kind == "interest":
        data = api.request("GET", "/targeting/search/", params={
            "advertiser_id": line.account, "targeting_type": "INTEREST_AND_BEHAVIOR",
            "sub_targeting_types": json.dumps(["GENERAL_INTEREST"]), "search_keywords": json.dumps([query]),
            "language": "en"})
        general = data.get("general_interest") or {}
        rows = [r for found in (general.get("search_result") or {}).values() for r in found] or general.get("list_result") or []
        return [dict(kind="interest", remote_id=str(r["id"]), name=r.get("name") or r["id"],
                     detail=f"Level {r['level']}" if r.get("level") else "")
                for r in rows if r.get("id")][:20]
    group = api.request("GET", "/adgroup/get/", params={
        "advertiser_id": line.account, "filtering": json.dumps({"adgroup_ids": [line.budget_id]})})["list"][0]
    campaign = api.request("GET", "/campaign/get/", params={
        "advertiser_id": line.account, "filtering": json.dumps({"campaign_ids": [str(group["campaign_id"])]})})["list"][0]
    data = api.request("POST", "/tool/targeting/search/", body={
        "advertiser_id": line.account, "objective_type": campaign["objective_type"],
        "placements": group.get("placements") or ["PLACEMENT_TIKTOK"], "search_type": "FUZZY_SEARCH",
        "keywords": [query]})
    return [dict(kind="location", remote_id=str(tag["geo"]["geo_id"]), name=tag.get("name") or tag["geo"]["geo_id"],
                 detail=" · ".join(filter(None, [words(tag["geo"].get("geo_type")), tag["geo"].get("description")])))
            for tag in data.get("targeting_tag_list") or [] if (tag.get("geo") or {}).get("geo_id")][:20]


# Creating a test line: a paused ad group in the registered ad group's campaign, with its own daily budget.

TIKTOK_COPIED = (
    "campaign_id", "promotion_type", "promotion_target_type", "optimization_goal", "optimization_event", "pixel_id",
    "billing_event", "bid_type", "bid_price", "conversion_bid_price", "deep_bid_type", "roas_bid", "pacing",
    "placement_type", "placements", "search_result_enabled", "age_groups", "gender", "languages", "location_ids",
    "zipcode_ids", "interest_category_ids", "interest_keyword_ids", "purchase_intention_keyword_ids", "actions",
    "audience_ids", "excluded_audience_ids", "operating_systems", "network_types", "device_price_ranges",
    "spending_power", "household_income", "dayparting", "frequency", "frequency_schedule", "brand_safety_type",
    "comment_disabled", "video_download_disabled", "share_disabled", "click_attribution_window",
    "view_attribution_window", "attribution_event_count", "app_id", "is_hfss",
)
TIKTOK_WHO = {"custom": "audience_ids", "interest": "interest_category_ids"}
TIKTOK_SMALLEST = 2000  # TikTok's smallest daily budget for an ad group, in cents


def tiktok_source(api, line):
    group = api.request("GET", "/adgroup/get/", params={
        "advertiser_id": line.account, "filtering": json.dumps({"adgroup_ids": [line.budget_id]})})["list"][0]
    campaign = api.request("GET", "/campaign/get/", params={
        "advertiser_id": line.account, "filtering": json.dumps({"campaign_ids": [str(group["campaign_id"])]})})["list"][0]
    if campaign.get("budget_optimize_on") or group.get("budget_mode") not in {"BUDGET_MODE_DAY",
                                                                             "BUDGET_MODE_DYNAMIC_DAILY_BUDGET"}:
        raise ValueError("That ad group's campaign holds the budget, so a new ad group can't have a daily budget of its "
                         "own. Copy a line whose ad group has its own daily budget.")
    return group


def tiktok_targeting(group, places, include, exclude):
    """The fields a new ad group replaces: where, who, or who it leaves out."""
    changed = {}
    if places:
        changed |= {"location_ids": [t.remote_id for t in places], "zipcode_ids": []}
    if include:
        kinds = [{t.kind for t in rows} for rows in include]
        if any(len(k) != 1 for k in kinds) or len({next(iter(k)) for k in kinds}) != len(kinds) \
                or not set().union(*kinds) <= set(TIKTOK_WHO):
            raise ValueError("On TikTok, give at most one include group of custom audiences and one of interests. "
                             "TikTok reaches people who match any audience in a group and the interests too.")
        changed |= {field: [] for field in ("audience_ids", "interest_category_ids", "interest_keyword_ids",
                                            "purchase_intention_keyword_ids", "actions")}
        for rows in include:
            changed[TIKTOK_WHO[rows[0].kind]] = [t.remote_id for t in rows]
    if exclude:
        if any(t.kind != "custom" for t in exclude):
            raise ValueError("On TikTok, exclude custom audiences only.")
        changed["excluded_audience_ids"] = [t.remote_id for t in exclude]
    return {key: group.get(key) for key in TIKTOK_COPIED if group.get(key) not in (None, "", [])} | changed


def tiktok_create(api, line, group, name, daily_cents, fields):
    from datetime import datetime, timezone

    from .criteria import Refused

    if daily_cents < TIKTOK_SMALLEST:
        raise ValueError(f"TikTok's smallest daily budget for an ad group is ${TIKTOK_SMALLEST // 100}.")
    at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    payload = dict(fields)
    if payload.get("placement_type") == "PLACEMENT_TYPE_AUTOMATIC":
        payload.pop("placements", None)  # TikTok chooses them.
    end = group.get("schedule_end_time") if group.get("schedule_type") == "SCHEDULE_START_END" else None
    payload |= {"advertiser_id": line.account, "adgroup_name": name, "operation_status": "DISABLE",
                "budget_mode": "BUDGET_MODE_DAY", "budget": daily_cents / 100, "schedule_start_time": at}
    payload |= ({"schedule_type": "SCHEDULE_START_END", "schedule_end_time": end} if end and end > at
                else {"schedule_type": "SCHEDULE_FROM_NOW"})

    def send():
        try:
            made = api.request("POST", "/adgroup/create/", body=payload)
        except ValueError as exc:
            if "rejected" in str(exc) or "HTTP 4" in str(exc):
                raise Refused(f"TikTok refused the line: {exc}") from None
            raise
        return str(made["adgroup_id"])

    return send


def tiktok_build(db, api, line, name, daily_cents, places, include, exclude, placements=(), hours=()):
    from .criteria import half_hours

    group = tiktok_source(api, line)
    fields = tiktok_targeting(group, places, include, exclude)
    if list(placements) == ["automatic"]:
        fields = {k: v for k, v in fields.items() if k != "placements"} | {"placement_type": "PLACEMENT_TYPE_AUTOMATIC"}
    elif placements:
        fields |= {"placement_type": "PLACEMENT_TYPE_NORMAL", "placements": list(placements)}
    if hours:
        fields["dayparting"] = half_hours(hours)
    names = {t.remote_id: t.name for t in places + exclude + [t for rows in include for t in rows]}
    names = known(db, "tiktok", [v for key in ("location_ids", "interest_category_ids", "audience_ids")
                                 for v in fields.get(key) or []], line.account) | names
    send = tiktok_create(api, line, group, name, daily_cents, fields)
    return fields, names, send, tiktok_described(fields, names), []


def tiktok_stored(api, line, sent, names):
    group = api.request("GET", "/adgroup/get/", params={
        "advertiser_id": line.account, "filtering": json.dumps({"adgroup_ids": [line.budget_id]})})["list"][0]
    kept = all({str(v) for v in sent.get(key) or []} <= {str(v) for v in group.get(key) or []}
               for key in ("location_ids", "audience_ids", "excluded_audience_ids", "interest_category_ids"))
    return tiktok_described(group, names), kept


def tiktok_holds_ads(api, line):
    return api.request("GET", "/ad/get/", params={
        "advertiser_id": line.account, "filtering": json.dumps({"adgroup_ids": [line.budget_id]}), "page_size": 1,
    }).get("list")
