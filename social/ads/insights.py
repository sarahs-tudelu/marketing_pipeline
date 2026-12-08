"""Time series, headline figures and setup status for the Ads overview.

Money stays in USD cents. Each chart is a JSON spec that `static/charts.js` draws; the page also
prints every value as a table, so nothing depends on the script.
"""

from calendar import monthrange
from collections import defaultdict
from datetime import timedelta

from sqlalchemy import func, select

from ..models import Account
from .audiences import label, place
from .models import AdAuthorization, AdDay, AdLead, AdLine
from .platforms import PAID_ONLY

PERIODS = (7, 28, 90)
DEFAULT_PERIOD = 28
NETWORK_LABELS = {
    "meta": "Meta (Facebook + Instagram)",
    "linkedin": "LinkedIn",
    "x": "X",
    "tiktok": "TikTok",
    "pinterest": "Pinterest",
    **{n: label for n, label in PAID_ONLY.items() if n != "youtube"},
    "google": "Google Ads (including YouTube)",
}
NETWORKS = tuple(NETWORK_LABELS)
# Short names for labels at the end of each platform's line.
SHORT_LABELS = {"meta": "Meta", "google": "Google", "microsoft": "Microsoft", "chatgpt": "ChatGPT"}
ROLLING_DAYS = 7
# The Overview's platform chart: key -> (label, value format, 7-day rolling ratio).
PERFORMANCE_METRICS = {
    "spend": ("Spend", "money", False),
    "impressions": ("Impressions", "count", False),
    "clicks": ("Clicks", "count", False),
    "website_clicks": ("Website clicks", "count", False),
    "ctr": ("Click-through rate", "percent", True),
    "cost_per_website_click": ("Cost per website click", "money", True),
    "conversions": ("Platform conversions", "count", False),
    "leads": ("Qualified leads", "count", False),
    "cpl": ("Cost per qualified lead", "money", True),
}


def period(value):
    """The selected period in days, or the default for anything else."""
    try:
        days = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PERIOD
    return days if days in PERIODS else DEFAULT_PERIOD


def _days(start, end):
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _change(current, previous):
    if current is None or previous in (None, 0):
        return None
    return (current - previous) / previous


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def overview(db, state, today, days=DEFAULT_PERIOD, metric="spend"):
    """Spend, qualified leads, cost per lead, each platform's daily results and month pacing for the period."""
    end = today - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    prev_start = start - timedelta(days=days)
    month_start = today.replace(day=1)
    month_days = monthrange(today.year, today.month)[1]
    first = min(prev_start, start - timedelta(days=ROLLING_DAYS - 1), month_start)

    # day -> network -> [spend, impressions, clicks, conversions, website clicks]; website clicks stay None
    # where no line reported them. Core and test spend are kept apart for month pacing.
    daily = defaultdict(lambda: defaultdict(lambda: [0, 0, 0, 0, None]))
    budgeted = defaultdict(int)
    events = defaultdict(int)
    for day, network, pool, spend, impressions, clicks, conversions, website in db.execute(
        select(
            AdDay.day,
            AdLine.network,
            AdLine.pool,
            func.sum(AdDay.spend),
            func.sum(AdDay.impressions),
            func.sum(AdDay.clicks),
            func.sum(AdDay.conversions),
            func.sum(AdDay.website_clicks),
        )
        .join(AdLine, AdLine.id == AdDay.line_id)
        .where(AdDay.day.between(first, end))
        .group_by(AdDay.day, AdLine.network, AdLine.pool)
    ):
        row = daily[day][network]
        row[0] += spend or 0
        row[1] += impressions or 0
        row[2] += clicks or 0
        row[3] += conversions or 0
        if website is not None:
            row[4] = (row[4] or 0) + website
        if pool == "event":
            events[day] += spend or 0
        else:
            budgeted[day] += spend or 0
    leads = defaultdict(lambda: defaultdict(int))
    for day, network, count in db.execute(
        select(AdLead.day, AdLine.network, func.count())
        .join(AdLine, AdLine.id == AdLead.line_id)
        .where(AdLead.qualified.is_(True), AdLead.day.between(first, end))
        .group_by(AdLead.day, AdLine.network)
    ):
        leads[day][network] += count

    def total(day, index):
        return sum(v[index] or 0 for v in daily[day].values())

    def website_total(span):
        known = [v[4] for d in span for v in daily[d].values() if v[4] is not None]
        return sum(known) if known else None

    def lead_total(day):
        return sum(leads[day].values())

    def window(span):
        spend = sum(total(d, 0) for d in span)
        impressions = sum(total(d, 1) for d in span)
        clicks = sum(total(d, 2) for d in span)
        count = sum(lead_total(d) for d in span)
        website = website_total(span)
        return {
            "spend": spend,
            "impressions": impressions,
            "clicks": clicks,
            "website_clicks": website,
            "leads": count,
            "cpl": _ratio(spend, count),
            "ctr": _ratio(clicks, impressions),
            "cost_per_website_click": _ratio(spend, website) if website is not None else None,
        }

    current_days = _days(start, end)
    current, previous = window(current_days), window(_days(prev_start, start - timedelta(days=1)))
    # Compare with the previous period only when reporting covers all of it; a half-empty
    # earlier period would make every figure look like growth.
    history_start = db.scalar(select(func.min(AdDay.day)))
    comparable = history_start is not None and history_start <= prev_start
    networks_used = [n for n in NETWORKS if any(n in daily[d] or n in leads[d] for d in current_days)]
    networks_used += sorted({n for d in current_days for n in daily[d] if n not in NETWORKS})
    labels = [d.isoformat() for d in current_days]

    def rolling_cpl(day):
        span = _days(day - timedelta(days=ROLLING_DAYS - 1), day)
        return _ratio(sum(total(d, 0) for d in span), sum(lead_total(d) for d in span))

    rolling = [rolling_cpl(d) for d in current_days]
    # Leads touched in the last lag days may still reach a qualified stage, so those days read low.
    maturing_from = today - timedelta(days=state.lag_days)
    band_index = next((i for i, d in enumerate(current_days) if d >= maturing_from), None)
    band = {"from": band_index, "label": "Leads still qualifying"} if band_index is not None else None

    kpis = [
        {
            "key": "spend",
            "label": "Ad spend",
            "value": current["spend"],
            "format": "money",
            "change": _change(current["spend"], previous["spend"]) if comparable else None,
            "better": None,
            "spark": [total(d, 0) for d in current_days],
        },
        {
            "key": "leads",
            "label": "Qualified leads",
            "value": current["leads"],
            "format": "count",
            "change": _change(current["leads"], previous["leads"]) if comparable else None,
            "better": "up",
            "spark": [lead_total(d) for d in current_days],
        },
        {
            "key": "cpl",
            "label": "Cost per qualified lead",
            "value": current["cpl"],
            "format": "money",
            "change": _change(current["cpl"], previous["cpl"]) if comparable else None,
            "better": "down",
            "spark": rolling,
        },
        {
            "key": "ctr",
            "label": "Click-through rate",
            "value": current["ctr"],
            "format": "percent",
            "change": _change(current["ctr"], previous["ctr"]) if comparable else None,
            "better": "up",
            "spark": [_ratio(total(d, 2), total(d, 1)) for d in current_days],
        },
        {
            "key": "website_clicks",
            "label": "Website clicks",
            "value": current["website_clicks"],
            "format": "count",
            "change": _change(current["website_clicks"], previous["website_clicks"]) if comparable else None,
            "better": "up",
            "spark": [website_total([d]) for d in current_days],
        },
    ]
    metric = metric if metric in PERFORMANCE_METRICS else "spend"
    label, fmt, rolled = PERFORMANCE_METRICS[metric]

    def network_value(n, span):
        """One platform's figure over the days given: a day, or the rolling week ending on it."""
        rows = [daily[d][n] for d in span if n in daily[d]]
        count = sum(leads[d][n] for d in span)
        if metric == "leads":
            return count
        if not rows:
            return None  # No line on this platform reported the day.
        spend, impressions, clicks, conversions = (sum(r[i] for r in rows) for i in range(4))
        known = [r[4] for r in rows if r[4] is not None]
        website = sum(known) if known else None
        return {
            "spend": spend, "impressions": impressions, "clicks": clicks, "conversions": conversions,
            "website_clicks": website, "ctr": _ratio(clicks, impressions), "cpl": _ratio(spend, count),
            "cost_per_website_click": _ratio(spend, website) if website is not None else None,
        }[metric]

    def week(day):
        return _days(day - timedelta(days=ROLLING_DAYS - 1), day) if rolled else [day]

    performance_chart = {
        "kind": "lines",
        "format": fmt,
        "labels": labels,
        "end_labels": True,
        "series": [
            {"key": n, "name": NETWORK_LABELS.get(n, n.title()), "short": SHORT_LABELS.get(n, NETWORK_LABELS.get(n, n)),
             "values": [network_value(n, week(d)) for d in current_days]}
            for n in networks_used
        ],
        "refs": [{"label": "Target", "value": state.target_cpa_cents}] if metric == "cpl" and state.target_cpa_cents else [],
        "band": band if metric in {"leads", "cpl"} else None,
    }
    by_network = []
    for n in networks_used:
        spend = sum(daily[d][n][0] for d in current_days if n in daily[d])
        impressions = sum(daily[d][n][1] for d in current_days if n in daily[d])
        clicks = sum(daily[d][n][2] for d in current_days if n in daily[d])
        known = [daily[d][n][4] for d in current_days if n in daily[d] and daily[d][n][4] is not None]
        website = sum(known) if known else None
        count = sum(leads[d][n] for d in current_days)
        by_network.append(
            {
                "network": n,
                "label": NETWORK_LABELS.get(n, n.title()),
                "spend": spend,
                "leads": count,
                "cpl": _ratio(spend, count),
                "ctr": _ratio(clicks, impressions),
                "website_clicks": website,
                "cost_per_website_click": _ratio(spend, website) if website is not None else None,
                "spend_share": _ratio(spend, current["spend"]),
                "lead_share": _ratio(count, current["leads"]),
            }
        )
    return {
        "days": days,
        "periods": PERIODS,
        "start": start,
        "end": end,
        "has_spend": current["spend"] > 0 or previous["spend"] > 0,
        "current": current,
        "previous": previous,
        "kpis": kpis,
        "performance_chart": performance_chart,
        "metric": metric,
        "metric_label": label,
        "metric_rolling": rolled,
        "metrics": [(key, name) for key, (name, *_) in PERFORMANCE_METRICS.items()],
        "networks": by_network,
        "pacing": pacing(state, today, month_start, month_days, budgeted, events),
    }


def _results(spend, impressions, clicks, conversions, crm_leads, leads, total_spend):
    """Delivery and conversion figures for one advertising line, or for several added together."""
    return {
        "spend": spend,
        "impressions": impressions,
        "clicks": clicks,
        "conversions": conversions,
        "crm_leads": crm_leads,
        "leads": leads,
        "ctr": _ratio(clicks, impressions),
        "cpc": _ratio(spend, clicks),
        "cpm": _ratio(spend * 1000, impressions),
        "cost_per_conversion": _ratio(spend, conversions),
        "cpl": _ratio(spend, leads),
        "spend_share": _ratio(spend, total_spend),
    }


def _availability(state, lines, today, start, end):
    """How far platform reporting and CRM leads reach, so the page can say which figures are still to come."""
    current = [line for line in lines if line.deleted_at is None and line.active]
    return {
        "behind": [line for line in current if not line.through or line.through < end],
        "crm_through": state.crm_through,
        "crm_complete": bool(state.crm_through and state.crm_through >= end),
        # Leads touched from this day on may still reach a qualified stage in the CRM.
        "maturing_from": max(today - timedelta(days=state.lag_days), start),
        "maturing": today - timedelta(days=state.lag_days) <= end,
    }


def campaigns(db, state, today, days=DEFAULT_PERIOD):
    """Spend, delivery and conversions for each advertising line over the period ending yesterday.

    Each line is one ad set, campaign or line item on its platform. A line deleted from Studio stays
    listed while it has results in the period, so the totals match the overview.
    """
    end = today - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    delivery = {
        line_id: (spend or 0, impressions or 0, clicks or 0, conversions or 0)
        for line_id, spend, impressions, clicks, conversions in db.execute(
            select(
                AdDay.line_id,
                func.sum(AdDay.spend),
                func.sum(AdDay.impressions),
                func.sum(AdDay.clicks),
                func.sum(AdDay.conversions),
            )
            .where(AdDay.day.between(start, end))
            .group_by(AdDay.line_id)
        )
    }
    leads = defaultdict(lambda: [0, 0])  # line -> [CRM leads, qualified leads]
    for line_id, qualified, count in db.execute(
        select(AdLead.line_id, AdLead.qualified, func.count())
        .where(AdLead.line_id.is_not(None), AdLead.day.between(start, end))
        .group_by(AdLead.line_id, AdLead.qualified)
    ):
        leads[line_id][0] += count
        leads[line_id][1] += count if qualified else 0
    shown = {line.id: line for line in db.scalars(select(AdLine).where(AdLine.deleted_at.is_(None)))}
    history = (delivery.keys() | leads.keys()) - shown.keys()
    if history:
        shown.update((line.id, line) for line in db.scalars(select(AdLine).where(AdLine.id.in_(history))))
    total_spend = sum(row[0] for row in delivery.values())
    rows = []
    for line in shown.values():
        row = _results(*delivery.get(line.id, (0, 0, 0, 0)), *leads.get(line.id, (0, 0)), total_spend)
        rows.append(row | {"line": line, "reported": line.id in delivery})
    rows.sort(key=lambda r: (not r["reported"], -r["spend"], r["line"].platform, r["line"].report_id))
    totals = _results(*(sum(r[k] for r in rows) for k in ("spend", "impressions", "clicks", "conversions", "crm_leads", "leads")),
                      total_spend)
    return {
        "days": days,
        "periods": PERIODS,
        "start": start,
        "end": end,
        "rows": rows,
        "totals": totals,
        "targeting": by_targeting(rows, total_spend),
        "data": _availability(state, list(shown.values()), today, start, end),
    }


def by_targeting(rows, total_spend):
    """The lines' results added together by the audience they target and by location, largest spend first."""
    fields = {
        "audience": lambda line: (line.audience, label(line.audience)),
        "location": lambda line: (place(line.location), line.location or "No location set"),
    }
    found = {}
    for field, describe in fields.items():
        groups = {}
        for row in rows:
            key, name = describe(row["line"])
            groups.setdefault(key, {"key": key, "name": name, "rows": []})["rows"].append(row)
        found[field] = sorted(
            (
                _results(*(sum(r[k] for r in g["rows"]) for k in
                           ("spend", "impressions", "clicks", "conversions", "crm_leads", "leads")), total_spend)
                | {"key": g["key"], "name": g["name"], "lines": len(g["rows"])}
                for g in groups.values()
            ),
            key=lambda g: (-g["spend"], g["name"]),
        )
    return found


def campaign(db, state, line, today, days=DEFAULT_PERIOD):
    """One advertising line's daily spend and conversions, with headline figures against the previous period."""
    end = today - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    prev_start = start - timedelta(days=days)
    daily = {
        day: (spend, impressions, clicks, conversions)
        for day, spend, impressions, clicks, conversions in db.execute(
            select(AdDay.day, AdDay.spend, AdDay.impressions, AdDay.clicks, AdDay.conversions)
            .where(AdDay.line_id == line.id, AdDay.day.between(prev_start, end))
        )
    }
    crm = defaultdict(lambda: [0, 0])  # day -> [CRM leads, qualified leads]
    for day, qualified, count in db.execute(
        select(AdLead.day, AdLead.qualified, func.count())
        .where(AdLead.line_id == line.id, AdLead.day.between(prev_start, end))
        .group_by(AdLead.day, AdLead.qualified)
    ):
        crm[day][0] += count
        crm[day][1] += count if qualified else 0

    def value(day, index):
        return daily[day][index] if day in daily else 0

    def window(span):
        return _results(*(sum(value(d, i) for d in span) for i in range(4)),
                        sum(crm[d][0] for d in span if d in crm), sum(crm[d][1] for d in span if d in crm), None)

    current_days = _days(start, end)
    current, previous = window(current_days), window(_days(prev_start, start - timedelta(days=1)))
    first = db.scalar(select(func.min(AdDay.day)).where(AdDay.line_id == line.id))
    comparable = first is not None and first <= prev_start
    labels = [d.isoformat() for d in current_days]
    maturing_from = today - timedelta(days=state.lag_days)
    band_index = next((i for i, d in enumerate(current_days) if d >= maturing_from), None)
    band = {"from": band_index, "label": "Leads still qualifying"} if band_index is not None else None

    def kpi(key, label, fmt, better, spark):
        return {
            "key": key,
            "label": label,
            "value": current[key],
            "format": fmt,
            "change": _change(current[key], previous[key]) if comparable else None,
            "better": better,
            "spark": spark,
        }

    kpis = [
        kpi("spend", "Spend", "money", None, [value(d, 0) for d in current_days]),
        kpi("conversions", "Platform conversions", "count", "up", [value(d, 3) for d in current_days]),
        kpi("leads", "Qualified leads", "count", "up", [crm[d][1] if d in crm else 0 for d in current_days]),
        kpi("cpl", "Cost per qualified lead", "money", "down", None),
    ]
    spend_chart = {
        "kind": "columns",
        "format": "money",
        "labels": labels,
        "series": [{"key": line.network, "name": "Spend", "values": [value(d, 0) for d in current_days]}],
        "refs": [{"label": "Daily budget now", "value": line.daily_cents}]
        if line.daily_cents and line.deleted_at is None else [],
    }

    def running(count, known):
        # Daily conversions are mostly 0 or 1 for one line, so the chart adds them up; a day not yet
        # reported is left blank rather than drawn as no change.
        total, values = 0, []
        for d in current_days:
            total += count(d)
            values.append(total if known(d) else None)
        return values

    def crm_known(day):
        return bool(state.crm_through and day <= state.crm_through)

    conversions_chart = {
        "kind": "lines",
        "format": "count",
        "labels": labels,
        "series": [
            {"key": line.network, "name": "Platform conversions", "values": running(lambda d: value(d, 3), daily.__contains__)},
            {"key": "plan", "name": "CRM leads", "values": running(lambda d: crm[d][0] if d in crm else 0, crm_known)},
            {"key": "accent", "name": "Qualified leads", "values": running(lambda d: crm[d][1] if d in crm else 0, crm_known)},
        ],
        "band": band,
    }
    return {
        "line": line,
        "current": current,
        "previous": previous,
        "kpis": kpis,
        "spend_chart": spend_chart,
        "conversions_chart": conversions_chart,
        "first_day": first,
    }


def pacing(state, today, month_start, month_days, budgeted, events):
    """Month-to-date core and testing spend against the even plan, with a straight-line projection."""
    month = [month_start + timedelta(days=i) for i in range(month_days)]
    yesterday = today - timedelta(days=1)
    actual, running = [], 0
    for day in month:
        if day > yesterday:
            actual.append(None)
            continue
        running += budgeted.get(day, 0)
        actual.append(running)
    elapsed = sum(1 for d in month if d <= yesterday)
    recent = [budgeted.get(yesterday - timedelta(days=i), 0) for i in range(ROLLING_DAYS)]
    run_rate = sum(recent) / ROLLING_DAYS
    projection = [None] * month_days
    if elapsed < month_days:
        start = max(elapsed - 1, 0)
        base = actual[elapsed - 1] if elapsed else 0
        for i in range(start, month_days):
            projection[i] = round(base + run_rate * (i - start + (0 if elapsed else 1)))
    projected = projection[-1] if projection[-1] is not None else running
    plan = [round(state.monthly_cents * (i + 1) / month_days) for i in range(month_days)]
    planned_to_date = plan[elapsed - 1] if elapsed else 0
    event_spent = sum(v for d, v in events.items() if month_start <= d <= yesterday)
    chart = {
        "kind": "lines",
        "format": "money",
        "labels": [d.isoformat() for d in month],
        "series": [
            {"key": "plan", "name": "Even plan", "values": plan},
            {"key": "accent", "name": "Spent", "values": actual, "area": True},
            {"key": "accent", "name": "Projected at the last 7 days' rate", "values": projection, "dashed": True},
        ],
        "refs": [{"label": "Monthly budget", "value": state.monthly_cents}] if state.monthly_cents else [],
    }
    return {
        "spent": running,
        "budget": state.monthly_cents,
        "used": _ratio(running, state.monthly_cents),
        "planned_to_date": planned_to_date,
        "vs_plan": _ratio(running, planned_to_date),
        "projected": projected,
        "projected_share": _ratio(projected, state.monthly_cents),
        "run_rate": run_rate,
        "remaining": max(state.monthly_cents - running, 0),
        "days_left": month_days - elapsed,
        "event_spent": event_spent,
        "event_budget": state.event_cents,
        "chart": chart,
    }


def credentials_ready(db, settings, network):
    """Whether the server has the advertising credential this network's reporting needs."""
    if network == "chatgpt":
        return bool(settings.openai_ads_api_key.get_secret_value())
    if network in {"google", "microsoft", "reddit"}:
        from ..connections import ready

        key = network + "_ads"
        return bool(ready(settings, key) and db.get(AdAuthorization, key)
                    and (network != "microsoft" or settings.microsoft_ads_developer_token.get_secret_value()))
    if network == "meta":
        return bool(settings.paid_meta_token())
    if network == "x":
        return all(
            getattr(settings, "ads_x_" + k).get_secret_value()
            for k in ("consumer_key", "consumer_secret", "access_token", "token_secret")
        )
    if network == "linkedin":
        return bool(settings.ads_linkedin_token.get_secret_value() or db.get(AdAuthorization, "linkedin_ads"))
    if network == "tiktok":
        return bool(settings.ads_tiktok_token.get_secret_value())
    if network == "pinterest":
        account = db.get(Account, "pinterest")
        return bool(settings.ads_pinterest_token.get_secret_value() or (account and account.credentials))
    return False


def setup(db, settings, state, lines, today):
    """Go-live steps in order, each with its current state and where to fix it.

    `state` is one of done, todo, optional or later (the last step waits until the earlier ones look right).
    """
    yesterday = today - timedelta(days=1)
    active = [line for line in lines if line.active]
    core = [line for line in active if line.pool == "core"]
    networks = sorted({line.network for line in active})
    missing = [NETWORK_LABELS.get(n, n) for n in networks if not credentials_ready(db, settings, n)]
    behind = [line for line in active if not line.through or line.through < yesterday]
    rollout_ready = state.started and today >= state.started + timedelta(days=14)
    steps = [
        {
            "title": "Set the monthly budget",
            "done": state.monthly_cents > 0,
            "detail": "Enter the monthly core and testing budget, the event budget and the approval threshold.",
            "link": "/admin/ads?tab=monthly#ads-edit-budget",
            "action": "Open budget controls",
        },
        {
            "title": "Register your advertising lines",
            "done": bool(core),
            "detail": f"{len(core)} core line{'s' if len(core) != 1 else ''} registered. Add each existing ad set, campaign or line item with its current daily budget."
            if core
            else "Add each existing ad set, campaign or line item with its current daily budget.",
            "link": "/admin/ads?tab=lines#ads-register",
            "action": "Register a line",
        },
        {
            "title": "Connect ad accounts on the server",
            "done": bool(networks) and not missing,
            "detail": ("Missing credentials for " + ", ".join(missing) + ". Add them to the server's secrets, then restart.")
            if missing
            else "Each registered network has its advertising credential."
            if networks
            else "Register a line first; each network then needs its advertising credential (see the Ads optimizer setup guide).",
            "link": "/admin/ads?tab=connections#ads-connections",
            "action": "Review connections",
        },
        {
            "title": "Turn on daily reporting",
            "done": settings.ads_enabled and bool(active) and not behind,
            "detail": "Set ADS_ENABLED=true on the server. The worker pulls spend daily at 07:15 UTC, or choose Refresh provider metrics."
            if not settings.ads_enabled
            else f"{len(behind)} line{'s are' if len(behind) != 1 else ' is'} not synced through {yesterday}. Choose Refresh provider metrics."
            if behind
            else f"Every line is synced through {yesterday}.",
            "link": "/admin/ads?tab=lines#ads-lines",
            "action": "Refresh metrics",
        },
        {
            "title": "Import qualified leads from the CRM",
            "done": bool(state.crm_through and state.crm_through >= yesterday),
            "detail": f"CRM coverage is through {state.crm_through}."
            if state.crm_through and state.crm_through >= yesterday
            else f"CRM coverage is through {state.crm_through}; it needs to reach {yesterday}. Import again, or set ADS_CRM_FEED_URL for automatic daily imports."
            if state.crm_through
            else "Choose the CRM stages Sales counts as qualified. Set ADS_CRM_FEED_URL for automatic daily imports.",
            "link": "/admin/ads?tab=connections#crm-leads",
            "action": "Import leads",
        },
        {
            "title": "Set a cost-per-lead target",
            "done": bool(state.target_cpa_cents),
            "optional": True,
            "detail": "Under Budget controls, enter what Sales will pay for a qualified lead. Without it, lines are only compared with each other.",
            "link": "/admin/ads?tab=monthly#ads-edit-budget",
            "action": "Set a target",
        },
        {
            "title": "Turn on the Claude weekly review",
            "done": settings.ads_agent_enabled and settings.ai_mode == "live",
            "optional": True,
            "detail": "Set ADS_AGENT_ENABLED=true with AI_MODE=live. Without it, the planner summarizes the week and selects nothing automatically.",
            "link": "/admin/ads?tab=budgets#ads-review",
            "action": "Weekly review",
        },
        {
            "title": "Allow budget changes",
            "done": settings.ads_writes_enabled and state.mode != "recommend",
            "later": not rollout_ready,
            "detail": (
                f"Recommendations started {state.started}; rollout can advance from {state.started + timedelta(days=14)}."
                if state.started and not rollout_ready
                else "Needs 14 days of weekly recommendations first."
                if not state.started
                else "Set ADS_WRITES_ENABLED=true, then choose Decreases allowed, and later Managed, under Budget controls."
            ),
            "link": "/admin/ads?tab=monthly#ads-edit-budget",
            "action": "Rollout settings",
        },
    ]
    for step in steps:
        step["state"] = (
            "done" if step["done"] else "later" if step.get("later") else "optional" if step.get("optional") else "todo"
        )
    required = [s for s in steps if not s.get("optional")]
    return {
        "steps": steps,
        "done": sum(1 for s in required if s["done"]),
        "required": len(required),
        "complete": all(s["done"] for s in required),
    }
