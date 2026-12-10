"""Every ad in the connected ad accounts, matched to the Studio post it promotes and grouped by that content.

Studio makes one post per platform from one idea, so the same content runs as several ads. The report
groups ads under the content they share: the Studio batch the posts came from, the Studio post, or for
an ad made in an ads manager, the platform post it promotes. Each ad keeps its own platform's results,
because platforms count engagement differently and their totals don't add up to anything meaningful.
"""

import hashlib
import json
from collections import defaultdict
from datetime import date, timedelta
from typing import Annotated
from urllib.parse import parse_qsl, urlsplit

from pydantic import Field
from sqlalchemy import case, delete, func, or_, select

from social.db import now, uid
from social.facts import headline
from social.models import Asset, MediaJob, Post, PostAvailability

from ..data import Input, Money, locked_policy, policy
from ..models import AdAccountSync, AdCreative, AdDay, AdLead, AdLine, PlatformAd, PlatformAdDay
from .insights import NETWORK_LABELS, PERIODS, _ratio, website_rates

Count = Annotated[int, Field(ge=0)] | None
INTERACTIONS = ("reactions", "comments", "shares", "saves", "video_views")
METRICS = ("spend", "impressions", "clicks", "conversions", "website_clicks", "engagements", *INTERACTIONS)
# Spend and impressions on the days that reported website clicks, for the cost and rate of a website click.
WEBSITE_BASIS = ("website_spend", "website_impressions")
CURRENT = {"active", "review"}
# The Studio platforms whose published posts a network's ads can promote.
POST_PLATFORMS = {"meta": ("facebook", "instagram"), "linkedin": ("linkedin",), "x": ("x",), "tiktok": ("tiktok",),
                  "pinterest": ("pinterest",)}
NETWORK_ORDER = {network: i for i, network in enumerate(NETWORK_LABELS)}
CONTENT_SHOWN = 25
LISTED = ("name", "group_id", "group_name", "text", "preview_url", "post_ref", "post_url", "platform")


class AdDayInput(Input):
    remote_id: str = Field(min_length=1, max_length=200)
    name: str = Field("", max_length=300)
    url: str = Field("", max_length=4000)
    group_id: str = Field("", max_length=200)
    group_name: str = Field("", max_length=300)
    day: date
    spend: Money
    impressions: int = Field(ge=0)
    clicks: int = Field(ge=0)
    conversions: float = Field(ge=0)
    website_clicks: Count = None
    engagements: Count = None
    reactions: Count = None
    comments: Count = None
    shares: Count = None
    saves: Count = None
    video_views: Count = None


def _native(value):
    # LinkedIn names creatives and campaigns by URN in some responses and by number in others.
    value = str(value or "")
    return value.rsplit(":", 1)[-1] if value.startswith("urn:") else value


def accounts(db):
    """Each ad account with a current registered line, and its lines: the accounts whose ads are read."""
    from .ad_reports import supported

    found = defaultdict(list)
    for line in db.scalars(select(AdLine).where(AdLine.deleted_at.is_(None))
                           .order_by(AdLine.active.desc(), AdLine.platform, AdLine.id)):
        if supported(line.network):
            found[(line.network, line.account)].append(line)
    return dict(found)


def match(creatives, remote_id, name="", url=""):
    """The Studio ad behind a platform ad: by provider ID, the Studio ID in its name, or its tracking link."""
    for row in creatives:
        if row.remote_id and _native(row.remote_id) == _native(remote_id):
            return row
    for row in creatives:
        if row.id in (name or ""):
            return row  # Studio names the ads it creates with the creative ID.
    tagged = dict(parse_qsl(urlsplit(url).query)).get("utm_content") if url else None
    return next((row for row in creatives if row.id == tagged), None)


def _studio_posts(db, network, refs):
    """Studio's published posts that an ad promotes, by the platform's post ID."""
    refs = {str(r) for r in refs if r}
    platforms = POST_PLATFORMS.get(network, ())
    if not refs or not platforms:
        return {}
    found = dict(db.execute(select(Post.remote_id, Post.id).where(
        Post.platform.in_(platforms), Post.remote_id.in_(refs), Post.ad_only.is_(False), Post.status != "deleted"
    )).all())
    if "tiktok" in platforms:
        # TikTok publishes asynchronously, so the public video ID arrives with the availability check.
        for post_id, public in db.execute(select(PostAvailability.post_id, PostAvailability.public_ids)
                                          .join(Post, Post.id == PostAvailability.post_id)
                                          .where(Post.platform == "tiktok", Post.status != "deleted")):
            found.update({str(ref): post_id for ref in public or [] if str(ref) in refs})
    return found


def attach(db, network, account, ads, hints):
    """Place each ad in its registered line and match it to its Studio ad and the Studio post it promotes.

    `hints` holds what a read learned that isn't stored: each ad's links and the platform posts it promotes.
    """
    lines = db.scalars(select(AdLine).where(AdLine.network == network, AdLine.account == account)).all()
    current = {_native(line.report_id): line for line in lines if line.deleted_at is None}
    creatives = db.scalars(select(AdCreative).where(AdCreative.line_id.in_([line.id for line in lines]))
                           .order_by(AdCreative.id)).all() if lines else []
    by_id = {c.id: c for c in creatives}
    posts = _studio_posts(db, network, {ref for hint in hints.values() for ref in hint["refs"]})
    for ad in ads:
        hint = hints.get(ad.remote_id, {"refs": [], "urls": []})
        if ad.group_id:
            line = current.get(_native(ad.group_id))
            ad.line_id = line.id if line else None
            if line and network != "meta":
                ad.platform = line.platform  # A Meta ad set can deliver to Facebook and Instagram.
        if ad.creative_id is None:
            found = next((c for url in hint["urls"] or [""] if (c := match(creatives, ad.remote_id, ad.name, url))),
                         None)
            ad.creative_id = found.id if found else None
        creative = by_id.get(ad.creative_id)
        if creative:
            ad.post_id = creative.post_id
        else:
            ad.post_id = next((posts[ref] for ref in hint["refs"] if ref in posts), ad.post_id)


def replace_ads(db, network, account, start, end, rows):
    """Replace a complete window of an account's per-ad results. Ads absent from it had no delivery."""
    values = [AdDayInput.model_validate(row) for row in rows]
    if len({(v.remote_id, v.day) for v in values}) != len(values) or any(not start <= v.day <= end for v in values):
        raise ValueError("Incomplete or ambiguous ad-level reporting window.")
    ads = {ad.remote_id: ad for ad in db.scalars(select(PlatformAd).where(PlatformAd.network == network,
                                                                         PlatformAd.account == account))}
    if ads:
        db.execute(delete(PlatformAdDay).where(PlatformAdDay.ad_id.in_([a.id for a in ads.values()]),
                                               PlatformAdDay.day.between(start, end)))
    hints, touched = {}, {}
    for v in values:
        ad = ads.get(v.remote_id)
        if ad is None:
            ad = ads[v.remote_id] = PlatformAd(id=uid(), network=network, account=account, remote_id=v.remote_id,
                                               **dict.fromkeys((*LISTED, "status", "state"), ""))
            db.add(ad)
        ad.name = v.name or ad.name
        ad.group_id, ad.group_name = v.group_id or ad.group_id, v.group_name or ad.group_name
        touched[ad.remote_id] = ad
        hint = hints.setdefault(v.remote_id, {"refs": [], "urls": []})
        if v.url and v.url not in hint["urls"]:
            hint["urls"].append(v.url)
        db.merge(PlatformAdDay(ad_id=ad.id, **v.model_dump(exclude={"remote_id", "name", "url", "group_id", "group_name"})))
    db.flush()
    attach(db, network, account, list(touched.values()), hints)


def apply_inventory(db, network, account, listing, seen_at):
    """Record the account's current ads. An ad no longer listed has stopped running."""
    ads = {ad.remote_id: ad for ad in db.scalars(select(PlatformAd).where(PlatformAd.network == network,
                                                                         PlatformAd.account == account))}
    hints = {}
    for item in listing:
        ad = ads.get(item["remote_id"])
        if ad is None:
            ad = ads[item["remote_id"]] = PlatformAd(id=uid(), network=network, account=account,
                                                     remote_id=item["remote_id"],
                                                     **dict.fromkeys((*LISTED, "status", "state"), ""))
            db.add(ad)
        for key in LISTED:
            if item.get(key):
                setattr(ad, key, item[key])
        ad.status, ad.state, ad.seen_at = item["status"], item["state"], seen_at
        hints[ad.remote_id] = {"refs": item["post_refs"], "urls": [item["url"]] if item["url"] else []}
    for ad in ads.values():
        if ad.remote_id not in hints and ad.state != "off":
            ad.state, ad.status = "off", ""
    db.flush()
    attach(db, network, account, [ads[key] for key in hints], hints)


def describe(network, exc):
    """A failure in words the page can show. Provider error messages here never carry credentials."""
    if isinstance(exc, ValueError) and str(exc):
        return str(exc)[:300]
    return f"{NETWORK_LABELS.get(network, network)} returned an unexpected answer ({type(exc).__name__})."


def sync_account(db, settings, lines, client, today):
    """Restate the last seven days of every ad in the account, fill missed days, and list its current ads."""
    from ..providers import AdsAPI
    from . import ad_reports

    network, account = lines[0].network, lines[0].account
    end = today - timedelta(days=1)
    earliest = min(today.replace(day=1), today - timedelta(days=28 + policy(db).lag_days))
    sync = db.get(AdAccountSync, (network, account))
    start = max(earliest, sync.through - timedelta(days=6)) if sync and sync.through else earliest
    started = now()
    windows = []
    try:
        api = AdsAPI(db, settings, lines[0], client)
        while start <= end:
            last = min(end, start + timedelta(days=6))
            windows.append((start, last, ad_reports.results(api, start, last)))
            start = last + timedelta(days=1)
    except Exception as exc:
        db.rollback()
        _record(db, network, account, started, error=describe(network, exc))
        db.commit()
        raise
    listing, list_error = None, ""
    try:
        listing = ad_reports.inventory(api)
    except Exception as exc:
        list_error = describe(network, exc)
    locked_policy(db)
    for first, last, rows in windows:
        replace_ads(db, network, account, first, last, rows)
    if listing is not None:
        apply_inventory(db, network, account, listing, started)
    _record(db, network, account, started, through=end, list_error=list_error, listed=listing is not None)
    db.commit()
    if list_error:
        raise ValueError("The list of current ads is unavailable: " + list_error)


def _record(db, network, account, started, *, error="", through=None, list_error="", listed=False):
    sync = db.get(AdAccountSync, (network, account))
    if sync is None:
        sync = AdAccountSync(network=network, account=account, error="", list_error="")
        db.add(sync)
    sync.attempted_at, sync.error = started, error
    if not error:
        sync.list_error = list_error
        sync.through = max(sync.through or through, through)
        if listed:
            sync.listed_at = started


def content_keys(db, posts):
    """Use the shared Studio idea, or identify unbatched cross-posts by their campaign and ordered media."""
    sources = {p.id: ((p.style_tags or {}).get("source_post_id") if p.ad_only else None) or p.id for p in posts}
    if not sources:
        return {}, {}
    original_ids = set(sources.values())
    campaigns = select(Post.campaign).where(Post.id.in_(original_ids))
    originals = db.execute(select(Post.id, Post.campaign, Post.product, Post.asset_ids, Post.ad_only).where(
        or_(Post.id.in_(original_ids), (Post.ad_only.is_(False) & Post.campaign.in_(campaigns)
                                       & (Post.published_at.is_not(None) | (Post.status == "published"))))
    )).all()
    # A single-source lookup must resolve to the same group as a report containing all siblings.
    # An unbatched copy can share the media of one member of a multi-platform Studio batch.
    links = {}
    def root(key):
        while key in links:
            key = links[key]
        return key

    def link(left, right):
        left, right = root(left), root(right)
        if left != right:
            links[max(left, right)] = min(left, right)

    # Regenerating a visual creates a new batch. Follow the explicit replacement
    # links through unpublished versions to the original, shared idea batch.
    jobs = select(MediaJob.post_id, MediaJob.platform, MediaJob.batch_key,
                  MediaJob.brief[("replaces", "post_id")].as_string().label("parent"))
    family = jobs.where(MediaJob.post_id.in_([p.id for p in originals])).cte(recursive=True)
    family = family.union(jobs.join(family, MediaJob.post_id == family.c.parent))
    for post_id, platform, batch, parent in db.execute(select(family)):
        if parent:
            link("post:" + post_id, "post:" + parent)
        if batch and batch.endswith(":" + platform):
            link("post:" + post_id, "batch:" + batch.rsplit(":", 1)[0])
    assets = {}
    needed = {key for p in originals if not p.ad_only for key in p.asset_ids}
    while needed:
        parents = set()
        for key, checksum, parent, source_ids in db.execute(select(
                Asset.id, Asset.checksum, Asset.tags[("rendition", "original_asset_id")].as_string(),
                Asset.tags["source_asset_ids"]).where(Asset.id.in_(needed))):
            # A platform fit or disclosure copy represents its source. An edit assembled
            # from several shots, a logo or a soundtrack has its own content identity.
            if source_ids != [parent]:
                parent = None
            assets[key] = (checksum, parent)
            if parent:
                parents.add(parent)
        needed = parents - assets.keys()
    for p in originals:
        if p.ad_only:
            continue  # A standalone ad can reuse reference media for a different offer.
        media = []
        for key in p.asset_ids:
            seen = set()
            while key in assets and key not in seen:
                seen.add(key)
                checksum, parent = assets[key]
                if not parent:
                    media.append(checksum)
                    break
                key = parent
        if media and len(media) == len(p.asset_ids):
            identity = json.dumps([p.campaign.strip().casefold(), p.product, media], ensure_ascii=False)
            link("post:" + p.id, "media:" + hashlib.sha256(identity.encode()).hexdigest())
    return {key: root("post:" + source) for key, source in sources.items()}, sources


def _sum(rows, key):
    known = [r[key] for r in rows if r[key] is not None]
    return sum(known) if known else None


def _interactions(values):
    if values["engagements"] is not None:
        return values["engagements"]
    known = [values[k] for k in INTERACTIONS if k != "video_views" and values[k] is not None]
    return sum(known) if known else None


def _rates(f):
    return website_rates(f) | {
        "ctr": _ratio(f["clicks"], f["impressions"]),
        "cpc": _ratio(f["spend"], f["clicks"]),
        "cpm": _ratio(f["spend"] * 1000, f["impressions"]),
        "cost_per_conversion": _ratio(f["spend"], f["conversions"]),
        "cpl": _ratio(f["spend"], f["leads"]),
        "engagement_rate": _ratio(f["interactions"], f["impressions"]) if f["interactions"] is not None else None,
    }


def _figures(rows):
    """One platform's ads added together. Never mix platforms: each counts engagement its own way."""
    figures = {key: _sum(rows, key) for key in (*METRICS, *WEBSITE_BASIS, "interactions")}
    for key in ("spend", "impressions", "clicks", "conversions", *WEBSITE_BASIS):
        figures[key] = figures[key] or 0
    figures["crm_leads"] = sum(r["crm_leads"] for r in rows)
    figures["leads"] = sum(r["leads"] for r in rows)
    return figures | _rates(figures)


def _title(post=None, text="", name="", remote_id=""):
    if post is not None:
        text = headline(post.parts or []) or post.caption or ""
    text = " ".join((text or "").split()) or name or (f"Ad {remote_id}" if remote_id else "Untitled ad")
    return text if len(text) <= 100 else text[:99].rstrip() + "…"


def _studio_preview(db, *posts):
    """The first image or video of the Studio content, served through the post that carries it."""
    for post in posts:
        if post and post.asset_ids and post.status != "deleted":
            asset = db.get(Asset, post.asset_ids[0])
            if asset and asset.media.get("mime", "").startswith(("image/", "video/")):
                return {"url": f"/posts/{post.id}/media/{asset.id}", "video": asset.media["mime"].startswith("video/")}
    return None


def report(db, state, today, days, *, network="", status="", source="", show_all=False, span=None):
    """Ads running now or that delivered in the period, grouped by the content they show.

    The period is the `days` ending yesterday, or the (first, last) days of `span`.
    """
    from .ad_reports import supported

    if span:
        start, end = span
        days = (end - start).days + 1
    else:
        end = today - timedelta(days=1)
        start = end - timedelta(days=days - 1)
    connected = accounts(db)
    reported = PlatformAdDay.website_clicks.is_not(None)
    sums = {
        ad_id: dict(zip((*METRICS, *WEBSITE_BASIS), values, strict=True))
        for ad_id, *values in db.execute(
            select(PlatformAdDay.ad_id, *(func.sum(getattr(PlatformAdDay, k)) for k in METRICS),
                   func.sum(case((reported, PlatformAdDay.spend), else_=0)),
                   func.sum(case((reported, PlatformAdDay.impressions), else_=0)))
            .where(PlatformAdDay.day.between(start, end))
            .group_by(PlatformAdDay.ad_id)
        )
    }
    delivered = {key for key, v in sums.items() if v["spend"] or v["impressions"] or v["clicks"]}
    leads = defaultdict(lambda: [0, 0])  # creative -> [CRM leads, qualified leads]
    for creative_id, qualified, count in db.execute(
        select(AdLead.creative_id, AdLead.qualified, func.count())
        .where(AdLead.creative_id.is_not(None), AdLead.day.between(start, end))
        .group_by(AdLead.creative_id, AdLead.qualified)
    ):
        leads[creative_id][0] += count
        leads[creative_id][1] += count if qualified else 0
    running = set(db.scalars(select(AdCreative.id).join(AdLine).where(AdCreative.status == "active",
                                                                      AdLine.deleted_at.is_(None))))
    studio = running | set(leads)
    shown = []
    for ad in db.scalars(select(PlatformAd).where(or_(
            PlatformAd.id.in_(delivered), PlatformAd.state.in_(CURRENT), PlatformAd.creative_id.in_(studio)))):
        if ad.id in delivered or ad.creative_id in leads:
            shown.append(ad)
        elif (ad.network, ad.account) in connected and (
                ad.state in CURRENT or (ad.creative_id in running and ad.seen_at is None)):
            shown.append(ad)  # Running now, or a Studio ad the platform's ad list hasn't confirmed or ruled out.
    # Studio ads the platform hasn't reported: it reports whole campaigns, or hasn't been read yet.
    known = set(db.scalars(select(PlatformAd.creative_id).where(PlatformAd.creative_id.in_(studio))))
    creative_ids = {ad.creative_id for ad in shown if ad.creative_id} | (studio - known)
    creatives = {c.id: c for c in db.scalars(select(AdCreative).where(AdCreative.id.in_(creative_ids)))}
    line_ids = {ad.line_id for ad in shown if ad.line_id} | {c.line_id for c in creatives.values()}
    lines = {line.id: line for line in db.scalars(select(AdLine).where(AdLine.id.in_(line_ids)))}
    post_ids = {ad.post_id for ad in shown if ad.post_id} | {c.post_id for c in creatives.values()}
    posts = {p.id: p for p in db.scalars(select(Post).where(Post.id.in_(post_ids)))}
    keys, sources = content_keys(db, list(posts.values()))
    originals = {p.id: p for p in db.scalars(select(Post).where(Post.id.in_(set(sources.values()))))}

    empty = dict.fromkeys((*METRICS, *WEBSITE_BASIS))
    rows = [_row(ad, sums.get(ad.id, empty), creatives.get(ad.creative_id), posts.get(ad.post_id),
                 lines.get(ad.line_id), leads, supported) for ad in shown]
    rows += [_row(None, empty, c, posts.get(c.post_id), lines.get(c.line_id), leads, supported)
             for key, c in creatives.items() if key in studio - known]
    available = sorted({r["network"] for r in rows}, key=lambda n: NETWORK_ORDER.get(n, 99))
    if network:
        rows = [r for r in rows if r["network"] == network]
    if status == "running":
        rows = [r for r in rows if r["state"] in CURRENT]
    if source == "studio":
        rows = [r for r in rows if r["post"] is not None]
    elif source == "other":
        rows = [r for r in rows if r["post"] is None]

    groups = {}
    for r in rows:
        if r["post"] is not None:
            key = keys[r["post"].id]
        else:
            # Ads made in different ads managers that say the same thing show the same content.
            text = " ".join((r["ad"].text or "").split()).casefold()
            if len(text) >= 20:
                key = "text:" + hashlib.sha256(text.encode()).hexdigest()
            else:
                key = f"ref:{r['network']}:{r['ad'].post_ref}" if r["ad"].post_ref else f"ad:{r['ad'].id}"
        groups.setdefault(key, []).append(r)
    content = []
    for key, members in groups.items():
        members.sort(key=lambda r: (NETWORK_ORDER.get(r["network"], 99), r["platform"], -r["spend"], r["remote_id"]))
        post = next((r["post"] for r in members if r["post"] is not None), None)
        original = originals.get(sources.get(post.id)) if post else None
        first = members[0]["ad"]
        content.append({
            "key": key, "ads": members, "post": original or post, "studio": post is not None,
            "campaign": (original or post).campaign if post else "",
            "title": _title(original or post) if post else _title(None, first.text, first.name, first.remote_id),
            "text": "" if post else " ".join((first.text or "").split())[:400],
            "preview": _studio_preview(db, original, post) if post else next(
                ({"url": r["ad"].preview_url, "video": False} for r in members if r["ad"].preview_url), None),
            "post_url": (original or post).live_url if post else next(
                (r["ad"].post_url for r in members if r["ad"].post_url), ""),
            "networks": list(dict.fromkeys(r["network"] for r in members)),
            "running": sum(r["state"] in CURRENT for r in members),
            "unread": sum(r["reported"] and not r["state"] for r in members),
            # Ordering only: the page never shows content totals across platforms.
            "order": (-sum(r["spend"] for r in members), -sum(r["state"] in CURRENT for r in members)),
        })
    content.sort(key=lambda g: (*g["order"], g["title"]))
    by_network = defaultdict(list)
    for r in rows:
        by_network[r["network"]].append(r)
    platforms = [_figures(members) | {"network": n, "ads": len(members), "reported": any(r["reported"] for r in members),
                                       "running": sum(r["state"] in CURRENT for r in members),
                                       "unread": sum(r["reported"] and not r["state"] for r in members)}
                 for n, members in sorted(by_network.items(), key=lambda kv: NETWORK_ORDER.get(kv[0], 99))]
    spend, qualified = sum(r["spend"] for r in rows), sum(r["leads"] for r in rows)
    return {
        "days": days,
        "periods": PERIODS,
        "start": start,
        "end": end,
        "content": content if show_all else content[:CONTENT_SHOWN],
        "content_count": len(content),
        "platforms": platforms,
        "networks": available,
        "totals": {"spend": spend, "ads": len(rows), "running": sum(r["state"] in CURRENT for r in rows),
                   "content": len(content), "leads": qualified, "crm_leads": sum(r["crm_leads"] for r in rows),
                   "cpl": _ratio(spend, qualified)},
        "filters": {"platform": network, "status": status, "source": source, "all": show_all},
        "health": _health(db, connected, start, end),
    }


# The figures each piece of content can be compared on, one platform at a time:
# key -> (label, value format, which way is better). Website clicks measure how well an ad does, so the
# grid opens on them; clicks of every kind are context.
CONTENT_METRICS = {
    "website_clicks": ("Website clicks", "count", "up"),
    "website_click_rate": ("Website click rate", "percent", "up"),
    "cost_per_website_click": ("Cost per website click", "money", "down"),
    "spend": ("Spend", "money", None),
    "impressions": ("Impressions", "count", "up"),
    "clicks": ("Clicks (all kinds)", "count", "up"),
    "ctr": ("Click-through rate (all clicks)", "percent", "up"),
    "interactions": ("Interactions", "count", "up"),
    "engagement_rate": ("Interaction rate", "percent", "up"),
    "conversions": ("Platform conversions", "count", "up"),
    "leads": ("Qualified leads", "count", "up"),
    "cpl": ("Cost per qualified lead", "money", "down"),
}
# Columns follow the platform the ad runs on. "meta" holds Meta ads that may deliver to both apps.
PLATFORM_ORDER = ("facebook", "instagram", "meta", "linkedin", "x", "tiktok", "pinterest", "google", "youtube",
                  "reddit", "microsoft", "chatgpt")
LEAD_METRICS = {"leads", "cpl"}


def column_of(r):
    return r["platform"] or r["network"]


def content_matrix(content, metric="website_clicks", sort=""):
    """Each piece of content against each platform it ran on, for one metric.

    A cell adds up only that content's ads on that one platform, which count every figure the same way.
    Bars compare content within a platform's column, never across platforms.
    """
    metric = metric if metric in CONTENT_METRICS else "website_clicks"
    label, fmt, better = CONTENT_METRICS[metric]
    order = {key: i for i, key in enumerate(PLATFORM_ORDER)}
    keys = sorted({column_of(r) for g in content for r in g["ads"]}, key=lambda k: (order.get(k, 99), k))
    rows = []
    for g in content:
        by_column = defaultdict(list)
        for r in g["ads"]:
            by_column[column_of(r)].append(r)
        cells = {}
        for key, members in by_column.items():
            reported = [m for m in members if m["reported"]]
            figures = _figures(reported) if reported else None
            value = figures[metric] if figures else None
            if metric in LEAD_METRICS and all(m["untracked"] for m in members):
                value = None  # Ads made outside Studio don't carry its tracking link.
            cells[key] = {
                "ads": members, "figures": figures, "value": value,
                "delivered": any(m["delivered"] for m in members),
                "running": sum(m["state"] in CURRENT for m in members),
                "states": sorted({m["state"] for m in members}),
                "whole": not reported and any(m["whole"] for m in members),
                "untracked": all(m["untracked"] for m in members),
            }
        rows.append({"group": g, "cells": cells})
    columns = []
    for key in keys:
        known = [cell["value"] for row in rows
                 if (cell := row["cells"].get(key)) and cell["delivered"] and cell["value"] is not None]
        top = max(known, default=None)
        for row in rows:
            cell = row["cells"].get(key)
            if cell is not None:
                cell["share"] = (cell["value"] / top) if top and cell["value"] is not None else 0
        network = next(row["cells"][key]["ads"][0]["network"] for row in rows if key in row["cells"])
        columns.append({"key": key, "network": network, "colour": "google" if key == "youtube" else key,
                        "best": _best(rows, key, better)})
    if sort in keys:
        def rank(row):
            cell = row["cells"].get(sort)
            value = cell["value"] if cell and cell["delivered"] else None
            if value is None:
                return (1, 0)
            return (0, value if better == "down" else -value)
        rows.sort(key=rank)
    return {"metric": metric, "label": label, "format": fmt, "better": better, "columns": columns, "rows": rows,
            "sort": sort if sort in keys else "",
            "choices": [(key, name) for key, (name, *_) in CONTENT_METRICS.items()]}


def _best(rows, key, better):
    """The content that did best on this platform, when two or more delivered there and it's clear which."""
    if better is None:
        return None
    found = [(row["cells"][key]["value"], row["group"]["key"]) for row in rows
             if key in row["cells"] and row["cells"][key]["delivered"] and row["cells"][key]["value"] is not None]
    if len(found) < 2:
        return None
    found.sort(key=lambda item: item[0], reverse=better == "up")
    return found[0][1] if found[0][0] != found[1][0] else None


def _row(ad, values, creative, post, line, leads, supported):
    values = dict(values)
    for k in ("spend", "impressions", "clicks", "conversions", *WEBSITE_BASIS):
        values[k] = values[k] or 0
    tracked = creative is not None
    values |= {"interactions": _interactions(values),
               "crm_leads": leads[creative.id][0] if tracked else 0, "leads": leads[creative.id][1] if tracked else 0}
    network = ad.network if ad else line.network
    if post is not None and post.platform in POST_PLATFORMS.get(network, ()):
        platform = post.platform
    else:
        platform = (ad.platform if ad else "") or (line.platform if line and network != "meta" else "")
    state = ad.state if ad else {"active": "active", "created_paused": "paused"}.get(creative.status, "other")
    return values | _rates(values) | {
        "ad": ad, "creative": creative, "post": post, "line": line, "network": network, "platform": platform,
        "state": state, "status": ad.status if ad else "", "remote_id": ad.remote_id if ad else creative.remote_id,
        # Leads name the Studio ad in their tracking link, so an ad made elsewhere has none.
        "untracked": not tracked, "made": "studio" if tracked else ("ads manager" if post is None else "boost"),
        "reported": ad is not None, "whole": ad is None and not supported(network),
        "delivered": bool(values["spend"] or values["impressions"] or values["clicks"]),
    }


def _health(db, connected, start, end):
    """What was read and when, what failed, and how much of the period's line spend per-ad results explain."""
    from .ad_reports import supported

    syncs = {(s.network, s.account): s for s in db.scalars(select(AdAccountSync))}
    readings = []
    for (n, a), lines in sorted(connected.items(), key=lambda kv: (NETWORK_ORDER.get(kv[0][0], 99), kv[0][1])):
        sync = syncs.get((n, a))
        readings.append({"network": n, "account": a, "sync": sync, "lines": lines,
                         "behind": not sync or not sync.through or sync.through < end,
                         "failed": bool(sync and (sync.error or sync.list_error))})
    current = db.scalars(select(AdLine).where(AdLine.deleted_at.is_(None))).all()
    line_spend = dict(db.execute(select(AdDay.line_id, func.sum(AdDay.spend)).where(AdDay.day.between(start, end))
                                 .group_by(AdDay.line_id)).all())
    in_lines = dict(db.execute(select(PlatformAd.line_id, func.sum(PlatformAdDay.spend)).join(PlatformAdDay)
                               .where(PlatformAdDay.day.between(start, end), PlatformAd.line_id.is_not(None))
                               .group_by(PlatformAd.line_id)).all())
    readable = [line.id for line in current if supported(line.network)]
    return {
        "readings": readings,
        "behind": [r for r in readings if r["behind"]],
        "failed": [r for r in readings if r["failed"]],
        "whole": sorted({line.platform for line in current if not supported(line.network)}),
        "whole_spend": sum(line_spend.get(line.id, 0) for line in current if not supported(line.network)),
        "line_spend": sum(line_spend.get(key, 0) for key in readable),
        "ad_spend": sum(in_lines.get(key, 0) for key in readable),
        "outside_spend": db.scalar(select(func.sum(PlatformAdDay.spend)).join(PlatformAd).where(
            PlatformAdDay.day.between(start, end), PlatformAd.line_id.is_(None))) or 0,
    }
