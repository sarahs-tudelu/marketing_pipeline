"""What each ad platform targets: read an ad account's audiences and its lines' targeting, look up the
platform's targeting options, and create paused test lines for experiments.

Meta and LinkedIn. A new line copies a registered line's campaign, bidding and placements and replaces
only who it reaches or where. It is created paused, read back and registered inactive. A person turns
it on, while it holds no ads, before it can carry an experiment arm.
"""

import hashlib
import json
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from urllib.parse import quote

import httpx
from pydantic import Field
from sqlalchemy import select

from ..db import now
from ..models import Account, Control
from . import linkedin
from .audiences import label, listed
from .data import Input, LineInput, audit, locked_policy, policy, register
from .models import AdAccountSync, AdExperiment, AdLine, AdLineRequest, AdTarget
from .providers import AdsAPI, MetaRequestRejected
from .switches import on

NAMES = {"meta": "Meta", "linkedin": "LinkedIn"}
NETWORKS = tuple(NAMES)
ACCOUNT_KINDS = ("saved", "custom")  # Audiences an ad account holds, as opposed to catalogue options
WEEKLY_LINES = 6  # Three experiments can start in a week, each with two arms.
KIND_LABELS = {
    "location": "Places", "interest": "Interests", "behavior": "Behaviors", "job_title": "Job titles",
    "employer": "Employers", "industry": "Industries", "life_event": "Life events",
    "job_function": "Job functions", "seniority": "Seniority", "title": "Job titles",
    "company_size": "Company sizes", "skill": "Skills", "custom": "Audiences",
}

# Meta: what each key of an ad set's targeting decides.
META_PLACEMENT = {
    "publisher_platforms", "facebook_positions", "instagram_positions", "messenger_positions",
    "audience_network_positions", "threads_positions", "whatsapp_positions", "device_platforms", "user_device",
    "user_os", "wireless_carrier", "brand_safety_content_filter_levels", "excluded_publisher_categories",
    "excluded_publisher_list_ids",
}
META_GEO = {"geo_locations", "excluded_geo_locations"}
META_DEMOGRAPHICS = {"age_min", "age_max", "genders", "locales"}
# Settings that let Meta reach beyond the targeting. A test line reaches the audience it is labelled with.
META_AUTOMATION = {"targeting_automation", "targeting_relaxation_types", "targeting_optimization", "age_range"}
META_DETAIL = {"interest": "interests", "behavior": "behaviors", "job_title": "work_positions",
               "employer": "work_employers", "industry": "industries", "life_event": "life_events"}
META_PLACES = {"country": "countries", "region": "regions", "city": "cities", "zip": "zips",
               "geo_market": "geo_markets"}
META_SUBTYPES = {"CUSTOM": "Customer list", "WEBSITE": "Website visitors", "APP": "App activity",
                 "LOOKALIKE": "Lookalike", "ENGAGEMENT": "Engaged with your content", "VIDEO": "Video viewers"}
META_COPIED = ("bid_strategy", "bid_amount", "destination_type")
META_COPIED_JSON = ("promoted_object", "attribution_spec")

FACET = "urn:li:adTargetingFacet:"
LINKEDIN_FACETS = {"location": "locations", "industry": "industries", "job_function": "jobFunctions",
                   "seniority": "seniorities", "title": "titles", "company_size": "staffCountRanges",
                   "skill": "skills", "interest": "interests", "employer": "employers",
                   "custom": "audienceMatchingSegments"}
LINKEDIN_LISTED = {"job_function", "seniority", "company_size"}  # Short lists LinkedIn gives whole
LINKEDIN_PLACES = {"locations", "profileLocations"}
LINKEDIN_KEPT = {"interfaceLocales"}  # The language of a member's LinkedIn, kept from the line copied
LINKEDIN_URNS = {"geo": "location", "industry": "industry", "function": "job_function", "seniority": "seniority",
                 "title": "title", "staffCountRange": "company_size", "skill": "skill", "interest": "interest",
                 "organization": "employer"}
LINKEDIN_SEGMENTS = {"USER": "Contact segment", "COMPANY": "Company segment",
                     "USER_LIST_UPLOAD": "Contact list", "COMPANY_LIST_UPLOAD": "Company list"}
# What a new campaign takes from the one it copies. Its name, budget, schedule, status and targeting are its own.
LINKEDIN_COPIED = (
    "campaignGroup", "type", "objectiveType", "costType", "optimizationTargetType", "format", "locale",
    "offsiteDeliveryEnabled", "creativeSelection", "unitCost", "politicalIntent", "connectedTelevisionOnly",
    "associatedEntity", "offsitePreferences", "optimizationPreference", "pacingStrategy",
)
KINDS = {"meta": ("location", *META_DETAIL), "linkedin": tuple(k for k in LINKEDIN_FACETS if k != "custom")}


class Refused(ValueError):
    """The platform answered that it won't make the change, so nothing was created."""


class LineSpec(Input):
    like_line: str = Field(
        description="A registered line on the platform. The new line copies its ad account, campaign, bidding "
        "and placements, and everything about its targeting that this request doesn't replace."
    )
    audience: str = Field(
        description="The listed audience the new line reaches. Studio labels the line with it and writes "
        "the line's ads for that audience."
    )
    location: str = Field(
        "", max_length=200,
        description="A short label for where the new line runs, such as 'Chicago'. Empty keeps the copied line's label.",
    )
    daily_cents: int = Field(gt=0, le=2_000_000_000)
    arm: Literal["control", "variant"] = Field(
        "control",
        description="Which arm of the test the line is for. Two requests in a week that match in everything, arm "
        "included, are one line, so two lines that are exact copies need different arms.",
    )
    saved_audience: str = Field(
        "", max_length=36,
        description="The ref of a saved audience from get_platform_targeting. Replaces who and where the copied "
        "line targets with that audience.",
    )
    locations: list[str] = Field(
        default_factory=list, max_length=25,
        description="Refs of location options from find_targeting. Replaces where the line runs.",
    )
    include: list[list[str]] = Field(
        default_factory=list, max_length=5,
        description="Replaces who the line reaches. Each inner list is one group of option or custom-audience "
        "refs. A person must match at least one ref in every group.",
    )
    exclude: list[str] = Field(default_factory=list, max_length=25, description="Refs of people to leave out.")
    reason: str = Field(min_length=5, max_length=400, description="What the line is for, for the person who reviews it.")


def network_of(platform):
    return "meta" if platform in {"facebook", "instagram", "meta"} else platform


def words(code):
    return str(code or "").replace("_", " ").capitalize()


def accounts(db):
    """Each Meta and LinkedIn ad account with a current registered line, and its lines."""
    found = defaultdict(list)
    for line in db.scalars(select(AdLine).where(AdLine.deleted_at.is_(None), AdLine.network.in_(NETWORKS))
                           .order_by(AdLine.active.desc(), AdLine.platform, AdLine.id)):
        found[(line.network, line.account)].append(line)
    return dict(found)


def remember(db, network, kind, remote_id, name, *, account="", detail="", size=None, spec=None, usable=True,
             seen=None):
    """Keep one audience or catalogue option the platform described."""
    remote_id = str(remote_id)
    row = db.scalar(select(AdTarget).where(AdTarget.network == network, AdTarget.account == account,
                                           AdTarget.kind == kind, AdTarget.remote_id == remote_id))
    if row is None:
        row = AdTarget(network=network, account=account, kind=kind, remote_id=remote_id)
        db.add(row)
    row.name, row.detail = " ".join(str(name or remote_id).split())[:300], " ".join(str(detail or "").split())[:300]
    # A worldwide interest can outgrow a 32-bit count.
    row.size = min(int(size), 2_000_000_000) if isinstance(size, (int, float)) and size > 0 else None
    row.spec, row.usable, row.seen_at = spec or {}, bool(usable), seen or now()
    db.flush()
    return row


def described(places, who, notes=()):
    """A line's or audience's targeting in words: where, then who."""
    summary = (", ".join(places) or "No place set") + " · " + ("; and ".join(who) or "everyone there")
    return {"summary": summary[:1000], "places": places[:50], "who": who[:20], "notes": list(notes)}


# Meta


def meta_list(api, path, fields, limit=300):
    rows, after = [], None
    while len(rows) < limit:
        data = api.request("GET", path, params={"fields": fields, "limit": 100} | ({"after": after} if after else {}))
        rows += data.get("data") or []
        paging = data.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not after:
            break
    return rows[:limit]


def meta_places(spec, names=None):
    geo = spec.get("geo_locations") or {}
    places = [str(code) for key in ("countries", "country_groups") for code in geo.get(key) or []]
    for key in ("regions", "cities", "geo_markets", "zips", "places", "custom_locations"):
        for item in geo.get(key) or []:
            if not isinstance(item, dict):
                places.append(str(item))
                continue
            name = str(item.get("name") or item.get("address_string") or (names or {}).get(str(item.get("key")))
                       or item.get("key") or "")
            if key == "custom_locations" and not name:
                name = f"around {item.get('latitude')}, {item.get('longitude')}"
            if item.get("radius") and key in {"cities", "custom_locations"}:
                name += f" +{item['radius']} {item.get('distance_unit', 'mile')}"
            places.append(name)
    return places


def meta_people(spec):
    def names(items):
        return ", ".join(str(i.get("name") or i.get("id")) if isinstance(i, dict) else str(i) for i in items)

    def group(entry):
        kinds = {key: kind for kind, key in META_DETAIL.items()}
        return " or ".join(f"{KIND_LABELS.get(kinds.get(key)) or words(key)}: {names(items)}"
                           for key, items in entry.items() if isinstance(items, list) and items)

    who = []
    low, high = spec.get("age_min") or 18, spec.get("age_max") or 65
    if low > 18 or high < 65:
        who.append(f"Ages {low}–{high}" if high < 65 else f"Ages {low}+")
    if spec.get("genders") in ([1], [2]):
        who.append("Men" if spec["genders"] == [1] else "Women")
    loose = {key: spec[key] for key in META_DETAIL.values() if spec.get(key)}
    who += [text for entry in [*(spec.get("flexible_spec") or []), loose] if (text := group(entry))]
    if spec.get("custom_audiences"):
        who.append("Audiences: " + names(spec["custom_audiences"]))
    left_out = group(spec.get("exclusions") or {})
    if spec.get("excluded_custom_audiences"):
        left_out = " or ".join(filter(None, [left_out, "Audiences: " + names(spec["excluded_custom_audiences"])]))
    if left_out:
        who.append("not " + left_out)
    return who


def meta_described(spec, names=None):
    notes = []
    if (spec.get("targeting_automation") or {}).get("advantage_audience") == 1:
        notes.append("Meta's Advantage+ audience is on, so Meta may show these ads beyond this targeting.")
    return described(meta_places(spec, names), meta_people(spec), notes)


def meta_atoms(spec):
    """Every place key, option ID and audience ID a Meta targeting spec names."""
    if isinstance(spec, dict):
        own = {str(spec[k]) for k in ("id", "key") if isinstance(spec.get(k), (str, int))}
        return own.union({str(c) for c in spec.get("countries") or []}, *(meta_atoms(v) for v in spec.values()))
    return set().union(*(meta_atoms(v) for v in spec)) if isinstance(spec, list) else set()


def meta_line(api, line, names=None):
    """What an ad set targets, as Meta reports it: the description and the spec."""
    row = api.request("GET", "/" + line.budget_id, params={"fields": "account_id,targeting"})
    if str(row.get("account_id")) != line.account:
        raise ValueError("it belongs to another ad account")
    spec = row.get("targeting") or {}
    return meta_described(spec, names), spec


def meta_account(db, api, lines):
    account = lines[0].account
    found = {"lines": {}, "audiences": {}, "options": [], "problems": []}
    for line in lines:
        try:
            found["lines"][line.id] = meta_line(api, line)[0]
        except (ValueError, TypeError, KeyError) as exc:
            found["problems"].append(f"Ad set {line.budget_id}: {exc}")
    try:
        saved = meta_list(api, f"/act_{account}/saved_audiences",
                          "id,name,run_status,targeting,approximate_count_lower_bound")
        found["audiences"]["saved"] = [
            dict(remote_id=r["id"], name=r.get("name"), spec=r["targeting"], size=r.get("approximate_count_lower_bound"),
                 detail=meta_described(r["targeting"])["summary"])
            for r in saved if isinstance(r.get("targeting"), dict) and str(r.get("run_status", "")).lower() != "deleted"
        ]
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Saved audiences: {exc}")
    try:
        custom = meta_list(api, f"/act_{account}/customaudiences",
                           "id,name,subtype,approximate_count_lower_bound,delivery_status")
        found["audiences"]["custom"] = [
            dict(remote_id=r["id"], name=r.get("name"), size=r.get("approximate_count_lower_bound"),
                 detail=META_SUBTYPES.get(r.get("subtype")) or words(r.get("subtype")),
                 usable=(r.get("delivery_status") or {}).get("code", 200) == 200)
            for r in custom
        ]
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Custom audiences: {exc}")
    return found


def meta_search(api, account, kind, query):
    if not query:
        raise ValueError("Say what to search for.")
    if kind == "location":
        data = api.request("GET", "/search", params={
            "type": "adgeolocation", "q": query, "location_types": json.dumps(list(META_PLACES)), "limit": 15})
        return [
            dict(kind="location", remote_id=r["key"], name=r.get("name") or r["key"], spec={"type": r["type"]},
                 detail=f"{words(r['type'])} · " + ", ".join(v for v in (r.get("region"), r.get("country_name")) if v))
            for r in data.get("data") or [] if r.get("type") in META_PLACES and r.get("key")
        ]
    wanted = META_DETAIL[kind]
    data = api.request("GET", f"/act_{account}/targetingsearch", params={"q": query, "limit_type": wanted, "limit": 20})
    return [
        dict(kind=kind, remote_id=r["id"], name=r["name"], size=r.get("audience_size_lower_bound"),
             detail=" > ".join(str(p) for p in r.get("path") or []) or r.get("description") or "")
        for r in data.get("data") or [] if r.get("id") and r.get("name") and r.get("type", wanted) == wanted
    ]


def meta_targeting(base, saved, places, include, exclude):
    """A new ad set's targeting: the copied ad set's, with who or where replaced."""
    spec = {key: value for key, value in deepcopy(base).items() if key not in META_AUTOMATION}
    if saved:
        theirs = {k: v for k, v in deepcopy(saved.spec).items() if k not in META_PLACEMENT | META_AUTOMATION}
        spec = {k: v for k, v in spec.items() if k in META_PLACEMENT} | theirs
    if places:
        geo = defaultdict(list)
        for place in places:
            key = META_PLACES[place.spec["type"]]
            geo[key].append(place.remote_id if key == "countries" else {"key": place.remote_id})
        spec.pop("excluded_geo_locations", None)
        spec["geo_locations"] = dict(geo)
    if include or exclude:
        spec = {k: v for k, v in spec.items() if k in META_PLACEMENT | META_GEO | META_DEMOGRAPHICS}
        for group in include:
            custom = [t for t in group if t.kind == "custom"]
            if custom and (len(custom) != len(group) or "custom_audiences" in spec):
                raise ValueError("On Meta, put the custom audiences together in one group of their own.")
            if custom:
                spec["custom_audiences"] = [{"id": t.remote_id} for t in custom]
                continue
            entry = defaultdict(list)
            for t in group:
                entry[META_DETAIL[t.kind]].append({"id": t.remote_id, "name": t.name})
            spec.setdefault("flexible_spec", []).append(dict(entry))
        for t in exclude:
            if t.kind == "custom":
                spec.setdefault("excluded_custom_audiences", []).append({"id": t.remote_id})
            else:
                spec.setdefault("exclusions", {}).setdefault(META_DETAIL[t.kind], []).append(
                    {"id": t.remote_id, "name": t.name})
    if not spec.get("geo_locations"):
        raise ValueError("The new line needs a place to run in.")
    spec["targeting_automation"] = {"advantage_audience": 0}
    return spec


def meta_create(api, line, source, name, daily_cents, targeting):
    if not int(source.get("daily_budget") or 0):
        raise ValueError(
            "That ad set's campaign holds the budget, so a new ad set can't have a daily budget of its own. "
            "Copy a line whose ad set has its own daily budget."
        )
    payload = {
        "name": name, "campaign_id": source["campaign_id"], "daily_budget": daily_cents, "status": "PAUSED",
        "billing_event": source["billing_event"], "optimization_goal": source["optimization_goal"],
        "targeting": json.dumps(targeting),
    }
    payload |= {key: source[key] for key in META_COPIED if source.get(key) not in (None, "")}
    payload |= {key: json.dumps(source[key]) for key in META_COPIED_JSON if source.get(key)}

    def send():
        try:
            return str(api.request("POST", "/act_" + line.account + "/adsets", form=payload)["id"])
        except MetaRequestRejected as exc:
            raise Refused(f"Meta refused the line: {exc.explanation or exc}") from None

    return send


# LinkedIn


def clauses(criteria):
    """The groups a member must match, each as {facet: [URNs]}."""
    return [{facet.removeprefix(FACET): list(urns) for facet, urns in (clause.get("or") or {}).items()}
            for clause in (criteria.get("include") or {}).get("and") or []]


def left_out(criteria):
    return {facet.removeprefix(FACET): list(urns)
            for facet, urns in ((criteria.get("exclude") or {}).get("or") or {}).items()}


def criteria_urns(criteria):
    return {urn for group in [*clauses(criteria), left_out(criteria)] for urns in group.values() for urn in urns}


def linkedin_kind(urn, facet=""):
    parts = str(urn).split(":")
    return LINKEDIN_URNS.get(parts[2] if len(parts) > 3 else "") or (facet.removeprefix(FACET)[:30] or "other")


def linkedin_names(db, api, account, urns):
    """Names for targeting URNs: those already read, then the rest asked of LinkedIn.

    Returns the names and the newly learned options to keep.
    """
    urns = sorted(set(urns))
    names = dict(db.execute(select(AdTarget.remote_id, AdTarget.name).where(
        AdTarget.network == "linkedin", AdTarget.account.in_(["", account]), AdTarget.remote_id.in_(urns))).all())
    missing = [u for u in urns if u not in names and not u.startswith(("urn:li:locale:", "urn:li:adSegment:"))]
    learned = []
    for start in range(0, len(missing), 25):
        path = ("/adTargetingEntities?q=urns&urns=" + linkedin.restli_list(missing[start:start + 25])
                + "&locale=(language:en,country:US)")
        try:
            rows = api.request("GET", path).get("elements") or []
        except ValueError:
            break  # Names are a courtesy. The URNs still say what is targeted.
        for r in rows:
            if r.get("urn") and r.get("name"):
                names[r["urn"]] = r["name"]
                learned.append(dict(kind=linkedin_kind(r["urn"], r.get("facetUrn") or ""), remote_id=r["urn"],
                                    name=r["name"]))
    return names, learned


def linkedin_described(criteria, names, expansion=False):
    kinds = {facet: kind for kind, facet in LINKEDIN_FACETS.items()}

    def named(urn):
        return names.get(urn) or " ".join(str(urn).split(":")[2:])

    def group(entry):
        return " or ".join(f"{KIND_LABELS.get(kinds.get(facet)) or words(facet)}: {', '.join(map(named, urns))}"
                           for facet, urns in entry.items() if facet not in LINKEDIN_PLACES | LINKEDIN_KEPT and urns)

    places, who = [], []
    for clause in clauses(criteria):
        places += [named(urn) for facet in LINKEDIN_PLACES for urn in clause.get(facet, [])]
        if text := group(clause):
            who.append(text)
    if text := group(left_out(criteria)):
        who.append("not " + text)
    notes = ["LinkedIn audience expansion is on, so these ads may reach beyond this targeting."] if expansion else []
    return described(places, who, notes)


def linkedin_account(db, api, lines):
    account = lines[0].account
    owner = quote("urn:li:sponsoredAccount:" + account, safe="")
    found = {"lines": {}, "audiences": {}, "options": [], "problems": []}
    campaigns, templates, segments = {}, [], None
    for line in lines:
        try:
            campaigns[line.id] = api.request("GET", f"/adAccounts/{account}/adCampaigns/{line.budget_id}")
        except ValueError as exc:
            found["problems"].append(f"Campaign {line.budget_id}: {exc}")
    try:
        path = f"/adTargetTemplates?q=account&account={owner}&sortField=NAME&sortOrder=ASCENDING"
        templates = [r for r in api.request("GET", path).get("elements") or []
                     if r.get("id") and isinstance(r.get("targetingCriteria"), dict)]
        found["audiences"]["saved"] = []
    except ValueError as exc:
        found["problems"].append(f"Saved audiences: {exc}")
    try:
        segments = api.request("GET", f"/dmpSegments?q=account&account={owner}&start=0&count=100").get("elements") or []
    except ValueError as exc:
        found["problems"].append(
            f"Matched audiences: {exc} LinkedIn shares them only with apps that hold its Audiences permission "
            "(rw_dmp_segments)."
        )
    if segments is not None:
        found["audiences"]["custom"] = [
            dict(remote_id=d["destinationSegmentId"], name=r.get("name"), size=d.get("audienceSize"),
                 detail=LINKEDIN_SEGMENTS.get(r.get("type")) or words(r.get("type")), usable=d.get("status") == "READY")
            for r in segments for d in r.get("destinations") or []
            if str(d.get("destinationSegmentId", "")).startswith("urn:li:adSegment:")
        ]
    criteria = [c.get("targetingCriteria") or {} for c in campaigns.values()] + [t["targetingCriteria"] for t in templates]
    names, found["options"] = linkedin_names(db, api, account, {urn for c in criteria for urn in criteria_urns(c)})
    names |= {r["remote_id"]: r["name"] for r in found["audiences"].get("custom", []) if r.get("name")}
    for key, campaign in campaigns.items():
        found["lines"][key] = linkedin_described(campaign.get("targetingCriteria") or {}, names,
                                                 bool(campaign.get("audienceExpansionEnabled")))
    for t in templates:
        found["audiences"]["saved"].append(dict(
            remote_id=t["id"], name=t.get("name"), spec=t["targetingCriteria"], size=t.get("approximateMemberCount"),
            detail=linkedin_described(t["targetingCriteria"], names)["summary"]))
    return found


def linkedin_search(api, kind, query):
    facet = quote(FACET + LINKEDIN_FACETS[kind], safe="")
    tail = "&locale=(language:en,country:US)"
    if kind in LINKEDIN_LISTED:
        path = f"/adTargetingEntities?q=adTargetingFacet&queryVersion=QUERY_USES_URNS&facet={facet}{tail}"
        rows = [r for r in api.request("GET", path).get("elements") or []
                if all(word in str(r.get("name", "")).lower() for word in query.lower().split())]
    elif not query:
        raise ValueError("Say what to search for.")
    else:
        path = (f"/adTargetingEntities?q=typeahead&queryVersion=QUERY_USES_URNS&facet={facet}"
                f"&query={quote(query, safe='')}{tail}")
        rows = api.request("GET", path).get("elements") or []
    return [dict(kind=kind, remote_id=r["urn"], name=r["name"]) for r in rows if r.get("urn") and r.get("name")]


def linkedin_targeting(base, saved, places, include, exclude):
    """A new campaign's targeting: the copied campaign's, with who or where replaced."""
    def place(facet):
        return facet in LINKEDIN_PLACES

    groups, out = clauses(base), left_out(base)
    if saved:
        kept = [{f: v for f, v in g.items() if f in LINKEDIN_KEPT} for g in groups]
        groups, out = clauses(saved.spec), left_out(saved.spec)
        if not any(f in LINKEDIN_KEPT for g in groups for f in g):
            groups += kept
    if places:
        groups = [{f: v for f, v in g.items() if not place(f)} for g in groups]
        out = {f: v for f, v in out.items() if not place(f)}
        groups.insert(0, {"locations": [t.remote_id for t in places]})
    if include or exclude:
        groups = [{f: v for f, v in g.items() if place(f) or f in LINKEDIN_KEPT} for g in groups]
        out = {f: v for f, v in out.items() if place(f)}
        for group in include:
            entry = defaultdict(list)
            for t in group:
                entry[LINKEDIN_FACETS[t.kind]].append(t.remote_id)
            groups.append(dict(entry))
        for t in exclude:
            out.setdefault(LINKEDIN_FACETS[t.kind], []).append(t.remote_id)
    groups = [g for g in groups if g]
    if not any(place(f) for g in groups for f in g):
        raise ValueError("The new line needs a place to run in.")
    criteria = {"include": {"and": [{"or": {FACET + f: urns for f, urns in g.items()}} for g in groups]}}
    if out:
        criteria["exclude"] = {"or": {FACET + f: urns for f, urns in out.items()}}
    return criteria


def linkedin_create(api, line, source, name, daily_cents, targeting):
    payload = {key: source[key] for key in LINKEDIN_COPIED if key in source} | {
        "account": "urn:li:sponsoredAccount:" + line.account,
        "name": name,
        "status": "PAUSED",
        "audienceExpansionEnabled": False,
        "dailyBudget": {"amount": format(Decimal(daily_cents) / 100, ".2f"), "currencyCode": "USD"},
        "runSchedule": {"start": int(datetime.now(timezone.utc).timestamp() * 1000)},
        "targetingCriteria": targeting,
    }

    def send():
        try:
            response = api.client.post(api.base + f"/adAccounts/{line.account}/adCampaigns", headers=api.headers,
                                       json=payload, follow_redirects=False)
        except httpx.HTTPError:
            raise ValueError("linkedin ads connection failed.") from None
        if response.status_code in {400, 401, 403, 404, 422}:
            try:
                said = " ".join(str(response.json().get("message") or "").split())[:240]
            except (ValueError, AttributeError):
                said = ""
            raise Refused(f"LinkedIn refused the line: {said or 'HTTP ' + str(response.status_code)}")
        if response.status_code != 201 or not response.headers.get("x-restli-id"):
            raise ValueError("LinkedIn did not confirm the new campaign.")
        return response.headers["x-restli-id"].rsplit(":", 1)[-1]

    return send


# Reading and searching


def sync_account(db, settings, lines, client):
    """Read what one ad account's lines target and the audiences it holds.

    A part the platform won't share is recorded on the account and leaves what was read before in place.
    """
    network, account = lines[0].network, lines[0].account
    started = now()
    try:
        api = AdsAPI(db, settings, lines[0], client)
        found = (meta_account if network == "meta" else linkedin_account)(db, api, lines)
    except ValueError as exc:
        found = {"lines": {}, "audiences": {}, "options": [], "problems": [str(exc)]}
    locked_policy(db)
    for line in lines:
        if line.id in found["lines"]:
            line.targeting = found["lines"][line.id] | {"read_at": started.isoformat(timespec="seconds")}
    for kind, rows in found["audiences"].items():
        current = {remember(db, network, kind, account=account, seen=started, **row).id for row in rows}
        for gone in db.scalars(select(AdTarget).where(AdTarget.network == network, AdTarget.account == account,
                                                      AdTarget.kind == kind)):
            if gone.id not in current:
                db.delete(gone)
    for option in found["options"]:
        remember(db, network, seen=started, **option)
    sync = db.get(AdAccountSync, (network, account))
    if sync is None:
        sync = AdAccountSync(network=network, account=account, error="", list_error="")
        db.add(sync)
    sync.audiences_at, sync.audiences_error = started, " ".join(found["problems"])[:1500]
    db.commit()
    return found["problems"]


def search(db, settings, client, platform, kind, query):
    """Look up options in a platform's targeting catalogue, and keep the ones it returns."""
    network = network_of(platform)
    if network not in NETWORKS or kind not in KINDS[network]:
        raise ValueError("Search Meta or LinkedIn for one of: "
                         + "; ".join(f"{NAMES[n]}: {', '.join(KINDS[n])}" for n in NETWORKS) + ".")
    registered = [line for (found, _), lines in accounts(db).items() if found == network for line in lines]
    if not registered:
        raise ValueError(f"Register a {NAMES[network]} advertising line first.")
    line = registered[0]
    query = " ".join(str(query or "").split())[:100]
    api = AdsAPI(db, settings, line, client)
    rows = meta_search(api, line.account, kind, query) if network == "meta" else linkedin_search(api, kind, query)
    locked_policy(db)
    seen = now()
    return [remember(db, network, seen=seen, **row) for row in rows[:25]]


def overview(db, settings, platform, today):
    """What the weekly review can build a test line from on one platform."""
    network = network_of(platform)
    if network not in NETWORKS:
        raise ValueError("Studio reads and sets targeting on Meta (facebook, instagram) and LinkedIn only. Here, "
                         "use recommend_targeting to ask an administrator for the test line.")
    state = policy(db)
    lines = [line for (found, _), rows in accounts(db).items() if found == network for line in rows]
    held = db.scalars(select(AdTarget).where(AdTarget.network == network, AdTarget.kind.in_(ACCOUNT_KINDS),
                                             AdTarget.account.in_({line.account for line in lines}))
                      .order_by(AdTarget.kind, AdTarget.name)).all()
    blocked = writable(db, settings, state, lines[0].platform, today) if lines else "No line is registered here."
    if not on(db, "agent_test_lines", state):
        blocked = "Administrators have turned off creating test lines."
    return {
        "lines": [
            {"line": line.id, "platform": line.platform, "pool": line.pool, "active": line.active,
             "audience": line.audience, "location": line.location, "daily_cents": line.daily_cents,
             "targets": (line.targeting or {}).get("summary"), "notes": (line.targeting or {}).get("notes", [])}
            for line in lines
        ],
        "saved_audiences": [{"ref": t.id, "name": t.name, "people": t.size, "targets": t.detail}
                            for t in held if t.kind == "saved"],
        "custom_audiences": [{"ref": t.id, "name": t.name, "type": t.detail, "people": t.size, "usable": t.usable}
                             for t in held if t.kind == "custom"],
        "search_kinds": list(KINDS[network]),
        "can_create_lines": not blocked,
        "why_not": blocked,
        "max_daily_cents": state.monthly_cents * state.reserve_percent // 100 // 28,
        "unread": [sync.audiences_error for (found, account) in accounts(db) if found == network
                   if (sync := db.get(AdAccountSync, (found, account))) and sync.audiences_error],
    }


# Creating and turning on


def writable(db, settings, state, platform, today):
    """Why Studio can't create or turn on a line now. Empty when it can."""
    if not (settings.ads_enabled and settings.ads_writes_enabled):
        return "Ad writes are off in this Studio."
    if state.mode != "managed" or not state.started or today < state.started + timedelta(days=14):
        return "Creating lines needs the managed rollout, after 14 days of recommendations."
    account = db.get(Account, platform, populate_existing=True)
    if state.killed or db.get(Control, 1).killed or account is None or account.paused:
        return "Ad changes are stopped or this platform is paused."
    return ""


def chosen(db, line, spec):
    """The audiences and options a request names, each one read from this line's platform."""
    def rows(refs, kinds, what):
        found = [db.get(AdTarget, ref) for ref in refs]
        if any(t is None or t.network != line.network or t.account not in ("", line.account)
               or t.kind not in kinds or not t.usable for t in found):
            raise ValueError(f"Use {what} that get_platform_targeting or find_targeting returned for this platform.")
        return found

    who = set(KINDS[line.network]) - {"location"} | {"custom"}
    saved = rows([spec.saved_audience], {"saved"}, "a saved audience")[0] if spec.saved_audience else None
    places = rows(spec.locations, {"location"}, "location refs")
    include = [rows(group, who, "option or custom-audience refs") for group in spec.include if group]
    exclude = rows(spec.exclude, who, "option or custom-audience refs")
    if saved and (include or exclude):
        raise ValueError("A saved audience already says who the line reaches. Give it alone, or with locations.")
    return saved, places, include, exclude


def create_line(db, settings, client, spec, actor, today):
    """Create one paused test line on its ad platform and register it, inactive, for a person to turn on."""
    state = locked_policy(db)
    model = db.get(AdLine, spec.like_line)
    if not model or model.deleted_at is not None or model.network not in NETWORKS:
        raise ValueError("Copy a registered Meta or LinkedIn line.")
    if issue := writable(db, settings, state, model.platform, today):
        raise ValueError(issue)
    audience, network = listed(spec.audience), model.network
    ceiling = state.monthly_cents * state.reserve_percent // 100 // 28
    if not state.daily_floor <= spec.daily_cents <= ceiling:
        raise ValueError(
            f"A test line's daily budget must be at least {state.daily_floor} cents and at most {ceiling}, "
            "so two arms can run 14 days inside the monthly testing reserve."
        )
    saved, places, include, exclude = chosen(db, model, spec)
    location = " ".join(spec.location.split()) or (", ".join(t.name for t in places)[:200] if places else model.location)
    week = today - timedelta(days=today.weekday())
    key = hashlib.sha256(json.dumps([str(week), spec.model_dump(exclude={"reason"})], sort_keys=True).encode()).hexdigest()
    if previous := db.scalar(select(AdLineRequest).where(AdLineRequest.key == key)):
        return previous  # Asked again in the same week: the line is made once.
    asked = db.scalars(select(AdLineRequest).where(AdLineRequest.created_at >= datetime.combine(week, datetime.min.time()),
                                                   AdLineRequest.state != "refused")).all()
    if len(asked) >= WEEKLY_LINES:
        raise ValueError(f"Studio creates at most {WEEKLY_LINES} test lines a week.")
    api = AdsAPI(db, settings, model, client)
    api.check_currency()
    request = AdLineRequest(key=key, platform=model.platform, network=network, account=model.account,
                            spec=spec.model_dump(), actor=actor)
    # The tag tells one requested line from another in an ads manager.
    name = " · ".join(filter(None, [f"Studio test {key[:6]}", label(audience), location]))[:150]
    if network == "meta":
        source = api.request("GET", "/" + model.budget_id, params={"fields": (
            "account_id,campaign_id,daily_budget,billing_event,optimization_goal,bid_strategy,bid_amount,"
            "promoted_object,destination_type,attribution_spec,targeting")})
        if str(source.get("account_id")) != model.account:
            raise ValueError("Meta account mismatch.")
        targeting = meta_targeting(source.get("targeting") or {}, saved, places, include, exclude)
        names = {t.remote_id: t.name for t in places}
        send = meta_create(api, model, source, name, spec.daily_cents, targeting)
        summary = meta_described(targeting, names)
    else:
        source = api.request("GET", api.path)
        if not isinstance(source.get("targetingCriteria"), dict):
            raise ValueError("LinkedIn shows no targeting on that campaign to copy.")
        targeting = linkedin_targeting(source["targetingCriteria"], saved, places, include, exclude)
        names, _ = linkedin_names(db, api, model.account, criteria_urns(targeting))
        send = linkedin_create(api, model, source, name, spec.daily_cents, targeting)
        summary = linkedin_described(targeting, names)
    request.plan = {"name": name, "summary": summary["summary"], "like": model.id, "audience": audience,
                    "location": location, "daily_cents": spec.daily_cents, "reason": spec.reason}
    # Saved before anything is sent, so an answer that never arrives can't lead to a second line.
    db.add(request)
    db.flush()
    request_id = request.id
    audit(db, actor, "line_create_claim", request_id, {"platform": model.platform, "name": name,
                                                        "daily_cents": spec.daily_cents})
    db.commit()

    def close(outcome, detail, action):
        db.rollback()
        locked_policy(db)
        row = db.get(AdLineRequest, request_id, populate_existing=True)
        row.state, row.detail = outcome, detail
        audit(db, actor, action, request_id, {"platform": row.platform, "name": name})
        db.commit()
        return detail

    try:
        if writable(db, settings, locked_policy(db), model.platform, today):
            raise Refused("Ad changes were stopped before the line was sent.")
        remote = send()
    except Refused as exc:
        raise ValueError(close("refused", str(exc), "line_create_refused")) from None
    except Exception:
        raise ValueError(close(
            "uncertain", f"{NAMES[network]} didn't confirm the line. Look for “{name}” in the ad account before "
            "asking for it again.", "line_create_unverified")) from None
    request = db.get(AdLineRequest, request_id, populate_existing=True)
    request.remote_id = remote
    db.commit()
    try:
        locked_policy(db)
        row = register(db, LineInput(campaign_ids=model.campaign_ids, platform=model.platform, account=model.account,
                                     report_id=remote, budget_id=remote, daily_cents=spec.daily_cents, currency="USD",
                                     pool="test", location=location, audience=audience), actor)
        verified = AdsAPI(db, settings, row, client)
        if verified.budget(row) != 0 or verified.budget(row, include_paused=True) != spec.daily_cents:
            raise ValueError("Provider did not confirm the paused line.")
        row.active = False
        row.targeting = stored(verified, row, targeting, names, summary) | {"read_at": now().isoformat(timespec="seconds")}
        request = db.get(AdLineRequest, request_id, populate_existing=True)
        request.state, request.line_id = "created", row.id
        if row.targeting.get("differs"):
            # Kept with the request: the daily read replaces the line's own note.
            request.plan = request.plan | {"differs": True}
        audit(db, actor, "line_created", row.id, {"platform": row.platform, "name": name, "targets": summary["summary"][:300]})
        db.commit()
        return request
    except Exception:
        raise ValueError(close(
            "uncertain", f"{NAMES[network]} made “{name}” ({remote}) but Studio couldn't confirm it is paused "
            "with the right budget. Check it in the ad account.", "line_create_unverified")) from None


def stored(api, line, sent, names, planned):
    """What the platform now says a new line targets, with a note if that isn't what Studio sent."""
    try:
        if line.network == "meta":
            seen, spec = meta_line(api, line, names)
            kept = meta_atoms(sent) <= meta_atoms(spec)
        else:
            spec = api.request("GET", api.path).get("targetingCriteria") or {}
            seen, kept = linkedin_described(spec, names), criteria_urns(sent) <= criteria_urns(spec)
    except (ValueError, TypeError, KeyError):
        return planned  # The line exists and is paused. Its targeting is read again with the daily job.
    if not kept:
        seen["differs"] = True
        seen["notes"].append("The targeting the platform saved differs from what Studio sent. Check it in the "
                             "ad account before turning this line on.")
    return seen


def can_turn_on(db, line):
    """Whether a line is one Studio created that is still waiting, never yet an experiment arm."""
    if line.deleted_at is not None or line.active or line.pool != "test":
        return False
    made = db.scalar(select(AdLineRequest.id).where(AdLineRequest.line_id == line.id, AdLineRequest.state == "created"))
    used = db.scalar(select(AdExperiment.id).where(
        (AdExperiment.arms["control_line"].as_string() == line.id)
        | (AdExperiment.arms["variant_line"].as_string() == line.id)).limit(1))
    return bool(made) and not used


def turn_on(db, settings, client, key, actor, today):
    """Start a line Studio created. It holds no ads, so nothing is spent until an experiment's ads start."""
    state = locked_policy(db)
    line = db.get(AdLine, key, populate_existing=True)
    if not line or not can_turn_on(db, line):
        raise ValueError("Only a paused test line that Studio created, and no experiment has used, can be turned on here.")
    if issue := writable(db, settings, state, line.platform, today):
        raise ValueError(issue)
    api = AdsAPI(db, settings, line, client)
    if line.network == "meta":
        holds = api.request("GET", "/" + line.budget_id + "/ads", params={"fields": "id", "limit": 1}).get("data")
    else:
        holds = linkedin.creative_page(api, line.account, "campaigns",
                                       ["urn:li:sponsoredCampaign:" + line.budget_id]).get("elements")
    if holds:
        raise ValueError("This line already holds ads, so turning it on would start spending. Turn it on in the "
                         "ad account once you have checked them.")
    if api.budget(line, include_paused=True) != line.daily_cents:
        raise ValueError("The line's budget in the ad account differs from Studio's. Check it before turning it on.")
    audit(db, actor, "line_on_claim", key, {"daily_cents": line.daily_cents})
    db.commit()
    try:
        state = locked_policy(db)
        db.refresh(line)
        if writable(db, settings, state, line.platform, today) or not can_turn_on(db, line):
            raise ValueError("Approval changed.")
        api.resume(line)
        if api.budget(line, require_active=True) != line.daily_cents:
            raise ValueError("Provider did not confirm the line is on.")
        line.active = True
        audit(db, actor, "line_on", key, {"daily_cents": line.daily_cents})
        db.commit()
    except Exception:
        db.rollback()
        audit(db, actor, "line_on_unverified", key)
        db.commit()
        raise ValueError("The ad platform didn't confirm the line is on. Check it in the ad account.") from None
