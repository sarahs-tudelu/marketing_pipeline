"""Read and search ChatGPT ad campaign targeting. ChatGPT targets by campaign: places, customer lists and
the apps and sites ads appear in. Its ad groups add context hints, which steer ads toward conversations."""

import time
from copy import deepcopy

from .criteria import dates, described, epoch_day, words

PLATFORMS = {
    "ios_app": "the ChatGPT iPhone app", "android_app": "the ChatGPT Android app", "web": "ChatGPT on the web",
    "desktop_web": "ChatGPT on desktop browsers", "ios_web": "ChatGPT in iPhone browsers",
    "android_web": "ChatGPT in Android browsers",
}


def when(value):
    """A campaign time as a date: ChatGPT gives seconds since 1970."""
    return epoch_day(value) if isinstance(value, (int, float)) or str(value or "").isdigit() else value


def chatgpt_described(campaign, names):
    spec = campaign.get("targeting") or {}

    def places_of(value):
        value = value or {}
        listed = [str(c) for c in value.get("countries") or []]
        return listed + [str(p.get("name") or names.get(str(p.get("id")), p.get("id"))) for p in value.get("include") or []
                         if isinstance(p, dict)]

    def audiences(value):
        return [names.get(str(i), str(i)) for i in (value or {}).get("ids") or []]

    who = []
    if chosen := audiences(spec.get("custom_audiences")):
        who.append("Audiences: " + ", ".join(chosen))
    if left := audiences(spec.get("excluded_custom_audiences")):
        who.append("not audiences: " + ", ".join(left))
    if left := places_of(spec.get("excluded_locations")):
        who.append("not in " + ", ".join(left))
    shows = [PLATFORMS.get(p, words(p)) for p in (spec.get("platforms") or {}).get("included") or []]
    runs = dates(when(campaign.get("start_time")), when(campaign.get("end_time")))
    return described(places_of(spec.get("locations")), who, [], shows or ["ChatGPT on every app and site"], runs)


def chatgpt_account(db, api, lines):
    found = {"lines": {}, "audiences": {}, "options": [], "problems": []}
    campaigns = {}
    for line in lines:
        try:
            campaigns[line.id] = api.request("GET", f"{api.base}/campaigns/{line.report_id}")
        except (ValueError, TypeError, KeyError) as exc:
            found["problems"].append(f"Campaign {line.report_id}: {exc}")
    try:
        rows, after = [], None
        while len(rows) < 2000:
            page = api.request("GET", api.base + "/custom_audiences",
                               params={"limit": 500} | ({"after": after} if after else {}))
            rows += page.get("data") or []
            after = page.get("last_id")
            if not page.get("has_more") or not after:
                break
        found["audiences"]["custom"] = [
            dict(remote_id=str(r["id"]), name=r.get("name"), detail="Customer list", usable=r.get("status") == "ready",
                 size=(r.get("matched_user_count_range") or {}).get("lower_bound")
                 if isinstance(r.get("matched_user_count_range"), dict) else None)
            for r in rows if r.get("id")
        ]
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Custom audiences: {exc}")
    names = {r["remote_id"]: r["name"] for r in found["audiences"].get("custom", []) if r.get("name")}
    for key, campaign in campaigns.items():
        found["lines"][key] = chatgpt_described(campaign, names)
    return found


def chatgpt_search(api, line, kind, query):
    if not query:
        raise ValueError("Say what to search for.")
    rows = api.request("GET", api.base + "/geo_lookup/search", params={"q": query, "limit": 20}).get("results") or []
    return [dict(kind="location", remote_id=str(r["id"]), name=r.get("canonical_name") or r.get("name") or r["id"],
                 detail=words(r.get("type"))) for r in rows if r.get("id")]


# A test line on ChatGPT is a new paused campaign, holding copies of the copied campaign's ad groups.
CHATGPT_COPIED = ("objective", "bidding_type", "billing_event_type", "mode", "description", "landing_page_configuration",
                  "enable_dynamic_creative", "conversion_event_setting_ids", "product_feed_id", "business_agent_id")
GROUP_COPIED = ("bidding_config", "context_hints", "description", "landing_page_configuration", "enable_dynamic_creative",
                "product_set")
TARGETING_KEYS = ("locations", "excluded_locations", "custom_audiences", "excluded_custom_audiences", "platforms")
MOST_GROUPS = 20


def chatgpt_groups(api, campaign_id):
    rows, after = [], None
    while len(rows) < 2000:
        page = api.request("GET", api.base + "/ad_groups",
                           params={"campaign_id": campaign_id, "limit": 500} | ({"after": after} if after else {}))
        rows += page.get("data") or []
        after = page.get("last_id")
        if not page.get("has_more") or not after:
            break
    return [row for row in rows if row.get("status") != "archived"]


def chatgpt_source(api, line):
    campaign = api.campaign()  # Also checks the account and its currency
    if (campaign.get("budget") or {}).get("daily_spend_limit_micros") is None:
        raise ValueError("Copy a ChatGPT campaign with a daily spending limit.")
    groups = chatgpt_groups(api, line.report_id)
    if not groups:
        raise ValueError("That ChatGPT campaign has no ad group to copy, so a copy couldn't hold ads.")
    if len(groups) > MOST_GROUPS:
        raise ValueError(f"Studio copies ChatGPT campaigns with at most {MOST_GROUPS} ad groups.")
    return campaign, groups


def chatgpt_targeting(spec, places, include, exclude):
    """A new campaign's targeting: the copied one's, with where or who replaced."""
    if len(include) > 1:
        raise ValueError("ChatGPT reaches anyone in one of a campaign's audiences, so give include as one group.")
    spec = {key: value for key, value in deepcopy(spec or {}).items() if key in TARGETING_KEYS and value is not None}
    if places:
        spec["locations"] = {"include": [{"id": t.remote_id, "name": t.name} for t in places]}
    if include:
        spec["custom_audiences"] = {"ids": [t.remote_id for t in include[0]]}
    if exclude:
        spec["excluded_custom_audiences"] = {"ids": [t.remote_id for t in exclude]}
    return spec


def chatgpt_create(api, line, campaign, groups, name, daily_cents, targeting):
    from ..campaign_providers import CampaignRejected
    from .criteria import Refused

    at = int(time.time())
    body = {key: campaign[key] for key in CHATGPT_COPIED if campaign.get(key) not in (None, "", [], {})} | {
        "name": name, "status": "paused", "budget": {"daily_spend_limit_micros": daily_cents * 10000},
        "targeting": targeting}
    for key in ("start_time", "end_time"):
        if str(campaign.get(key) or "").isdigit() and int(campaign[key]) > at:
            body[key] = int(campaign[key])  # A start or end still ahead

    def send():
        try:
            made = str(api.request("POST", api.base + "/campaigns", json=body)["id"])
        except CampaignRejected as exc:
            raise Refused(f"ChatGPT Ads refused the line: {exc}") from None
        try:
            for group in groups:
                api.request("POST", api.base + "/ad_groups", json={
                    key: group[key] for key in GROUP_COPIED if group.get(key) not in (None, "", [], {})
                } | {"campaign_id": made, "name": group["name"], "status": "active"})  # Its campaign is paused.
        except CampaignRejected as exc:
            # Archived, so nothing half-made is left. If that fails too, the request stays uncertain.
            api.request("POST", f"{api.base}/campaigns/{made}/archive")
            raise Refused(f"ChatGPT Ads refused the line's ad groups: {exc}") from None
        return made

    return send


def chatgpt_build(db, api, line, name, daily_cents, places, include, exclude, placements=(), hours=()):
    from .criteria import known

    campaign, groups = chatgpt_source(api, line)
    targeting = chatgpt_targeting(campaign.get("targeting"), places, include, exclude)
    if placements:
        targeting["platforms"] = {"included": list(placements)}
    audiences = [i for key in ("custom_audiences", "excluded_custom_audiences") for i in (targeting.get(key) or {}).get("ids") or []]
    names = known(db, "chatgpt", audiences, line.account) | {t.remote_id: t.name for rows in include for t in rows} | {
        t.remote_id: t.name for t in exclude}
    planned = campaign | {"targeting": targeting, "start_time": None}
    notes = [f"Copies the campaign's {len(groups)} ad group{'s' if len(groups) != 1 else ''} and their context "
             "hints. Its ads aren't copied: the experiment's ads go here."]
    return targeting, names, chatgpt_create(api, line, campaign, groups, name, daily_cents, targeting), \
        chatgpt_described(planned, names), notes


def chatgpt_stored(api, line, sent, names):
    campaign = api.request("GET", f"{api.base}/campaigns/{line.report_id}")
    spec = campaign.get("targeting") or {}

    def ids(value, key):
        return {str(item.get("id") if isinstance(item, dict) else item) for item in (value or {}).get(key) or []}

    kept = ids(sent.get("locations"), "include") <= ids(spec.get("locations"), "include") and all(
        ids(sent.get(key), "ids") <= ids(spec.get(key), "ids") for key in ("custom_audiences", "excluded_custom_audiences"))
    return chatgpt_described(campaign, names), kept


def chatgpt_holds_ads(api, line):
    for group in chatgpt_groups(api, line.report_id):
        ads = api.request("GET", api.base + "/ads", params={"ad_group_id": group["id"], "limit": 10}).get("data") or []
        if any(ad.get("status") != "archived" for ad in ads):
            return True
    return False
