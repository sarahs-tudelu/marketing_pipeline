"""Read, search and create LinkedIn ad targeting."""

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import quote

import httpx
from sqlalchemy import select

from ..models import AdTarget
from ..promotions import linkedin
from .criteria import (
    FACET,
    KIND_LABELS,
    LINKEDIN_COPIED,
    LINKEDIN_FACETS,
    LINKEDIN_KEPT,
    LINKEDIN_LISTED,
    LINKEDIN_PLACES,
    LINKEDIN_SEGMENTS,
    LINKEDIN_URNS,
    Refused,
    dates,
    described,
    words,
)


def clauses(criteria):
    """The groups a member must match, each as {facet: [URNs]}."""
    return [
        {facet.removeprefix(FACET): list(urns) for facet, urns in (clause.get("or") or {}).items()}
        for clause in (criteria.get("include") or {}).get("and") or []
    ]


def left_out(criteria):
    return {
        facet.removeprefix(FACET): list(urns)
        for facet, urns in ((criteria.get("exclude") or {}).get("or") or {}).items()
    }


def criteria_urns(criteria):
    return {
        urn for group in [*clauses(criteria), left_out(criteria)] for urns in group.values() for urn in urns
    }


def linkedin_kind(urn, facet=""):
    parts = str(urn).split(":")
    return LINKEDIN_URNS.get(parts[2] if len(parts) > 3 else "") or (
        facet.removeprefix(FACET)[:30] or "other"
    )


def linkedin_names(db, api, account, urns):
    """Names for targeting URNs: those already read, then the rest asked of LinkedIn.

    Returns the names and the newly learned options to keep.
    """
    urns = sorted(set(urns))
    names = dict(
        db.execute(
            select(AdTarget.remote_id, AdTarget.name).where(
                AdTarget.network == "linkedin",
                AdTarget.account.in_(["", account]),
                AdTarget.remote_id.in_(urns),
            )
        ).all()
    )
    missing = [
        u for u in urns if u not in names and not u.startswith(("urn:li:locale:", "urn:li:adSegment:"))
    ]
    learned = []
    for start in range(0, len(missing), 25):
        path = (
            "/adTargetingEntities?q=urns&urns="
            + linkedin.restli_list(missing[start : start + 25])
            + "&locale=(language:en,country:US)"
        )
        try:
            rows = api.request("GET", path).get("elements") or []
        except ValueError:
            break  # Names are a courtesy. The URNs still say what is targeted.
        for r in rows:
            if r.get("urn") and r.get("name"):
                names[r["urn"]] = r["name"]
                learned.append(
                    dict(
                        kind=linkedin_kind(r["urn"], r.get("facetUrn") or ""),
                        remote_id=r["urn"],
                        name=r["name"],
                    )
                )
    return names, learned


def linkedin_runs(campaign):
    """A campaign's run dates. LinkedIn gives them in milliseconds since 1970, in UTC."""
    schedule = campaign.get("runSchedule") or {}

    def day(ms):
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).date().isoformat() if ms else None

    return dates(day(schedule.get("start")), day(schedule.get("end")))


def linkedin_shows(campaign):
    if campaign.get("offsiteDeliveryEnabled"):
        return ["LinkedIn and the LinkedIn Audience Network (partner apps and sites)"]
    return ["LinkedIn"]


def linkedin_described(criteria, names, expansion=False, campaign=None):
    kinds = {facet: kind for kind, facet in LINKEDIN_FACETS.items()}

    def named(urn):
        return names.get(urn) or " ".join(str(urn).split(":")[2:])

    def group(entry):
        return " or ".join(
            f"{KIND_LABELS.get(kinds.get(facet)) or words(facet)}: {', '.join(map(named, urns))}"
            for facet, urns in entry.items()
            if facet not in LINKEDIN_PLACES | LINKEDIN_KEPT and urns
        )

    places, who = [], []
    for clause in clauses(criteria):
        places += [named(urn) for facet in LINKEDIN_PLACES for urn in clause.get(facet, [])]
        if text := group(clause):
            who.append(text)
    if text := group(left_out(criteria)):
        who.append("not " + text)
    notes = (
        ["LinkedIn audience expansion is on, so these ads may reach beyond this targeting."]
        if expansion
        else []
    )
    if campaign is None:
        return described(places, who, notes)
    return described(places, who, notes, linkedin_shows(campaign), linkedin_runs(campaign))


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
        templates = [
            r
            for r in api.request("GET", path).get("elements") or []
            if r.get("id") and isinstance(r.get("targetingCriteria"), dict)
        ]
        found["audiences"]["saved"] = []
    except ValueError as exc:
        found["problems"].append(f"Saved audiences: {exc}")
    try:
        segments = (
            api.request("GET", f"/dmpSegments?q=account&account={owner}&start=0&count=100").get("elements")
            or []
        )
    except ValueError as exc:
        found["problems"].append(
            f"Matched audiences: {exc} LinkedIn shares them only with apps that hold its Audiences permission "
            "(rw_dmp_segments)."
        )
    if segments is not None:
        found["audiences"]["custom"] = [
            dict(
                remote_id=d["destinationSegmentId"],
                name=r.get("name"),
                size=d.get("audienceSize"),
                detail=LINKEDIN_SEGMENTS.get(r.get("type")) or words(r.get("type")),
                usable=d.get("status") == "READY",
            )
            for r in segments
            for d in r.get("destinations") or []
            if str(d.get("destinationSegmentId", "")).startswith("urn:li:adSegment:")
        ]
    criteria = [c.get("targetingCriteria") or {} for c in campaigns.values()] + [
        t["targetingCriteria"] for t in templates
    ]
    names, found["options"] = linkedin_names(
        db, api, account, {urn for c in criteria for urn in criteria_urns(c)}
    )
    names |= {r["remote_id"]: r["name"] for r in found["audiences"].get("custom", []) if r.get("name")}
    for key, campaign in campaigns.items():
        found["lines"][key] = linkedin_described(
            campaign.get("targetingCriteria") or {}, names, bool(campaign.get("audienceExpansionEnabled")), campaign
        )
    for t in templates:
        found["audiences"]["saved"].append(
            dict(
                remote_id=t["id"],
                name=t.get("name"),
                spec=t["targetingCriteria"],
                size=t.get("approximateMemberCount"),
                detail=linkedin_described(t["targetingCriteria"], names)["summary"],
            )
        )
    return found


def linkedin_search(api, kind, query):
    facet = quote(FACET + LINKEDIN_FACETS[kind], safe="")
    tail = "&locale=(language:en,country:US)"
    if kind in LINKEDIN_LISTED:
        path = f"/adTargetingEntities?q=adTargetingFacet&queryVersion=QUERY_USES_URNS&facet={facet}{tail}"
        rows = [
            r
            for r in api.request("GET", path).get("elements") or []
            if all(word in str(r.get("name", "")).lower() for word in query.lower().split())
        ]
    elif not query:
        raise ValueError("Say what to search for.")
    else:
        path = (
            f"/adTargetingEntities?q=typeahead&queryVersion=QUERY_USES_URNS&facet={facet}"
            f"&query={quote(query, safe='')}{tail}"
        )
        rows = api.request("GET", path).get("elements") or []
    return [
        dict(kind=kind, remote_id=r["urn"], name=r["name"]) for r in rows if r.get("urn") and r.get("name")
    ]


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
            response = api.client.post(
                api.base + f"/adAccounts/{line.account}/adCampaigns",
                headers=api.headers,
                json=payload,
                follow_redirects=False,
            )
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
