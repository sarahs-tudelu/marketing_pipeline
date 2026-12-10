"""A general ad report for any dates: how many ads ran, what was spent in total and on each platform, and
how well the ads did.

It reads the same figures as the Ads Optimizer's own pages and shows them the same way, as charts and
tables, in plain words for anyone to read, print or save as a PDF. Spend, impressions, clicks and leads come
from the registered advertising lines, as on the Overview and Ad campaigns. The ads and each ad's results
come from every ad in the connected ad accounts, as on Promotions. Website clicks measure how well an ad
does; clicks of every kind are context.
"""

from datetime import date, timedelta

from .reporting import ad_results, insights

PERIODS = {
    "7": "Last 7 days",
    "28": "Last 28 days",
    "90": "Last 90 days",
    "month": "This month",
    "last_month": "Last month",
}
DEFAULT_PERIOD = "28"
LONGEST = 366  # days in one report
SHOWN = 10  # ads in each list
CHARTS = ("spend", "website_clicks", "cost_per_website_click")


def period_of(query, today):
    """The report's first and last day, and the preset they came from ("" for chosen dates).

    The page address gives a preset as `days`, or a `start` and `end`. A report ends by yesterday, the
    last complete day. Anything unreadable means the last 28 days.
    """
    query = query or {}
    yesterday = today - timedelta(days=1)
    try:
        start, end = date.fromisoformat(str(query.get("start", ""))), date.fromisoformat(str(query.get("end", "")))
    except ValueError:
        start = end = None
    if start and end:
        end = min(end, yesterday)
        if start <= end and (end - start).days < LONGEST:
            return start, end, ""
    choice = str(query.get("days", ""))
    if choice == "month" and today.day > 1:
        return today.replace(day=1), yesterday, "month"
    if choice in {"month", "last_month"}:  # On the 1st, this month has no complete day yet.
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last, "last_month"
    choice = choice if choice in PERIODS else DEFAULT_PERIOD
    return yesterday - timedelta(days=int(choice) - 1), yesterday, choice


def build(db, state, today, start, end, choice=""):
    """Everything the report shows for the days from `start` to `end`."""
    ins = insights.overview(db, state, today, metric=insights.DEFAULT_METRIC, start=start, end=end, charts=CHARTS)
    found = ad_results.report(db, state, today, None, show_all=True, span=(start, end))
    ads = [{"row": r, "content": g} for g in found["content"] for r in g["ads"]]
    per_ad = {p["network"]: p for p in found["platforms"]}
    platforms = []
    for n in ins["networks"]:
        p = per_ad.get(n["network"])
        platforms.append(n | {
            "ads": sum(a["row"]["delivered"] for a in ads if a["row"]["network"] == n["network"]),
            "running": p["running"] if p else 0,
            "per_ad": bool(p and p["reported"]),
        })
    clicked = [p for p in platforms if p["website_clicks"]]
    # Each ad runs on one platform, so its website clicks are counted one way. Platforms count them a
    # little differently, which the page says beside the lists.
    measured = [a for a in ads if a["row"]["delivered"] and a["row"]["website_clicks"] is not None]
    top = sorted((a for a in measured if a["row"]["website_clicks"]),
                 key=lambda a: (-a["row"]["website_clicks"], -a["row"]["spend"]))
    idle = sorted((a for a in measured if not a["row"]["website_clicks"] and a["row"]["spend"]),
                  key=lambda a: -a["row"]["spend"])
    return {
        "start": start,
        "end": end,
        "days": (end - start).days + 1,
        "choice": choice,
        "periods": PERIODS,
        "generated": today,
        "insights": ins,
        "platforms": platforms,
        "top_platform": max(clicked, key=lambda p: p["website_clicks"]) if clicked else None,
        "by_website": sorted((p for p in platforms if p["website_clicks"] is not None),
                             key=lambda p: (-p["website_clicks"], -p["spend"])),
        "unreported": [p["label"] for p in platforms if p["website_clicks"] is None],
        "spend_top": max((p["spend"] for p in platforms), default=0),
        "website_top": max((p["website_clicks"] or 0 for p in platforms), default=0),
        "ads": {
            "delivered": sum(a["row"]["delivered"] for a in ads),
            "running": found["totals"]["running"],
            "content": len({a["content"]["key"] for a in ads if a["row"]["delivered"]}),
            "studio": sum(a["row"]["delivered"] and not a["row"]["untracked"] for a in ads),
        },
        "top_ads": top[:SHOWN],
        "idle_ads": idle[:SHOWN],
        "idle_count": len(idle),
        "health": found["health"],
        "crm_through": state.crm_through,
    }
