"""Read and search Google Ads targeting, for Google and YouTube lines. A line is one campaign: places,
schedule, devices and networks sit on the campaign; keywords, audiences, ages and genders on its ad groups."""

import re
from collections import defaultdict

from .criteria import DAYS, dates, described, hours, known, words

NETWORKS = (("targetGoogleSearch", "Google Search"), ("targetSearchNetwork", "Google search partners"),
            ("targetContentNetwork", "the Google Display Network"), ("targetYoutube", "YouTube"),
            ("targetGoogleTvNetwork", "Google TV"))
CHANNELS = {"youtubeInStream": "YouTube in-stream", "youtubeInFeed": "YouTube in-feed", "youtubeShorts": "YouTube Shorts",
            "discover": "Discover", "gmail": "Gmail", "display": "the Google Display Network", "maps": "Google Maps"}
STRATEGIES = {"ALL_CHANNELS": "all Google channels (YouTube, Discover, Gmail, Display, Maps)",
              "ALL_OWNED_AND_OPERATED_CHANNELS": "Google's own channels (YouTube, Discover, Gmail, Maps)"}
AUTOMATIC = {"PERFORMANCE_MAX": "Google's automatic placements across its networks",
             "SMART": "Google's automatic placements across its networks",
             "DEMAND_GEN": "all Google channels (YouTube, Discover, Gmail, Display, Maps)"}
AGES = {"AGE_RANGE_18_24": "18–24", "AGE_RANGE_25_34": "25–34", "AGE_RANGE_35_44": "35–44",
        "AGE_RANGE_45_54": "45–54", "AGE_RANGE_55_64": "55–64", "AGE_RANGE_65_UP": "65+",
        "AGE_RANGE_UNDETERMINED": "unknown age"}
MINUTES = {"ZERO": 0, "FIFTEEN": 15, "THIRTY": 30, "FORTY_FIVE": 45}
AUDIENCES = {"USER_LIST", "USER_INTEREST", "CUSTOM_AUDIENCE", "COMBINED_AUDIENCE", "AUDIENCE", "CUSTOM_AFFINITY",
             "CUSTOM_INTENT", "LIFE_EVENT"}
SITES = {"PLACEMENT", "YOUTUBE_CHANNEL", "YOUTUBE_VIDEO", "MOBILE_APPLICATION", "MOBILE_APP_CATEGORY"}
CAMPAIGN = (
    "customer.time_zone, campaign.id, campaign.advertising_channel_type, campaign.network_settings.target_google_search, "
    "campaign.network_settings.target_search_network, campaign.network_settings.target_content_network, "
    "campaign.network_settings.target_youtube, campaign.network_settings.target_google_tv_network, "
    "campaign.geo_target_type_setting.positive_geo_target_type, campaign.targeting_setting.target_restrictions"
)
CRITERION = "{0}.type, {0}.negative, {0}.display_name, {0}.bid_modifier, {0}.keyword.text, {0}.keyword.match_type"
CAMPAIGN_CRITERIA = (
    ", campaign_criterion.location.geo_target_constant, campaign_criterion.proximity.radius, campaign_criterion.proximity.radius_units, "
    "campaign_criterion.ad_schedule.day_of_week, campaign_criterion.ad_schedule.start_hour, "
    "campaign_criterion.ad_schedule.start_minute, campaign_criterion.ad_schedule.end_hour, "
    "campaign_criterion.ad_schedule.end_minute, campaign_criterion.device.type"
)
GROUP_CRITERIA = ", ad_group_criterion.age_range.type, ad_group_criterion.gender.type, ad_group.targeting_setting.target_restrictions"
CHANNEL = "ad_group.demand_gen_ad_group_settings.channel_controls."


def snake(name):
    return re.sub(r"([A-Z])", r"_\1", name).lower()


def gaql(api, query, limit=5000):
    rows, token = [], None
    while len(rows) < limit:
        data = api.request("POST", api.base + "/googleAds:search", json={"query": query} | ({"pageToken": token} if token else {}))
        rows += data.get("results") or []
        token = data.get("nextPageToken")
        if not token:
            break
    return rows[:limit]


def tail(resource):
    return str(resource or "").rsplit("/", 1)[-1]


def bid_only(*holders):
    """Whether audiences only change bids (Google's Observation) instead of limiting who sees the ads."""
    return any(r.get("targetingDimension") == "AUDIENCE" and r.get("bidOnly")
               for holder in holders for r in ((holder or {}).get("targetingSetting") or {}).get("targetRestrictions") or [])


def modifier(row):
    value = row.get("bidModifier")
    return None if value in (None, "") else float(value)


def google_described(campaign, criteria, groups, names, channels=()):
    places, left, languages, audiences, excluded, topics, sites = [], [], [], [], [], [], []
    keywords, negatives, ages, genders, slots, bids, shows = [], 0, [], [], [], [], []
    for row in criteria:
        c = row.get("campaignCriterion") or row.get("adGroupCriterion") or {}
        kind, negative, name = c.get("type"), bool(c.get("negative")), c.get("displayName") or ""
        change = modifier(c)
        if kind == "LOCATION":
            geo = tail((c.get("location") or {}).get("geoTargetConstant"))
            (left if negative else places).append(name or names.get(geo) or f"Place {geo}")
        elif kind == "PROXIMITY":
            near = c.get("proximity") or {}
            unit = "miles" if near.get("radiusUnits") == "MILES" else "km"
            (left if negative else places).append(f"Within {near.get('radius')} {unit} of {name or 'a point'}")
        elif kind == "LANGUAGE":
            languages.append(name)
        elif kind == "AD_SCHEDULE":
            s = c.get("adSchedule") or {}
            day = str(s.get("dayOfWeek") or "")[:3].capitalize()
            if day in DAYS:
                slots.append((DAYS.index(day), int(s.get("startHour") or 0) * 60 + MINUTES.get(s.get("startMinute"), 0),
                              int(s.get("endHour") or 0) * 60 + MINUTES.get(s.get("endMinute"), 0)))
            if change and change != 1:
                bids.append(f"{(change - 1) * 100:+.0f}% {day} {s.get('startHour')}:00–{s.get('endHour')}:00")
        elif kind == "DEVICE":
            device = {"MOBILE": "phones", "DESKTOP": "computers", "TABLET": "tablets", "CONNECTED_TV": "TV screens"}.get(
                (c.get("device") or {}).get("type"), words((c.get("device") or {}).get("type")).lower())
            if change == 0:
                shows.append("not on " + device)
            elif change and change != 1:
                bids.append(f"{(change - 1) * 100:+.0f}% on {device}")
        elif kind == "KEYWORD":
            if negative:
                negatives += 1
            else:
                k = c.get("keyword") or {}
                text = k.get("text") or name
                keywords.append({"EXACT": f"[{text}]", "PHRASE": f"“{text}”"}.get(k.get("matchType"), text))
        elif kind == "AGE_RANGE":
            label = AGES.get((c.get("ageRange") or {}).get("type"), name)
            ages.append(("not " if negative else "") + label)
        elif kind == "GENDER":
            label = {"MALE": "men", "FEMALE": "women", "UNDETERMINED": "unknown gender"}.get(
                (c.get("gender") or {}).get("type"), name.lower())
            genders.append(("not " if negative else "") + label)
        elif kind in AUDIENCES:
            (excluded if negative else audiences).append(name or words(kind))
        elif kind == "TOPIC":
            topics.append(("not " if negative else "") + name)
        elif kind in SITES:
            sites.append(("not " if negative else "") + name)
    who = []
    # Ad groups list every age they show ads to, so a narrower range shows as ages left out.
    left_out = list(dict.fromkeys(a for a in ages if a.startswith("not ")))
    chosen = list(dict.fromkeys(a for a in ages if not a.startswith("not ")))
    if left_out:
        who.append("Ages: " + ", ".join(left_out))
    elif chosen and len(chosen) < len(AGES):
        who.append("Ages " + ", ".join(chosen))
    if genders and any(g.startswith("not ") for g in genders):
        who.append(", ".join(dict.fromkeys(g for g in genders if g.startswith("not "))).capitalize())
    if languages:
        who.append("Languages: " + ", ".join(dict.fromkeys(languages)))
    if keywords:
        listed = list(dict.fromkeys(keywords))
        who.append("Keywords: " + ", ".join(listed[:8]) + (f" and {len(listed) - 8} more" if len(listed) > 8 else ""))
    if negatives:
        who.append(f"Excludes searches with {negatives} negative keyword{'s' if negatives != 1 else ''}")
    if audiences:
        observed = bid_only(campaign.get("campaign"), *groups)
        who.append(("Observes audiences (bids only): " if observed else "Audiences: ") + ", ".join(dict.fromkeys(audiences)))
    if excluded:
        who.append("not audiences: " + ", ".join(dict.fromkeys(excluded)))
    if topics:
        who.append("Topics: " + ", ".join(dict.fromkeys(topics)))
    if left:
        who.append("not in " + ", ".join(dict.fromkeys(left)))
    settings = (campaign.get("campaign") or {}).get("networkSettings") or {}
    reach = [label for key, label in NETWORKS if settings.get(key)]
    channel = (campaign.get("campaign") or {}).get("advertisingChannelType")
    reach = list(channels) or reach or [AUTOMATIC.get(channel, "Google's networks")]
    if sites:
        reach.append("on " + ", ".join(dict.fromkeys(sites[:10])))
    notes = []
    target = ((campaign.get("campaign") or {}).get("geoTargetTypeSetting") or {}).get("positiveGeoTargetType")
    if target == "PRESENCE_OR_INTEREST" and places:
        notes.append("Also reaches people searching for or interested in these places, not only people in them.")
    if bids:
        notes.append("Bid adjustments: " + "; ".join(bids) + ".")
    zone = (campaign.get("customer") or {}).get("timeZone") or "the account's time"
    runs = dates(*campaign.get("_dates", (None, None))) + hours(slots, zone)
    return described(list(dict.fromkeys(places)), who, notes, reach + shows, runs)


def campaign_dates(api, campaign_id):
    """The campaign's first and last day, under whichever field names this API version uses."""
    for fields in (("start_date", "end_date"), ("start_date_time", "end_date_time")):
        try:
            rows = gaql(api, f"SELECT campaign.{fields[0]}, campaign.{fields[1]} FROM campaign WHERE campaign.id = {campaign_id}")
        except ValueError:
            continue
        row = (rows[0] if rows else {}).get("campaign") or {}
        camel = [re.sub(r"_(\w)", lambda m: m.group(1).upper(), f) for f in fields]
        return row.get(camel[0]), row.get(camel[1])
    return None, None


def demand_gen_channels(api, campaign_id):
    try:
        rows = gaql(api, f"SELECT {CHANNEL}channel_strategy, "
                         + ", ".join(f"{CHANNEL}selected_channels.{snake(k)}" for k in CHANNELS)
                         + f" FROM ad_group WHERE campaign.id = {campaign_id} AND ad_group.status != 'REMOVED'")
    except ValueError:
        return []
    found = []
    for row in rows:
        controls = (((row.get("adGroup") or {}).get("demandGenAdGroupSettings") or {}).get("channelControls") or {})
        chosen = [label for key, label in CHANNELS.items() if (controls.get("selectedChannels") or {}).get(key)]
        found += chosen or [STRATEGIES.get(controls.get("channelStrategy"), STRATEGIES["ALL_CHANNELS"])]
    return list(dict.fromkeys(found))


def place_names(db, api, criteria):
    """Names for places Google listed without one, asking Google for those Studio hasn't read before."""
    rows = [row.get("campaignCriterion") or row.get("adGroupCriterion") or {} for row in criteria]
    wanted = {tail((c.get("location") or {}).get("geoTargetConstant")) for c in rows if not c.get("displayName")}
    wanted.discard("")
    names, learned = known(db, "google", wanted), []
    missing = sorted(i for i in wanted - set(names) if i.isdigit())
    if missing:
        try:
            rows = gaql(api, "SELECT geo_target_constant.id, geo_target_constant.canonical_name, "
                             "geo_target_constant.target_type FROM geo_target_constant WHERE geo_target_constant.id IN ("
                             + ", ".join(missing) + ")")
        except ValueError:
            rows = []
        for row in rows:
            geo = row.get("geoTargetConstant") or {}
            if geo.get("id") and geo.get("canonicalName"):
                names[str(geo["id"])] = geo["canonicalName"]
                learned.append(dict(kind="location", remote_id=str(geo["id"]), name=geo["canonicalName"],
                                    detail=geo.get("targetType") or ""))
    return names, learned


def account_audiences(api):
    found, problems = [], []
    queries = (
        ("userLists", "SELECT user_list.id, user_list.name, user_list.type, user_list.size_for_search, "
                      "user_list.size_for_display, user_list.eligible_for_search, user_list.eligible_for_display, "
                      "user_list.account_user_list_status FROM user_list", "userList"),
        ("customAudiences", "SELECT custom_audience.id, custom_audience.name, custom_audience.type, custom_audience.status "
                            "FROM custom_audience WHERE custom_audience.status = 'ENABLED'", "customAudience"),
        ("combinedAudiences", "SELECT combined_audience.id, combined_audience.name, combined_audience.status "
                              "FROM combined_audience WHERE combined_audience.status = 'ENABLED'", "combinedAudience"),
    )
    for prefix, query, key in queries:
        try:
            rows = gaql(api, query)
        except ValueError as exc:
            problems.append(f"{words(snake(prefix))}: {exc}")
            continue
        for row in rows:
            item = row.get(key) or {}
            if not item.get("id"):
                continue
            sizes = [int(item[k]) for k in ("sizeForSearch", "sizeForDisplay") if str(item.get(k) or "").isdigit()]
            if key == "userList":
                usable = item.get("accountUserListStatus") != "DISABLED" and bool(
                    item.get("eligibleForSearch") or item.get("eligibleForDisplay"))
                detail = {"CRM_BASED": "Customer list", "RULE_BASED": "Website visitors", "REMARKETING": "Website visitors",
                          "LOGICAL": "Combined list", "LOOKALIKE": "Lookalike", "SIMILAR": "Similar audience"}.get(
                    item.get("type"), words(item.get("type")))
            else:
                usable, detail = True, ("Custom segment" if key == "customAudience" else "Combined audience")
            found.append(dict(remote_id=f"{prefix}/{item['id']}", name=item.get("name"), detail=detail,
                              size=max(sizes) if sizes else None, usable=usable))
    return found, problems


def google_line(db, api, report_id):
    """One campaign's targeting as Google reports it, and the places Studio learned the names of."""
    rows = gaql(api, f"SELECT {CAMPAIGN} FROM campaign WHERE campaign.id = {int(report_id)}")
    if not rows:
        raise ValueError("Google didn't return it.")
    campaign = rows[0] | {"_dates": campaign_dates(api, report_id)}
    criteria = gaql(api, f"SELECT {CRITERION.format('campaign_criterion')}{CAMPAIGN_CRITERIA} FROM campaign_criterion "
                         f"WHERE campaign.id = {int(report_id)} AND campaign_criterion.status != 'REMOVED'")
    grouped = gaql(api, f"SELECT ad_group.id, {CRITERION.format('ad_group_criterion')}{GROUP_CRITERIA} "
                        f"FROM ad_group_criterion WHERE campaign.id = {int(report_id)} "
                        "AND ad_group_criterion.status != 'REMOVED' AND ad_group.status != 'REMOVED'")
    groups = defaultdict(dict)
    for row in grouped:
        group = row.get("adGroup") or {}
        groups[group.get("id")].update(group)
    channels = demand_gen_channels(api, report_id) if (
        (campaign.get("campaign") or {}).get("advertisingChannelType") == "DEMAND_GEN") else []
    names, learned = place_names(db, api, criteria + grouped)
    return google_described(campaign, criteria + grouped, list(groups.values()), names, channels), learned


def google_account(db, api, lines):
    found = {"lines": {}, "audiences": {}, "options": [], "problems": []}
    audiences, found["problems"] = account_audiences(api)
    if audiences or not found["problems"]:
        found["audiences"]["custom"] = audiences
    for line in lines:
        try:
            found["lines"][line.id], learned = google_line(db, api, line.report_id)
        except (ValueError, TypeError, KeyError) as exc:
            found["problems"].append(f"Campaign {line.report_id}: {exc}")
            continue
        found["options"] += learned
    return found


def google_search(api, line, kind, query):
    if not query:
        raise ValueError("Say what to search for.")
    if kind == "location":
        root = api.base.split("/customers/")[0]
        data = api.request("POST", root + "/geoTargetConstants:suggest",
                           json={"locale": "en", "locationNames": {"names": [query]}})
        rows = [s.get("geoTargetConstant") or {} for s in data.get("geoTargetConstantSuggestions") or []]
        return [dict(kind="location", remote_id=str(r["id"]), name=r.get("canonicalName") or r.get("name") or r["id"],
                     detail=words(r.get("targetType"))) for r in rows if r.get("id")][:20]
    text = re.sub(r"[^\w &-]", "", query)[:60]
    rows = gaql(api, "SELECT user_interest.user_interest_id, user_interest.name, user_interest.taxonomy_type "
                     f"FROM user_interest WHERE user_interest.name LIKE '%{text}%'", limit=20)
    return [dict(kind="interest", remote_id=str(r["userInterest"]["userInterestId"]), name=r["userInterest"].get("name"),
                 detail=words(r["userInterest"].get("taxonomyType")))
            for r in rows if (r.get("userInterest") or {}).get("userInterestId")]
