"""Read and search ChatGPT ad campaign targeting. ChatGPT targets by campaign: places, customer lists and
the apps and sites ads appear in. Its ad groups add context hints, which steer ads toward conversations."""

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
