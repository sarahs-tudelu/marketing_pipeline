"""Copy a Google Ads campaign as a paused test line. A line on Google is one campaign, so the copy is a new
campaign with its own daily budget, holding copies of the campaign's enabled ad groups with their keywords and
criteria, and with where or who replaced. Google creates it all in one request, or none of it."""

from .criteria import DAYS, Refused, known
from .google import CHANNEL, CHANNELS, gaql, google_described, google_line, snake, tail

COPIES = {"SEARCH": "Search", "DEMAND_GEN": "Demand Gen"}
MOST_GROUPS = 20
# Google's bidding strategy types and the campaign field that holds each one's settings
BIDDING = {
    "MANUAL_CPC": "manualCpc", "MAXIMIZE_CONVERSIONS": "maximizeConversions",
    "MAXIMIZE_CONVERSION_VALUE": "maximizeConversionValue", "TARGET_CPA": "targetCpa", "TARGET_ROAS": "targetRoas",
    "TARGET_SPEND": "targetSpend", "TARGET_IMPRESSION_SHARE": "targetImpressionShare", "MANUAL_CPM": "manualCpm",
    "TARGET_CPM": "targetCpm",
}
SOURCE = (
    "campaign.id, campaign.name, campaign.advertising_channel_type, campaign.advertising_channel_sub_type, "
    "campaign.bidding_strategy_type, campaign.bidding_strategy, campaign.maximize_conversions.target_cpa_micros, "
    "campaign.maximize_conversion_value.target_roas, campaign.target_cpa.target_cpa_micros, "
    "campaign.target_roas.target_roas, campaign.target_spend.cpc_bid_ceiling_micros, "
    "campaign.target_impression_share.location, campaign.target_impression_share.location_fraction_micros, "
    "campaign.target_impression_share.cpc_bid_ceiling_micros, campaign.network_settings.target_google_search, "
    "campaign.network_settings.target_search_network, campaign.network_settings.target_content_network, "
    "campaign.network_settings.target_youtube, campaign.geo_target_type_setting.positive_geo_target_type, "
    "campaign.geo_target_type_setting.negative_geo_target_type, campaign.contains_eu_political_advertising, "
    "campaign.tracking_url_template, campaign.final_url_suffix, campaign.url_custom_parameters, "
    "campaign.targeting_setting.target_restrictions, campaign.audience_setting.use_audience_grouped"
)
CAMPAIGN_COPIED = ("advertisingChannelType", "advertisingChannelSubType", "networkSettings", "geoTargetTypeSetting",
                   "trackingUrlTemplate", "finalUrlSuffix", "urlCustomParameters", "targetingSetting", "audienceSetting")
GROUP = (
    "ad_group.id, ad_group.name, ad_group.type, ad_group.cpc_bid_micros, ad_group.cpm_bid_micros, "
    "ad_group.target_cpa_micros, ad_group.target_roas, ad_group.tracking_url_template, ad_group.final_url_suffix, "
    "ad_group.url_custom_parameters, ad_group.targeting_setting.target_restrictions, "
    "ad_group.audience_setting.use_audience_grouped"
)
GROUP_COPIED = ("type", "cpcBidMicros", "cpmBidMicros", "targetCpaMicros", "targetRoas", "trackingUrlTemplate",
                "finalUrlSuffix", "urlCustomParameters", "targetingSetting", "audienceSetting",
                "demandGenAdGroupSettings")
SHARED = ("{0}.type, {0}.status, {0}.negative, {0}.bid_modifier, {0}.display_name, {0}.keyword.text, "
          "{0}.keyword.match_type, {0}.user_list.user_list, {0}.placement.url, ")
CAMPAIGN_CRITERIA = SHARED.format("campaign_criterion") + (
    "campaign_criterion.location.geo_target_constant, campaign_criterion.proximity.geo_point.longitude_in_micro_degrees, "
    "campaign_criterion.proximity.geo_point.latitude_in_micro_degrees, campaign_criterion.proximity.radius, "
    "campaign_criterion.proximity.radius_units, campaign_criterion.language.language_constant, "
    "campaign_criterion.ad_schedule.day_of_week, campaign_criterion.ad_schedule.start_hour, "
    "campaign_criterion.ad_schedule.start_minute, campaign_criterion.ad_schedule.end_hour, "
    "campaign_criterion.ad_schedule.end_minute, campaign_criterion.content_label.type, campaign_criterion.device.type"
)
GROUP_CRITERIA = "ad_group.id, " + SHARED.format("ad_group_criterion") + (
    "ad_group_criterion.cpc_bid_micros, ad_group_criterion.age_range.type, ad_group_criterion.gender.type, "
    "ad_group_criterion.parental_status.type, ad_group_criterion.income_range.type, "
    "ad_group_criterion.user_interest.user_interest_category, ad_group_criterion.custom_audience.custom_audience, "
    "ad_group_criterion.combined_audience.combined_audience, ad_group_criterion.audience.audience, "
    "ad_group_criterion.topic.topic_constant"
)
# A criterion's field in Google's JSON, and its type as Google reports it
CRITERIA = {
    "location": "LOCATION", "proximity": "PROXIMITY", "language": "LANGUAGE", "adSchedule": "AD_SCHEDULE",
    "keyword": "KEYWORD", "userList": "USER_LIST", "userInterest": "USER_INTEREST", "customAudience": "CUSTOM_AUDIENCE",
    "combinedAudience": "COMBINED_AUDIENCE", "audience": "AUDIENCE", "placement": "PLACEMENT", "topic": "TOPIC",
    "contentLabel": "CONTENT_LABEL", "ageRange": "AGE_RANGE", "gender": "GENDER", "parentalStatus": "PARENTAL_STATUS",
    "incomeRange": "INCOME_RANGE",
}
WHO = ("userList", "userInterest", "customAudience", "combinedAudience", "audience")
DEMOGRAPHICS = ("ageRange", "gender", "parentalStatus", "incomeRange")
AUDIENCE_FIELDS = {"userLists": "userList", "customAudiences": "customAudience", "combinedAudiences": "combinedAudience"}
# The networks a Search line's ads show on, for each placement code: Google Search, search partners, Display Network
SEARCH_NETWORKS = {"google_search": (True, False, False), "search_partners": (True, True, False),
                   "display_network": (True, True, True)}
WEEKDAYS = dict(zip(DAYS, ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")))
MOST_A_DAY = 6  # Google runs at most six ad schedules on one day.


def present(value):
    return value not in (None, "", [], {}, "UNSPECIFIED", "UNKNOWN")


def google_source(api, line):
    """The campaign to copy, its enabled ad groups and every criterion on them."""
    rows = gaql(api, f"SELECT {SOURCE} FROM campaign WHERE campaign.id = {int(line.report_id)}")
    if not rows:
        raise ValueError("Google didn't return that campaign.")
    campaign = rows[0]["campaign"]
    channel = campaign.get("advertisingChannelType")
    if channel not in COPIES:
        raise ValueError("Studio copies Google Search and Demand Gen campaigns. Copy one of those, or use "
                         "recommend_targeting to ask an administrator for this line.")
    fields = GROUP + ((", " + f"{CHANNEL}channel_strategy, "
                       + ", ".join(f"{CHANNEL}selected_channels.{snake(k)}" for k in CHANNELS))
                      if channel == "DEMAND_GEN" else "")
    groups = gaql(api, f"SELECT {fields} FROM ad_group WHERE campaign.id = {int(line.report_id)} "
                       "AND ad_group.status = 'ENABLED'")
    if not groups:
        raise ValueError("That Google campaign has no enabled ad group, so a copy couldn't hold ads.")
    if len(groups) > MOST_GROUPS:
        raise ValueError(f"Studio copies Google campaigns with at most {MOST_GROUPS} enabled ad groups.")
    criteria = gaql(api, f"SELECT {CAMPAIGN_CRITERIA} FROM campaign_criterion WHERE campaign.id = {int(line.report_id)} "
                         "AND campaign_criterion.status != 'REMOVED'")
    grouped = gaql(api, f"SELECT {GROUP_CRITERIA} FROM ad_group_criterion WHERE campaign.id = {int(line.report_id)} "
                        "AND ad_group.status = 'ENABLED' AND ad_group_criterion.status != 'REMOVED'")
    try:
        lists = [r["campaignSharedSet"]["sharedSet"] for r in gaql(
            api, "SELECT campaign_shared_set.shared_set FROM campaign_shared_set WHERE campaign.id = "
                 f"{int(line.report_id)} AND campaign_shared_set.status = 'ENABLED'")]
    except (ValueError, KeyError):
        lists = None  # Shared negative keyword lists aren't copied; the line says so.
    return campaign, groups, criteria, grouped, lists


def who_criterion(customer, target):
    """A criterion for an audience or interest Studio read from this account."""
    if target.kind == "interest":
        return {"userInterest": {"userInterestCategory": f"customers/{customer}/userInterests/{target.remote_id}"}}
    kind = AUDIENCE_FIELDS[target.remote_id.split("/", 1)[0]]
    return {kind: {kind: f"customers/{customer}/{target.remote_id}"}}


def ad_schedules(hours):
    """The days and hours a line runs, as Google's ad schedules."""
    found = []
    for span in hours:
        start, end = (int(t[:2]) for t in (span.start, span.end))
        found += [{"dayOfWeek": WEEKDAYS[day], "startHour": start, "endHour": end,
                   "startMinute": "THIRTY" if span.start.endswith("30") else "ZERO",
                   "endMinute": "THIRTY" if span.end.endswith("30") else "ZERO"} for day in span.days]
    if any(sum(s["dayOfWeek"] == day for s in found) > MOST_A_DAY for day in WEEKDAYS.values()):
        raise ValueError(f"Google runs at most {MOST_A_DAY} spans of hours on one day.")
    return found


def networks(campaign, placements):
    """The campaign's networks, as the line's placement replaces them."""
    if not placements:
        return campaign.get("networkSettings")
    if campaign.get("advertisingChannelType") != "SEARCH":
        raise ValueError("On Google, Studio changes where Search campaigns' ads show. Demand Gen chooses its channels "
                         "on each ad group, so use recommend_targeting to ask an administrator for that line.")
    flags = SEARCH_NETWORKS[placements[0]]
    return (campaign.get("networkSettings") or {}) | dict(zip(
        ("targetGoogleSearch", "targetSearchNetwork", "targetContentNetwork"), flags))


def google_operations(customer, source, name, daily_cents, places, include, exclude, hours=(), placements=()):
    """One all-or-nothing request: the budget, the paused campaign, its ad groups, then their criteria.

    Returns the operations, the criteria as the line's summary reads them, and what wasn't copied."""
    campaign, groups, criteria, grouped, lists = source
    # Demand Gen campaigns may target places on each ad group instead. New places go where the copied ones were.
    places_on_groups = any(not (row["adGroupCriterion"]).get("negative") and
                           {"location", "proximity"} & row["adGroupCriterion"].keys() for row in grouped)
    if len(include) > 1:
        raise ValueError("Google reaches anyone in one of an ad group's audiences, so give include as one group.")
    if (include or exclude) and campaign["advertisingChannelType"] == "DEMAND_GEN":
        raise ValueError("On Google Demand Gen, Studio changes where a line runs but not who it reaches. Use "
                         "recommend_targeting to ask an administrator for an audience line there.")
    root = f"customers/{customer}"
    budget, made = f"{root}/campaignBudgets/-1", f"{root}/campaigns/-2"
    body = {key: campaign[key] for key in CAMPAIGN_COPIED if present(campaign.get(key))} | {
        "resourceName": made, "name": name, "status": "PAUSED", "campaignBudget": budget,
        "networkSettings": networks(campaign, placements),
        # Required on every new campaign. The copied campaign already answered it.
        "containsEuPoliticalAdvertising": campaign.get("containsEuPoliticalAdvertising")
        if present(campaign.get("containsEuPoliticalAdvertising")) else "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING"}
    if campaign.get("biddingStrategy"):
        body["biddingStrategy"] = campaign["biddingStrategy"]  # A portfolio strategy is shared, not copied.
    elif field := BIDDING.get(campaign.get("biddingStrategyType")):
        body[field] = campaign.get(field) or {}
    else:
        raise ValueError(f"Studio can't copy this campaign's bidding ({campaign.get('biddingStrategyType')}).")
    operations = [
        {"campaignBudgetOperation": {"create": {"resourceName": budget, "name": name, "deliveryMethod": "STANDARD",
                                                "amountMicros": str(daily_cents * 10000), "explicitlyShared": False}}},
        {"campaignOperation": {"create": body}},
    ]
    temp, planned, skipped = {}, [], set()
    for number, row in enumerate(groups):
        group = row["adGroup"]
        temp[str(group["id"])] = key = f"{root}/adGroups/{-3 - number}"
        create = {k: group[k] for k in GROUP_COPIED if present(group.get(k))} | {
            "resourceName": key, "campaign": made, "name": group["name"], "status": "ENABLED"}
        if include:
            # The new audiences limit who sees the ads, rather than only changing bids.
            others = [r for r in (create.get("targetingSetting") or {}).get("targetRestrictions") or []
                      if r.get("targetingDimension") != "AUDIENCE"]
            create["targetingSetting"] = {"targetRestrictions": others + [{"targetingDimension": "AUDIENCE",
                                                                           "bidOnly": False}]}
        operations.append({"adGroupOperation": {"create": create}})

    def copy(criterion, owner, link):
        field = next((k for k in CRITERIA if k in criterion), None)
        negative = bool(criterion.get("negative"))
        if field is None:
            if criterion.get("type") == "DEVICE" and criterion.get("bidModifier") not in (None, "", 1, 1.0):
                skipped.add("device bid adjustments")
            elif criterion.get("type") not in (None, "DEVICE"):
                skipped.add(str(criterion["type"]).lower().replace("_", " ") + " criteria")
            return None
        if not negative and ((places and field in ("location", "proximity")) or (include and field in WHO)
                             or (hours and field == "adSchedule")):
            return None
        if field in DEMOGRAPHICS and not negative:
            if criterion.get("bidModifier") not in (None, "", 1, 1.0):
                skipped.add("age and gender bid adjustments")
            return None
        create = {link: owner, field: criterion[field]} | ({"negative": True} if negative else {})
        if criterion.get("status") == "PAUSED":
            create["status"] = "PAUSED"
        if not negative:
            create |= {k: criterion[k] for k in ("bidModifier", "cpcBidMicros") if present(criterion.get(k))}
        planned.append({"type": CRITERIA[field], "negative": negative, field: criterion[field],
                        "displayName": criterion.get("displayName") or ""})
        return create

    for row in criteria:
        if create := copy(row["campaignCriterion"], made, "campaign"):
            operations.append({"campaignCriterionOperation": {"create": create}})
    for target in places:
        place = {"geoTargetConstant": f"geoTargetConstants/{target.remote_id}"}
        operations += [{"adGroupCriterionOperation": {"create": {"adGroup": key, "location": place}}}
                       for key in temp.values()] if places_on_groups else [
            {"campaignCriterionOperation": {"create": {"campaign": made, "location": place}}}]
        planned.append({"type": "LOCATION", "location": place, "displayName": target.name})
    for schedule in ad_schedules(hours):
        operations.append({"campaignCriterionOperation": {"create": {"campaign": made, "adSchedule": schedule}}})
        planned.append({"type": "AD_SCHEDULE", "adSchedule": schedule})
    for row in grouped:
        key = temp.get(str((row.get("adGroup") or {}).get("id")))
        if key and (create := copy(row["adGroupCriterion"], key, "adGroup")):
            operations.append({"adGroupCriterionOperation": {"create": create}})
    for key in temp.values():
        for negative, rows in ((False, include[0] if include else []), (True, exclude)):
            for target in rows:
                found = who_criterion(customer, target)
                operations.append({"adGroupCriterionOperation": {"create": {"adGroup": key, **found}
                                                                 | ({"negative": True} if negative else {})}})
                field = next(iter(found))
                planned.append({"type": CRITERIA[field], "negative": negative, **found, "displayName": target.name})
    if lists:
        operations += [{"campaignSharedSetOperation": {"create": {"campaign": made, "sharedSet": shared}}}
                       for shared in lists]
    elif lists is None:
        skipped.add("shared negative keyword lists")
    notes = (["Not copied: " + ", ".join(sorted(skipped)) + "."] if skipped else []) + [
        "Copies the campaign's ad groups and their keywords. Its ads aren't copied: the experiment's ads go here."]
    return operations, planned, notes


def atoms(rows):
    """Where and who a line's criteria target, comparable between what Studio sent and what Google saved."""
    found = set()
    for c in rows:
        c = c.get("campaignCriterion") or c.get("adGroupCriterion") or c
        for field in ("location",) + WHO:
            if field in c:
                inner = c[field]
                found.add((field, tail(next(iter(inner.values()), "") if isinstance(inner, dict) else inner),
                           bool(c.get("negative"))))
    return found


def google_build(db, api, line, name, daily_cents, places, include, exclude, placements=(), hours=()):
    source = google_source(api, line)
    operations, planned, notes = google_operations(line.account, source, name, daily_cents, places, include, exclude,
                                                   hours, placements)
    geos = [tail(p["location"]["geoTargetConstant"]) for p in planned if "location" in p and not p["displayName"]]
    names = known(db, "google", geos, line.account) | {t.remote_id: t.name for t in places}
    rows = [{"campaignCriterion": p} for p in planned]
    groups = [row["adGroup"] for row in source[1]]
    if include:
        audiences = {"targetRestrictions": [{"targetingDimension": "AUDIENCE", "bidOnly": False}]}
        groups = [group | {"targetingSetting": audiences} for group in groups]
    campaign = source[0] | {"networkSettings": networks(source[0], placements)}
    summary = google_described({"campaign": campaign, "_dates": (None, None)}, rows, groups, names)

    def send():
        from ..campaign_providers import CampaignRejected

        try:
            data = api.request("POST", api.base + "/googleAds:mutate", json={"mutateOperations": operations})
        except CampaignRejected as exc:
            raise Refused(f"Google Ads refused the line: {exc}") from None
        for result in data.get("mutateOperationResponses") or []:
            if made := (result.get("campaignResult") or {}).get("resourceName"):
                return tail(made)
        raise ValueError("Google didn't return the new campaign.")

    return rows, names, send, summary, notes


def google_stored(api, line, sent, names):
    summary, _ = google_line(None, api, line.report_id)
    campaign = int(line.report_id)
    rows = gaql(api, "SELECT campaign_criterion.negative, campaign_criterion.location.geo_target_constant, "
                     f"campaign_criterion.user_list.user_list FROM campaign_criterion WHERE campaign.id = {campaign} "
                     "AND campaign_criterion.status != 'REMOVED'")
    rows += gaql(api, "SELECT ad_group_criterion.negative, ad_group_criterion.location.geo_target_constant, " + ", ".join(
        f"ad_group_criterion.{snake(field)}.{snake(field) if field != 'userInterest' else 'user_interest_category'}"
        for field in WHO) + f" FROM ad_group_criterion WHERE campaign.id = {campaign} "
        "AND ad_group_criterion.status != 'REMOVED'")
    return summary, atoms(sent) <= atoms(rows)


def google_holds_ads(api, line):
    return gaql(api, f"SELECT ad_group_ad.ad.id FROM ad_group_ad WHERE campaign.id = {int(line.report_id)} "
                     "AND ad_group_ad.status != 'REMOVED' LIMIT 1", limit=1)
