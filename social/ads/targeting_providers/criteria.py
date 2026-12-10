"""Targeting criteria, provider field names and line specifications."""

from collections import defaultdict
from typing import Literal

from pydantic import Field
from sqlalchemy import select

from ...db import now
from ..data import Input
from ..models import AdLine

NAMES = {
    "meta": "Meta", "linkedin": "LinkedIn", "x": "X", "tiktok": "TikTok", "pinterest": "Pinterest",
    "google": "Google Ads", "microsoft": "Microsoft Advertising", "reddit": "Reddit", "chatgpt": "ChatGPT Ads",
}
NETWORKS = tuple(NAMES)  # Networks whose lines' targeting and accounts' audiences Studio reads
CREATES = ("meta", "linkedin", "x", "tiktok", "pinterest")  # Networks Studio creates test lines on
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
ACCOUNT_KINDS = ("saved", "custom")  # Audiences an ad account holds, as opposed to catalogue options
WEEKLY_LINES = 6  # Three experiments can start in a week, each with two arms.
KIND_LABELS = {
    "location": "Places",
    "interest": "Interests",
    "behavior": "Behaviors",
    "job_title": "Job titles",
    "employer": "Employers",
    "industry": "Industries",
    "life_event": "Life events",
    "job_function": "Job functions",
    "seniority": "Seniority",
    "title": "Job titles",
    "company_size": "Company sizes",
    "skill": "Skills",
    "community": "Communities",
    "interest_keyword": "Interest keywords",
    "custom": "Audiences",
}

# Meta: what each key of an ad set's targeting decides.
META_PLACEMENT = {
    "publisher_platforms",
    "facebook_positions",
    "instagram_positions",
    "messenger_positions",
    "audience_network_positions",
    "threads_positions",
    "whatsapp_positions",
    "device_platforms",
    "user_device",
    "user_os",
    "wireless_carrier",
    "brand_safety_content_filter_levels",
    "excluded_publisher_categories",
    "excluded_publisher_list_ids",
}
META_GEO = {"geo_locations", "excluded_geo_locations"}
META_DEMOGRAPHICS = {"age_min", "age_max", "genders", "locales"}
# Settings that let Meta reach beyond the targeting. A test line reaches the audience it is labelled with.
META_AUTOMATION = {
    "targeting_automation",
    "targeting_relaxation_types",
    "targeting_optimization",
    "age_range",
}
META_DETAIL = {
    "interest": "interests",
    "behavior": "behaviors",
    "job_title": "work_positions",
    "employer": "work_employers",
    "industry": "industries",
    "life_event": "life_events",
}
META_PLACES = {
    "country": "countries",
    "region": "regions",
    "city": "cities",
    "zip": "zips",
    "geo_market": "geo_markets",
}
META_SUBTYPES = {
    "CUSTOM": "Customer list",
    "WEBSITE": "Website visitors",
    "APP": "App activity",
    "LOOKALIKE": "Lookalike",
    "ENGAGEMENT": "Engaged with your content",
    "VIDEO": "Video viewers",
}
META_COPIED = ("bid_strategy", "bid_amount", "destination_type")
META_COPIED_JSON = ("promoted_object", "attribution_spec")

FACET = "urn:li:adTargetingFacet:"
LINKEDIN_FACETS = {
    "location": "locations",
    "industry": "industries",
    "job_function": "jobFunctions",
    "seniority": "seniorities",
    "title": "titles",
    "company_size": "staffCountRanges",
    "skill": "skills",
    "interest": "interests",
    "employer": "employers",
    "custom": "audienceMatchingSegments",
}
LINKEDIN_LISTED = {"job_function", "seniority", "company_size"}  # Short lists LinkedIn gives whole
LINKEDIN_PLACES = {"locations", "profileLocations"}
LINKEDIN_KEPT = {"interfaceLocales"}  # The language of a member's LinkedIn, kept from the line copied
LINKEDIN_URNS = {
    "geo": "location",
    "industry": "industry",
    "function": "job_function",
    "seniority": "seniority",
    "title": "title",
    "staffCountRange": "company_size",
    "skill": "skill",
    "interest": "interest",
    "organization": "employer",
}
LINKEDIN_SEGMENTS = {
    "USER": "Contact segment",
    "COMPANY": "Company segment",
    "USER_LIST_UPLOAD": "Contact list",
    "COMPANY_LIST_UPLOAD": "Company list",
}
# What a new campaign takes from the one it copies. Its name, budget, schedule, status and targeting are its own.
LINKEDIN_COPIED = (
    "campaignGroup",
    "type",
    "objectiveType",
    "costType",
    "optimizationTargetType",
    "format",
    "locale",
    "offsiteDeliveryEnabled",
    "creativeSelection",
    "unitCost",
    "politicalIntent",
    "connectedTelevisionOnly",
    "associatedEntity",
    "offsitePreferences",
    "optimizationPreference",
    "pacingStrategy",
)
KINDS = {"meta": ("location", *META_DETAIL), "linkedin": tuple(k for k in LINKEDIN_FACETS if k != "custom"),
         "pinterest": ("location",), "x": ("location", "interest"), "tiktok": ("location", "interest"),
         "google": ("location", "interest"), "microsoft": ("location",), "reddit": ("location", "community", "interest"),
         "chatgpt": ("location",)}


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
        "",
        max_length=200,
        description="A short label for where the new line runs, such as 'Chicago'. Empty keeps the copied line's label.",
    )
    daily_cents: int = Field(gt=0, le=2_000_000_000)
    arm: Literal["control", "variant"] = Field(
        "control",
        description="Which arm of the test the line is for. Two requests in a week that match in everything, arm "
        "included, are one line, so two lines that are exact copies need different arms.",
    )
    saved_audience: str = Field(
        "",
        max_length=36,
        description="The ref of a saved audience from get_platform_targeting. Replaces who and where the copied "
        "line targets with that audience.",
    )
    locations: list[str] = Field(
        default_factory=list,
        max_length=25,
        description="Refs of location options from find_targeting. Replaces where the line runs.",
    )
    include: list[list[str]] = Field(
        default_factory=list,
        max_length=5,
        description="Replaces who the line reaches. Each inner list is one group of option or custom-audience "
        "refs. A person must match at least one ref in every group.",
    )
    exclude: list[str] = Field(
        default_factory=list, max_length=25, description="Refs of people to leave out."
    )
    reason: str = Field(
        min_length=5, max_length=400, description="What the line is for, for the person who reviews it."
    )


def network_of(platform):
    return {"facebook": "meta", "instagram": "meta", "youtube": "google"}.get(platform, platform)


def words(code):
    return str(code or "").replace("_", " ").capitalize()


def accounts(db):
    """Each ad account Studio reads targeting from that has a current registered line, and its lines."""
    found = defaultdict(list)
    for line in db.scalars(
        select(AdLine)
        .where(AdLine.deleted_at.is_(None), AdLine.network.in_(NETWORKS))
        .order_by(AdLine.active.desc(), AdLine.platform, AdLine.id)
    ):
        found[(line.network, line.account)].append(line)
    return dict(found)


def known(db, network, ids, account=""):
    """Names Studio already read for these option or audience IDs on a network."""
    from ..models import AdTarget

    ids = {str(i) for i in ids if i not in (None, "")}
    if not ids:
        return {}
    return dict(db.execute(select(AdTarget.remote_id, AdTarget.name).where(
        AdTarget.network == network, AdTarget.account.in_(["", account]), AdTarget.remote_id.in_(ids))).all())


def ages(low=None, high=None):
    """An age range in words, or nothing for everyone 18 and over."""
    low, high = int(low or 18), int(high or 0)
    if low <= 18 and (not high or high >= 65):
        return []
    return [f"Ages {low}–{high}" if high and high < 65 else f"Ages {low}+"]


def genders(values):
    found = {str(v).lower() for v in values or []} - {"unknown", "", "gender_unlimited"}
    return {frozenset({"male"}): ["Men"], frozenset({"female"}): ["Women"]}.get(frozenset(found), [])


def epoch_day(seconds):
    """A date from seconds since 1970, in UTC."""
    from datetime import datetime, timezone

    return datetime.fromtimestamp(int(seconds), timezone.utc).date().isoformat() if seconds else None


def described(places, who, notes=(), shows=(), runs=()):
    """A line's or audience's targeting in words: where, who, where its ads appear and when they run."""
    summary = (", ".join(places) or "No place set") + " · " + ("; and ".join(who) or "everyone there")
    if shows:
        summary += " · Shows on " + ", ".join(shows)
    if runs:
        summary += " · " + "; ".join(runs)
    return {"summary": summary[:1000], "places": places[:50], "who": who[:20], "placements": list(shows)[:20],
            "schedule": list(runs)[:10], "notes": list(notes)}


def clock(minute):
    return f"{int(minute) // 60:02d}:{int(minute) % 60:02d}"


def day_span(days):
    """Weekdays (0 is Monday) in words, runs of three or more joined: Mon–Fri, Sat, Sun."""
    days, parts, run = sorted(set(days)), [], []
    for day in days:
        if run and day != run[-1] + 1:
            parts.append(run)
            run = []
        run.append(day)
    if run:
        parts.append(run)
    return ", ".join(f"{DAYS[r[0]]}–{DAYS[r[-1]]}" if len(r) > 2 else ", ".join(DAYS[d] for d in r) for r in parts)


def hours(slots, zone=""):
    """When in the week ads run, from (weekday with 0 as Monday, start minute, end minute) slots.

    Slots that cover the whole week say nothing, so a line without a day-and-hour schedule reads the same.
    """
    times = defaultdict(set)
    for day, start, end in slots:
        times[(int(start), int(end))].add(int(day))
    if not times or times == {(0, 1440): set(range(7))}:
        return []
    parts = [f"{day_span(days)} {clock(start)}–{clock(end)}"
             for (start, end), days in sorted(times.items(), key=lambda item: (min(item[1]), item[0]))]
    return ["Runs " + "; ".join(parts) + (f" ({zone})" if zone else "")]


def dates(start=None, end=None, today=None):
    """A line's start and end dates in words, when they limit it: a start still ahead, or any end."""

    def day(value):
        text = str(value or "")[:10]
        return text if len(text) == 10 and text[4] == "-" else ""

    today, start, end = str(today or now().date()), day(start), day(end)
    if end:
        return [f"From {start} to {end}" if start and start > today else f"Until {end}"]
    return [f"From {start}"] if start and start > today else []
