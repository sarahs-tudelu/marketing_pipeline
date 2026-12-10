"""Read and search Microsoft Advertising targeting. A line is one Search campaign: places, schedule, devices,
ages and genders sit on the campaign, and audiences on the campaign or its ad groups."""

import csv
import gzip
import io
import re
import zipfile

from ..reporting.report_providers import download
from .criteria import DAYS, dates, described, hours, known, words

HOST = "https://campaign.api.bingads.microsoft.com/CampaignManagement/v13"
TARGETS = ("Location", "Radius", "LocationIntent", "DayTime", "Device", "Age", "Gender")
AUDIENCE_KINDS = ("RemarketingList", "CustomerList", "SimilarRemarketingList", "CombinedList", "CustomAudience",
                  "InMarketAudience")
# The account's own audiences, by the type Microsoft lists them under, and what each needs to show ads.
AUDIENCE_TYPES = {"RemarketingList": ("Website visitors", 1000), "CustomerList": ("Customer list", 300),
                  "SimilarRemarketingList": ("Similar audience", 1000), "CombinedList": ("Combined list", 1000),
                  "ImpressionBasedRemarketingList": ("Ad viewers", 1000), "Custom": ("Partner audience", 0),
                  "CustomSegment": ("Custom segment", 0)}
AGES = {"EighteenToTwentyFour": "18–24", "TwentyFiveToThirtyFour": "25–34", "ThirtyFiveToFourtyNine": "35–49",
        "ThirtyFiveToFortyNine": "35–49", "FiftyToSixtyFour": "50–64", "SixtyFiveAndAbove": "65+"}
MINUTES = {"Zero": 0, "Fifteen": 15, "Thirty": 30, "FortyFive": 45}
NETWORKS = {"OwnedAndOperatedAndSyndicatedSearch": "Microsoft Bing, Yahoo and AOL search, and search partners",
            "OwnedAndOperatedOnly": "Microsoft Bing, Yahoo and AOL search only"}
AD_GROUPS_READ = 10  # Audiences are read from this many of a campaign's ad groups.


def post(api, path, body):
    data = api.request("POST", HOST + path, json=body)
    if data.get("PartialErrors") or data.get("NestedPartialErrors"):
        errors = data.get("PartialErrors") or data.get("NestedPartialErrors")
        first = errors[0] if isinstance(errors, list) and errors else {}
        message = first.get("Message") if isinstance(first, dict) else ""
        raise ValueError(f"Microsoft Advertising refused {path}: {message or 'partial errors'}")
    return data


def criteria_of(api, campaign_id):
    """A campaign's targeting criteria of each kind Studio describes.

    Audiences of a kind the account doesn't use can be refused. The others are still read.
    """
    found = []
    for kind in TARGETS + AUDIENCE_KINDS:
        try:
            rows = post(api, "/CampaignCriterions/QueryByIds", {
                "CampaignId": int(campaign_id), "CampaignCriterionIds": None, "CriterionType": kind,
            }).get("CampaignCriterions") or []
        except ValueError:
            if kind in TARGETS:
                raise
            continue
        found += [row | {"_kind": kind} for row in rows if row]
    return found


def ad_group_audiences(api, groups):
    found = []
    for group in groups[:AD_GROUPS_READ]:
        for kind in AUDIENCE_KINDS:
            try:
                rows = post(api, "/AdGroupCriterions/QueryByIds", {
                    "AdGroupId": int(group["Id"]), "AdGroupCriterionIds": None, "CriterionType": kind,
                }).get("AdGroupCriterions") or []
            except ValueError:
                continue
            found += [row | {"_kind": kind} for row in rows if row]
    return found


def targets_audiences(*holders):
    """Whether audiences limit who sees the ads, as opposed to only changing bids for them."""
    for holder in holders:
        for setting in (holder or {}).get("Settings") or []:
            if setting.get("Type") in {"TargetSetting", "Target"}:
                for detail in setting.get("Details") or []:
                    if detail.get("CriterionTypeGroup") == "Audience" and detail.get("TargetAndBid"):
                        return True
    return False


def multiplier(row):
    bid = row.get("CriterionBid") or {}
    value = bid.get("Multiplier")
    return float(value) if isinstance(value, (int, float)) else None


def ms_day(value):
    if isinstance(value, dict) and value.get("Year"):
        return f"{int(value['Year']):04d}-{int(value['Month']):02d}-{int(value['Day']):02d}"
    return None


def group_dates(groups):
    """When a campaign's ads can run, from its ad groups' dates: the earliest start, and the latest end if all end."""
    starts = [d for g in groups if (d := ms_day(g.get("StartDate")))]
    ends = [d for g in groups if (d := ms_day(g.get("EndDate")))]
    return dates(min(starts) if len(starts) == len(groups) and starts else None,
                 max(ends) if len(ends) == len(groups) and ends else None)


def microsoft_described(campaign, criteria, groups, audience_rows, names):
    places, left, who, notes, shows, slots, bids = [], [], [], [], [], [], []
    ages, genders, audiences, excluded = [], [], [], []
    for row in criteria + audience_rows:
        kind, criterion = row["_kind"], row.get("Criterion") or {}
        negative = "Negative" in str(row.get("Type") or "")
        change = multiplier(row)
        if kind == "Location":
            name = criterion.get("DisplayName") or names.get(str(criterion.get("LocationId"))) or \
                f"Location {criterion.get('LocationId')}"
            (left if negative else places).append(name)
        elif kind == "Radius":
            unit = "miles" if criterion.get("RadiusUnit") == "Miles" else "km"
            (left if negative else places).append(f"Within {criterion.get('Radius')} {unit} of "
                                                  f"{criterion.get('Name') or 'a point'}")
        elif kind == "LocationIntent":
            if criterion.get("IntentOption") == "PeopleInOrSearchingForOrViewingPages":
                notes.append("Also reaches people searching for or reading about these places, not only people in them.")
        elif kind == "DayTime":
            day = DAYS.index(str(criterion.get("Day", ""))[:3]) if str(criterion.get("Day", ""))[:3] in DAYS else None
            if day is not None:
                slots.append((day, int(criterion.get("FromHour") or 0) * 60 + MINUTES.get(criterion.get("FromMinute"), 0),
                              int(criterion.get("ToHour") or 0) * 60 + MINUTES.get(criterion.get("ToMinute"), 0)))
        elif kind == "Device":
            if change == -100:
                shows.append(f"not on {str(criterion.get('DeviceName') or '').lower()}")
            elif change:
                bids.append(f"{change:+g}% on {str(criterion.get('DeviceName') or '').lower()}")
        elif kind == "Age":
            label = AGES.get(criterion.get("AgeRange"), words(criterion.get("AgeRange")))
            if change == -100 or negative:
                ages.append("not " + label)
            elif change:
                bids.append(f"{change:+g}% for ages {label}")
        elif kind == "Gender":
            label = {"Male": "men", "Female": "women"}.get(criterion.get("GenderType"), words(criterion.get("GenderType")))
            if change == -100 or negative:
                genders.append("not " + label)
            elif change:
                bids.append(f"{change:+g}% for {label}")
        elif kind in AUDIENCE_KINDS:
            audience = str(criterion.get("AudienceId") or "")
            (excluded if negative else audiences).append(names.get(audience, f"Audience {audience}"))
    if ages:
        who.append("Ages: " + ", ".join(ages))
    if genders:
        who.append(", ".join(genders).capitalize())
    languages = campaign.get("Languages") or []
    if isinstance(languages, dict):
        languages = languages.get("string") or []
    group_languages = {g.get("Language") for g in groups if g.get("Language")}
    if group_languages or languages and languages != ["All"]:
        who.append("Languages: " + ", ".join(sorted(group_languages) or languages))
    if audiences:
        bid_only = not targets_audiences(campaign, *groups)
        who.append(("Bids on audiences: " if bid_only else "Audiences: ") + ", ".join(dict.fromkeys(audiences)))
    if excluded:
        who.append("not audiences: " + ", ".join(dict.fromkeys(excluded)))
    if left:
        who.append("not in " + ", ".join(left))
    if bids:
        notes.append("Bid adjustments: " + "; ".join(bids) + ".")
    notes.append("Search ads also follow the campaign's keywords, which Studio doesn't list here.")
    reach = sorted({NETWORKS.get(g.get("Network"), words(g.get("Network"))) for g in groups if g.get("Network")})
    zone = "the searcher's time" if campaign.get("AdScheduleUseSearcherTimeZone") else \
        re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(campaign.get("TimeZone") or "")).replace("USCanada", "US & Canada") \
        or "the account's time"
    runs = group_dates(groups) + hours(slots, zone)
    return described(places, who, notes, (reach or ["Microsoft Bing search"]) + shows, runs)


def account_audiences(api):
    """The account's own audiences. A type the account can't hold may be refused; only all refused is a problem."""
    found, refused = [], []
    for kind, (detail, minimum) in AUDIENCE_TYPES.items():
        try:
            rows = post(api, "/Audiences/QueryByIds", {"AudienceIds": None, "Type": kind}).get("Audiences") or []
        except ValueError as exc:
            refused.append(exc)
            continue
        for row in rows:
            if row and row.get("Id"):
                size = row.get("SearchSize") if row.get("SearchSize") is not None else row.get("AudienceNetworkSize")
                found.append(dict(remote_id=str(row["Id"]), name=row.get("Name"), detail=detail, size=size,
                                  usable=size is None or int(size) >= minimum))
    if len(refused) == len(AUDIENCE_TYPES):
        raise refused[-1]
    return found


def microsoft_account(db, api, lines):
    account = lines[0].account
    found = {"lines": {}, "audiences": {}, "options": [], "problems": []}
    try:
        found["audiences"]["custom"] = account_audiences(api)
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Audiences: {exc}")
    names = {r["remote_id"]: r["name"] for r in found["audiences"].get("custom", []) if r.get("name")}
    try:
        campaigns = {str(c["Id"]): c for c in post(api, "/Campaigns/QueryByIds", {
            "AccountId": int(account), "CampaignIds": [int(line.report_id) for line in lines], "CampaignType": "Search",
        }).get("Campaigns") or [] if c}
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Campaigns: {exc}")
        return found
    for line in lines:
        campaign = campaigns.get(line.report_id)
        if campaign is None:
            found["problems"].append(f"Campaign {line.report_id}: Microsoft didn't return it.")
            continue
        try:
            criteria = criteria_of(api, line.report_id)
            groups = [g for g in post(api, "/AdGroups/QueryByCampaignId", {"CampaignId": int(line.report_id)})
                      .get("AdGroups") or [] if g and g.get("Status") != "Deleted"]
            audience_rows = ad_group_audiences(api, groups)
        except (ValueError, TypeError, KeyError) as exc:
            found["problems"].append(f"Campaign {line.report_id}: {exc}")
            continue
        places = [str((r.get("Criterion") or {}).get("LocationId")) for r in criteria if r["_kind"] == "Location"]
        found["lines"][line.id] = microsoft_described(campaign, criteria, groups, audience_rows,
                                                      known(db, "microsoft", places) | names)
    return found


def geo_file(api):
    """Microsoft's list of the places it targets, as (ID, name, type) rows."""
    link = post(api, "/GeoLocationsFileUrl/Query", {"Version": "2.0", "LanguageLocale": "en"})["FileUrl"]
    content = download(api.client, link)
    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    elif content[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            content = archive.read(archive.namelist()[0])
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
    return [(row.get("Location Id"), (row.get("Bing Display Name") or "").replace("|", ", "), row.get("Location Type"))
            for row in reader if row.get("Location Id") and (row.get("Status") or "Active") == "Active"]


def microsoft_search(api, line, kind, query):
    if not query:
        raise ValueError("Say what to search for.")
    wanted = query.casefold()
    matches = [row for row in geo_file(api) if wanted in row[1].casefold()]
    matches.sort(key=lambda row: (not row[1].casefold().startswith(wanted), len(row[1])))
    return [dict(kind="location", remote_id=str(i), name=name, detail=words(kind_of)) for i, name, kind_of in matches[:20]]
