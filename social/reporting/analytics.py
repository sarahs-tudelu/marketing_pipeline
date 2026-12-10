from collections import Counter, defaultdict, deque
from datetime import datetime, time, timedelta

from sqlalchemy import select

from ..adapters import adapter
from ..config import PLATFORM_NAMES, profiles
from ..db import now
from ..models import Engagement, Post, RequestRecord
from ..monitoring import alert


def flatten_insights(payload):
    result = {}
    for metric in payload.get("data", []):
        values = metric.get("values", [])
        result[metric["name"]] = values[-1]["value"] if values else metric.get("total_value", {}).get("value")
    return result


def fetch(db, settings, post, client=None):
    if post.dry_run:
        return {"simulated": True, "views": 0, "interactions": 0}
    a = adapter(settings, db, post, client)
    if not a.connected():
        raise ValueError("Account not connected")
    remote = post.remote_id
    if post.platform == "instagram":
        return flatten_insights(
            a.direct(
                "GET", f"{a.base}/{remote}/insights", params={"metric": "views,reach,total_interactions"}
            )
        )
    if post.platform == "facebook" and db.scalar(
        select(RequestRecord.id).where(RequestRecord.post_id == post.id, RequestRecord.step == "reel-start")
    ):
        # Reels are video objects; Meta documents these lifetime Reels metrics on video_insights.
        return flatten_insights(
            a.direct(
                "GET",
                f"{a.base}/{remote}/video_insights",
                params={
                    "metric": "fb_reels_total_plays,post_impressions_unique,"
                    "post_video_likes_by_reaction_type,post_video_social_actions"
                },
            )
        )
    if post.platform == "facebook":
        return flatten_insights(
            a.direct(
                "GET",
                f"{a.base}/{remote}/insights",
                params={"metric": "post_media_view,post_reactions_by_type_total"},
            )
        )
    if post.platform == "linkedin":
        key = "ugcPosts" if remote.startswith("urn:li:ugcPost:") else "shares"
        result = a.direct(
            "GET",
            f"{a.base}/organizationalEntityShareStatistics",
            params={"q": "organizationalEntity", "organizationalEntity": a.owner, key: f"List({remote})"},
        )
        rows = result.get("elements", [])
        return rows[0]["totalShareStatistics"] if rows else {"unavailable": True}
    if post.platform == "pinterest":
        return {"unavailable": True, "reason": "Pinterest metrics aren't collected yet"}
    if post.platform == "youtube":
        items = a.direct("GET", f"{a.base}/videos", params={"part": "statistics", "id": remote}).get("items") or []
        if not items:
            return {"unavailable": True, "reason": "The video is no longer on YouTube"}
        # Lifetime counts, sent as text. A channel that hides likes or comments leaves those out.
        counts = items[0].get("statistics") or {}
        return {
            name: int(counts[key])
            for name, key in (("views", "viewCount"), ("likeCount", "likeCount"), ("commentCount", "commentCount"))
            if str(counts.get(key, "")).isdigit()
        }
    if post.platform == "x":
        return a.direct("GET", f"{a.base}/tweets/{remote}", params={"tweet.fields": "public_metrics"})[
            "data"
        ]["public_metrics"]
    status = a.get_status(remote)["data"]
    ids = status.get("publicaly_available_post_id", [])
    if not ids:
        return {"unavailable": True, "reason": "No public TikTok video yet"}
    result = a.direct(
        "POST",
        f"{a.base}/video/query/",
        params={"fields": "id,view_count,like_count,comment_count,share_count"},
        json={"filters": {"video_ids": [str(id) for id in ids]}},
    )
    return {"videos": result["data"]["videos"]}


def collect(db, settings):
    at = now()
    recently_collected = (
        select(Engagement.id)
        .where(Engagement.post_id == Post.id, Engagement.fetched_at > at - timedelta(hours=24))
        .exists()
    )
    due = select(Post).where(
        Post.status == "published", Post.published_at >= at - timedelta(days=90), ~recently_collected
    )
    for post_id in db.scalars(due.with_only_columns(Post.id)).all():
        # The CLI and worker can both collect while a slow platform request is in flight.
        post = db.scalar(due.where(Post.id == post_id))
        if post is None:
            continue
        try:
            metrics = fetch(db, settings, post)
            db.add(Engagement(post_id=post.id, metrics=metrics, simulated=post.dry_run))
        except Exception as exc:
            alert(
                db,
                "analytics_failure",
                f"{post.platform}: insights unavailable for {post.id} ({type(exc).__name__}); check insights permissions",
                f"insights:{post.id}:{now().date()}",
            )
        db.commit()


def published_with_metrics():
    """One row per published post, including posts that have never been measured."""
    latest_id = (
        select(Engagement.id)
        .where(Engagement.post_id == Post.id)
        .order_by(Engagement.fetched_at.desc(), Engagement.id.desc())
        .limit(1)
        .correlate(Post)
        .scalar_subquery()
    )
    return (
        select(Post, Engagement)
        .outerjoin(Engagement, Engagement.id == latest_id)
        .where(Post.status == "published")
    )


def report(db, settings):
    rows = []
    measured = Counter()
    recent_rates = defaultdict(lambda: deque(maxlen=10))
    query = (
        published_with_metrics()
        .with_only_columns(
            Post.id, Post.platform, Post.caption, Post.dry_run, Engagement.metrics, Engagement.simulated
        )
        .order_by(Post.published_at)
    )
    for row in db.execute(query.execution_options(yield_per=500)):
        rows.append(
            {
                "post_id": row.id,
                "platform": row.platform,
                "caption": row.caption,
                "simulated": row.dry_run,
                "metrics": row.metrics,
            }
        )
        if row.metrics is not None and not row.simulated and not row.metrics.get("unavailable"):
            measured[row.platform] += 1
            rate = engagement_rate(row.metrics)
            if rate is not None:
                recent_rates[row.platform].append(rate)
    recommendations = []
    for platform, profile in profiles(settings).items():
        rates = list(recent_rates[platform])
        if len(rates) < 10:
            suggestion = (
                "Keep current cadence; fewer than 10 live posts have comparable views and engagement."
            )
        else:
            recent = sum(rates[-5:]) / 5
            previous = sum(rates[-10:-5]) / 5
            if previous > 0 and recent < previous * 0.75:
                suggestion = "Engagement per view fell over 25% across the latest five measured posts. Consider one fewer promotional slot per week and compare content quality before changing frequency."
            elif previous > 0 and recent > previous * 1.25:
                suggestion = "Engagement per view rose over 25% across the latest five measured posts. Keep the cap and test a different allowed posting time."
            else:
                suggestion = "Engagement per view is broadly stable. Keep the current cadence and test content mix within the existing cap."
        recommendations.append(
            {
                "platform": platform,
                "measured_posts": measured[platform],
                "hard_cap": profile.hard_cap,
                "suggestion": suggestion,
                "automatically_applied": False,
            }
        )
    return {"posts": rows, "recommendations": recommendations}


PERIODS = (7, 30, 90)
DEFAULT_PERIOD = 30
# Fixed chart order; each platform keeps its colour across the app (studio.css, "Charts").
PLATFORM_ORDER = ("facebook", "instagram", "linkedin", "x", "tiktok", "pinterest", "youtube")
PLATFORM_LABELS = PLATFORM_NAMES


def dashboard(db, days=DEFAULT_PERIOD):
    """Views, interactions and cadence for posts published in the period ending today (UTC).

    Each post counts its latest collected metrics on the day it was published. Simulated posts are
    left out of the figures and counted separately.
    """
    days = days if days in PERIODS else DEFAULT_PERIOD
    today = now().date()
    start = today - timedelta(days=days - 1)
    prev_start = start - timedelta(days=days)
    rows = db.execute(
        published_with_metrics()
        .where(Post.published_at >= datetime.combine(prev_start, time.min))
        .order_by(Post.published_at.desc())
    ).all()
    current, previous, simulated = [], [], 0
    for post, engagement in rows:
        metrics = engagement.metrics if engagement else None
        measured = bool(metrics) and not metrics.get("unavailable") and not metrics.get("simulated")
        views, interactions = reach(metrics) if measured else (None, None)
        row = {
            "post": post,
            "day": post.published_at.date(),
            "measured": measured,
            "views": views,
            "interactions": interactions,
            "rate": interactions / views if measured and views else None,
            "fetched_at": engagement.fetched_at if engagement else None,
            "metrics": metrics,
            "note": (metrics or {}).get("reason", "Not available from the platform")
            if metrics and metrics.get("unavailable")
            else "",
        }
        if row["day"] < start:
            if not post.dry_run:
                previous.append(row)
        elif post.dry_run:
            simulated += 1
        else:
            current.append(row)

    def totals(group):
        measured = [r for r in group if r["measured"]]
        views = sum(r["views"] for r in measured)
        interactions = sum(r["interactions"] for r in measured)
        return {
            "posts": len(group),
            "measured": len(measured),
            "views": views,
            "interactions": interactions,
            "rate": interactions / views if views else None,
        }

    now_totals, before = totals(current), totals(previous)
    span = [start + timedelta(days=i) for i in range(days)]
    by_day = defaultdict(list)
    for r in current:
        by_day[r["day"]].append(r)
    platforms = [p for p in PLATFORM_ORDER if any(r["post"].platform == p for r in current)]
    platforms += sorted({r["post"].platform for r in current} - set(PLATFORM_ORDER))

    def change(key):
        # Compare only with a period that had posts of its own.
        if not before["posts"] or now_totals[key] is None or not before[key]:
            return None
        return (now_totals[key] - before[key]) / before[key]

    def daily(key):
        return [sum(r[key] for r in by_day[d] if r["measured"]) for d in span]

    labels = [d.isoformat() for d in span]
    kpis = [
        {"key": "posts", "label": "Posts published", "value": now_totals["posts"], "format": "count",
         "change": change("posts"), "better": None, "spark": [len(by_day[d]) for d in span]},
        {"key": "views", "label": "Views", "value": now_totals["views"], "format": "count",
         "change": change("views"), "better": "up", "spark": daily("views")},
        {"key": "interactions", "label": "Interactions", "value": now_totals["interactions"], "format": "count",
         "change": change("interactions"), "better": "up", "spark": daily("interactions")},
        {"key": "rate", "label": "Engagement rate", "value": now_totals["rate"], "format": "percent",
         "change": change("rate"), "better": "up",
         "spark": [(i / v if v else None) for i, v in zip(daily("interactions"), daily("views"))]},
    ]

    def stacked(key):
        return {
            "kind": "columns",
            "format": "count",
            "stacked": True,
            "labels": labels,
            "series": [
                {
                    "key": p,
                    "name": PLATFORM_LABELS.get(p, p.title()),
                    "values": [
                        sum((1 if key == "posts" else r[key] or 0) for r in by_day[d] if r["post"].platform == p and (key == "posts" or r["measured"]))
                        for d in span
                    ],
                }
                for p in platforms
            ],
        }

    by_platform = []
    for p in platforms:
        group = totals([r for r in current if r["post"].platform == p])
        by_platform.append(group | {"platform": p, "name": PLATFORM_LABELS.get(p, p.title())})
    top_rate = max((b["rate"] or 0 for b in by_platform), default=0)
    for b in by_platform:
        b["rate_share"] = (b["rate"] or 0) / top_rate if top_rate else 0
    return {
        "days": days,
        "periods": PERIODS,
        "start": start,
        "end": today,
        "simulated": simulated,
        "totals": now_totals,
        "kpis": kpis,
        "views_chart": stacked("views"),
        "posts_chart": stacked("posts"),
        "by_platform": by_platform,
        "posts": current,
    }


def engagement_rate(metrics):
    views, actions = reach(metrics)
    return actions / views if views else None


def reach(metrics):
    """(views, interactions) from one platform's metrics; (0, 0) when it reports neither."""
    if "videos" in metrics:
        rows = metrics["videos"]
        views = sum(m.get("view_count", 0) for m in rows)
        actions = sum(sum(m.get(k, 0) for k in ("like_count", "comment_count", "share_count")) for m in rows)
    else:
        views = next(
            (
                metrics[k]
                for k in ("views", "impressionCount", "impression_count", "post_media_view")
                if isinstance(metrics.get(k), (int, float))
            ),
            0,
        )
        actions = metrics.get("total_interactions")
        if actions is None:
            actions = sum(
                metrics.get(k, 0)
                for k in (
                    "likeCount",
                    "commentCount",
                    "shareCount",
                    "clickCount",
                    "like_count",
                    "reply_count",
                    "retweet_count",
                    "quote_count",
                )
            )
            actions += sum(metrics.get("post_reactions_by_type_total", {}).values())
    return views or 0, actions or 0
