"""Each ad's daily results, matched to the Studio post it promotes and grouped by that content.

Studio creates one post per platform from one idea, so the same content runs as several ads. The
report groups those ads under the content they share: the Studio batch the posts came from, or the
post itself when it has no batch.
"""

from collections import defaultdict
from datetime import date, timedelta
from typing import Annotated
from urllib.parse import parse_qsl, urlsplit

from pydantic import Field
from sqlalchemy import delete, func, select

from ..db import uid
from ..facts import headline
from ..models import Asset, MediaJob, Post
from .data import Input, Money, locked_policy, policy, reported_days
from .insights import PERIODS, _ratio
from .models import AdCreative, AdDay, AdItem, AdItemDay, AdItemSync, AdLead, AdLine

Count = Annotated[int, Field(ge=0)] | None
INTERACTIONS = ("reactions", "comments", "shares", "saves", "video_views")
METRICS = ("spend", "impressions", "clicks", "conversions", "engagements", *INTERACTIONS)
LIVE = {"active", "created_paused", "sending", "uncertain"}


class ItemDayInput(Input):
    remote_id: str = Field(min_length=1, max_length=200)
    name: str = Field("", max_length=300)
    url: str = Field("", max_length=4000)
    day: date
    spend: Money
    impressions: int = Field(ge=0)
    clicks: int = Field(ge=0)
    conversions: float = Field(ge=0)
    engagements: Count = None
    reactions: Count = None
    comments: Count = None
    shares: Count = None
    saves: Count = None
    video_views: Count = None


def _native(remote_id):
    # LinkedIn names creatives by URN in some responses and by number in others.
    return remote_id.rsplit(":", 1)[-1] if remote_id.startswith("urn:") else remote_id


def match(creatives, value):
    """The Studio ad behind a reported ad: by provider ID, the Studio ID in its name, or its tracking link."""
    for row in creatives:
        if row.remote_id and _native(row.remote_id) == _native(value.remote_id):
            return row.id
    for row in creatives:
        if row.id in value.name:
            return row.id  # Studio names the ads it creates with the creative ID.
    tagged = dict(parse_qsl(urlsplit(value.url).query)).get("utm_content") if value.url else None
    return next((row.id for row in creatives if row.id == tagged), None)


def replace_items(db, line, start, end, rows):
    """Replace a complete window of ad-level results for one line. Ads absent from the window had no delivery."""
    values = [ItemDayInput.model_validate(row) for row in rows]
    keys = {(v.remote_id, v.day) for v in values}
    if len(keys) != len(values) or any(not start <= v.day <= end for v in values):
        raise ValueError("Incomplete or ambiguous ad-level reporting window.")
    # Days kept under an earlier registration of the same platform object stay there.
    archived = set(db.scalars(reported_days(line, start, end).where(AdLine.deleted_at.is_not(None))))
    items = {item.remote_id: item for item in db.scalars(select(AdItem).where(AdItem.line_id == line.id))}
    if items:
        db.execute(delete(AdItemDay).where(AdItemDay.item_id.in_([i.id for i in items.values()]),
                                           AdItemDay.day.between(start, end), AdItemDay.day.not_in(archived)))
    creatives = db.scalars(select(AdCreative).where(AdCreative.line_id == line.id).order_by(AdCreative.id)).all()
    for v in values:
        if v.day in archived:
            continue
        item = items.get(v.remote_id)
        if item is None:
            item = items[v.remote_id] = AdItem(id=uid(), line_id=line.id, remote_id=v.remote_id)
            db.add(item)
        if v.name:
            item.name = v.name
        if item.creative_id is None:
            item.creative_id = match(creatives, v)
        db.merge(AdItemDay(item_id=item.id, **v.model_dump(exclude={"remote_id", "name", "url"})))
    sync = db.get(AdItemSync, line.id)
    if sync is None:
        sync = AdItemSync(line_id=line.id)
        db.add(sync)
    sync.through = max(sync.through or end, end)


def sync_items(db, settings, line, client, today):
    """Restate the last seven days of each ad's results and fill any days missed since the last run."""
    from .ad_reports import ad_report, supported
    from .providers import AdsAPI

    db.refresh(line)
    if line.deleted_at is not None or not supported(line):
        return
    end = today - timedelta(days=1)
    earliest = min(today.replace(day=1), today - timedelta(days=28 + policy(db).lag_days))
    sync = db.get(AdItemSync, line.id)
    start = max(earliest, sync.through - timedelta(days=6)) if sync and sync.through else earliest
    api = AdsAPI(db, settings, line, client)
    windows = []
    while start <= end:
        last = min(end, start + timedelta(days=6))
        windows.append((start, last, ad_report(api, start, last)))
        start = last + timedelta(days=1)
    locked_policy(db)
    db.refresh(line)
    if line.deleted_at is not None:
        db.rollback()
        return
    for start, last, rows in windows:
        replace_items(db, line, start, last, rows)
    db.commit()


def content_keys(db, posts):
    """The content each ad post promotes: its Studio batch across platforms, or its source post."""
    sources = {p.id: ((p.style_tags or {}).get("source_post_id") if p.ad_only else None) or p.id for p in posts}
    batches = {}
    for post_id, platform, batch in db.execute(
        select(MediaJob.post_id, MediaJob.platform, MediaJob.batch_key)
        .where(MediaJob.post_id.in_(set(sources.values())))
        .order_by(MediaJob.created_at)
    ):
        if batch and batch.endswith(":" + platform):
            batches[post_id] = "batch:" + batch.rsplit(":", 1)[0]
    return {key: batches.get(source, "post:" + source) for key, source in sources.items()}, sources


def _sum(rows, key):
    known = [r[key] for r in rows if r[key] is not None]
    return sum(known) if known else None


def _figures(rows, total_spend):
    figures = {key: _sum(rows, key) for key in (*METRICS, "interactions")}
    for key in ("spend", "impressions", "clicks", "conversions"):
        figures[key] = figures[key] or 0
    figures["crm_leads"] = sum(r["crm_leads"] for r in rows)
    figures["leads"] = sum(r["leads"] for r in rows)
    return figures | _rates(figures, total_spend)


def _rates(f, total_spend):
    return {
        "ctr": _ratio(f["clicks"], f["impressions"]),
        "cpc": _ratio(f["spend"], f["clicks"]),
        "cpm": _ratio(f["spend"] * 1000, f["impressions"]),
        "cost_per_conversion": _ratio(f["spend"], f["conversions"]),
        "cpl": _ratio(f["spend"], f["leads"]),
        "cost_per_crm_lead": _ratio(f["spend"], f["crm_leads"]),
        "engagement_rate": _ratio(f["interactions"] or 0, f["impressions"]) if f["interactions"] is not None else None,
        "spend_share": _ratio(f["spend"], total_spend),
    }


def _interactions(values):
    if values["engagements"] is not None:
        return values["engagements"]
    known = [values[k] for k in INTERACTIONS if k != "video_views" and values[k] is not None]
    return sum(known) if known else None


def report(db, state, today, days):
    """Ads that delivered, ran or brought leads in the period ending yesterday, grouped by Studio content."""
    end = today - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    sums = {
        item_id: dict(zip(METRICS, values, strict=True))
        for item_id, *values in db.execute(
            select(AdItemDay.item_id, *(func.sum(getattr(AdItemDay, k)) for k in METRICS))
            .where(AdItemDay.day.between(start, end))
            .group_by(AdItemDay.item_id)
        )
    }
    items = db.scalars(select(AdItem).where(AdItem.id.in_(sums.keys()))).all() if sums else []
    leads = defaultdict(lambda: [0, 0])  # creative -> [CRM leads, qualified leads]
    for creative_id, qualified, count in db.execute(
        select(AdLead.creative_id, AdLead.qualified, func.count())
        .where(AdLead.creative_id.is_not(None), AdLead.day.between(start, end))
        .group_by(AdLead.creative_id, AdLead.qualified)
    ):
        leads[creative_id][0] += count
        leads[creative_id][1] += count if qualified else 0
    live = select(AdCreative.id).join(AdLine).where(AdCreative.status == "active", AdLine.deleted_at.is_(None))
    creative_ids = {i.creative_id for i in items if i.creative_id} | set(leads) | set(db.scalars(live))
    creatives = {c.id: c for c in db.scalars(select(AdCreative).where(AdCreative.id.in_(creative_ids)))}
    line_ids = {i.line_id for i in items} | {c.line_id for c in creatives.values()}
    lines = {line.id: line for line in db.scalars(select(AdLine).where(AdLine.id.in_(line_ids)))}
    posts = {p.id: p for p in db.scalars(select(Post).where(Post.id.in_({c.post_id for c in creatives.values()})))}
    keys, sources = content_keys(db, list(posts.values()))
    source_posts = {p.id: p for p in db.scalars(select(Post).where(Post.id.in_(set(sources.values()))))}

    ads = {}  # One row per Studio ad, or per reported ad that Studio didn't create.
    for item in items:
        key = ("creative", item.creative_id) if item.creative_id in creatives else ("item", item.id)
        ads.setdefault(key, []).append(item)
    for creative_id in creatives:
        ads.setdefault(("creative", creative_id), [])
    total_spend = sum(v["spend"] for v in sums.values())
    rows = []
    for (kind, key), reported in ads.items():
        values = {k: _sum([sums[i.id] for i in reported], k) for k in METRICS}
        c = creatives.get(key) if kind == "creative" else None
        line = lines[c.line_id if c else reported[0].line_id]
        values |= {"interactions": _interactions(values), "crm_leads": leads[key][0] if c else 0,
                   "leads": leads[key][1] if c else 0}
        for k in ("spend", "impressions", "clicks", "conversions"):
            values[k] = values[k] or 0
        rows.append(values | _rates(values, total_spend) | {
            "creative": c, "post": posts.get(c.post_id) if c else None, "line": line, "items": reported,
            "remote_ids": [i.remote_id for i in reported] or ([c.remote_id] if c and c.remote_id else []),
            "name": next((i.name for i in reported if i.name), ""), "reported": bool(reported),
            "content": keys.get(c.post_id) if c else None,
            # Leads name the Studio ad in their tracking link, so an ad Studio didn't create has none.
            "untracked": c is None,
        })
    rows.sort(key=lambda r: (-r["spend"], -r["leads"], r["line"].platform, r["remote_ids"]))

    groups = {}
    for row in rows:
        if row["content"]:
            groups.setdefault(row["content"], []).append(row)
    content = []
    for key, members in groups.items():
        shown = [source_posts.get(sources[r["post"].id]) or r["post"] for r in members]
        lead = shown[0]
        content.append(_figures(members, total_spend) | {
            "key": key, "ads": members, "post": lead, "title": _title(lead), "campaign": lead.campaign,
            "posts": list({p.id: p for p in shown}.values()),
            "networks": list(dict.fromkeys(r["line"].network for r in members)),
            "preview": _preview(db, members, source_posts, sources),
        })
    content.sort(key=lambda g: (-g["spend"], -g["leads"], -(g["interactions"] or 0), g["title"]))
    others = [r for r in rows if not r["content"]]
    every = [r for g in content for r in g["ads"]] + others
    return {
        "days": days,
        "periods": PERIODS,
        "start": start,
        "end": end,
        "content": content,
        "others": others,
        "totals": _figures(every, total_spend),
        "coverage": _coverage(db, start, end),
    }


def _title(post):
    title = headline(post.parts or [])
    if title:
        return title
    text = " ".join((post.caption or "").split())
    return text if len(text) <= 90 else text[:89].rstrip() + "…"


def _preview(db, members, source_posts, sources):
    """The first image or video of the content, served through the post that carries it."""
    for row in members:
        for post in (source_posts.get(sources[row["post"].id]), row["post"]):
            if post and post.asset_ids and post.status != "deleted":
                asset = db.get(Asset, post.asset_ids[0])
                if asset and asset.media.get("mime", "").startswith(("image/", "video/")):
                    return {"url": f"/posts/{post.id}/media/{asset.id}", "video": asset.media["mime"].startswith("video/")}
    return None


def _coverage(db, start, end):
    """How much of the period's line spend the ad-level results explain, and which lines lag behind."""
    from .ad_reports import supported

    lines = db.scalars(select(AdLine).where(AdLine.deleted_at.is_(None), AdLine.active.is_(True))).all()
    syncs = {s.line_id: s.through for s in db.scalars(select(AdItemSync))}
    line_spend = dict(db.execute(select(AdDay.line_id, func.sum(AdDay.spend)).where(AdDay.day.between(start, end))
                                 .group_by(AdDay.line_id)).all())
    ad_spend = dict(db.execute(select(AdItem.line_id, func.sum(AdItemDay.spend)).join(AdItemDay)
                               .where(AdItemDay.day.between(start, end)).group_by(AdItem.line_id)).all())
    whole = [line for line in lines if not supported(line)]
    every = db.scalars(select(AdLine).where(AdLine.id.in_(line_spend.keys()))).all() if line_spend else []
    return {
        "behind": [line for line in lines if supported(line) and (syncs.get(line.id) or date.min) < end],
        "whole_lines": whole,
        "whole_spend": sum(line_spend.get(line.id, 0) for line in every if not supported(line)),
        "line_spend": sum(line_spend.values()),
        "ad_spend": sum(ad_spend.values()),
    }
