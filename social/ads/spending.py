"""Download the optimizer's recorded daily ad spend, in USD."""

import csv
import io
from decimal import Decimal

from sqlalchemy import select

from ..models import MediaCampaign
from .models import AdDay, AdLine, PlatformAd, PlatformAdDay


def _cell(value):
    # Campaign names and provider identifiers can be entered by an operator.
    if isinstance(value, str) and (
        value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n"))
    ):
        return "'" + value
    return value


def spending_csv(factory, start, end):
    """Yield recorded line-days in batches with the DB session scoped to the download."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow((
        "Date (UTC)", "Studio campaigns", "Network", "Platform", "Budget pool", "Advertising line ID",
        "Provider reporting ID", "Spend (USD)", "Impressions", "Clicks", "Website clicks", "Platform conversions",
    ))
    yield "\ufeff" + buffer.getvalue()
    query = (
        select(AdDay.day, AdLine.campaign_ids, AdLine.network, AdLine.platform, AdLine.pool, AdLine.id,
               AdLine.report_id, AdDay.spend, AdDay.impressions, AdDay.clicks, AdDay.website_clicks,
               AdDay.conversions)
        .select_from(AdDay)
        .join(AdLine, AdLine.id == AdDay.line_id)
        .where(AdDay.day.between(start, end))
        .order_by(AdDay.day, AdLine.platform, AdLine.id)
        .execution_options(yield_per=500)
    )
    with factory() as db:
        names = dict(db.execute(select(MediaCampaign.id, MediaCampaign.name)).all())
        for batch in db.execute(query).partitions():
            buffer.seek(0)
            buffer.truncate()
            for (day, campaigns, network, platform, pool, line, provider_id, spend, impressions, clicks, website,
                 conversions) in batch:
                label = "; ".join(names.get(c, "Unknown campaign") for c in campaigns) or "All Studio campaigns"
                writer.writerow((day, _cell(label), _cell(network), _cell(platform), _cell(pool), _cell(line),
                                 _cell(provider_id), f"{Decimal(spend) / 100:.2f}", impressions, clicks,
                                 _count(website), conversions))
            yield buffer.getvalue()


def _count(value):
    return "" if value is None else value


def ad_results_csv(factory, start, end):
    """Yield each ad's reported days across the connected ad accounts, with the Studio post it promotes."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow((
        "Date (UTC)", "Network", "Platform", "Ad account", "Ad set or campaign ID", "Ad set or campaign name",
        "Advertising line ID", "Provider ad ID", "Ad name", "Status", "Studio ad ID", "Studio post ID",
        "Spend (USD)", "Impressions", "Clicks", "Website clicks", "Platform conversions", "Interactions", "Reactions",
        "Comments",
        "Shares", "Saves", "Video views",
    ))
    yield "\ufeff" + buffer.getvalue()
    query = (
        select(PlatformAdDay.day, PlatformAd.network, PlatformAd.platform, PlatformAd.account, PlatformAd.group_id,
               PlatformAd.group_name, PlatformAd.line_id, PlatformAd.remote_id, PlatformAd.name, PlatformAd.status,
               PlatformAd.creative_id, PlatformAd.post_id, PlatformAdDay.spend, PlatformAdDay.impressions,
               PlatformAdDay.clicks, PlatformAdDay.website_clicks, PlatformAdDay.conversions,
               PlatformAdDay.engagements, PlatformAdDay.reactions,
               PlatformAdDay.comments, PlatformAdDay.shares, PlatformAdDay.saves, PlatformAdDay.video_views)
        .select_from(PlatformAdDay)
        .join(PlatformAd, PlatformAd.id == PlatformAdDay.ad_id)
        .where(PlatformAdDay.day.between(start, end))
        .order_by(PlatformAdDay.day, PlatformAd.network, PlatformAd.account, PlatformAd.remote_id)
        .execution_options(yield_per=500)
    )
    with factory() as db:
        for batch in db.execute(query).partitions():
            buffer.seek(0)
            buffer.truncate()
            for (day, network, platform, account, group_id, group_name, line, remote_id, name, status, creative_id,
                 post_id, spend, impressions, clicks, website, conversions, *counts) in batch:
                writer.writerow((day, network, _cell(platform), _cell(account), _cell(group_id), _cell(group_name),
                                 line or "", _cell(remote_id), _cell(name), _cell(status), creative_id or "",
                                 post_id or "", f"{Decimal(spend) / 100:.2f}", impressions, clicks, _count(website),
                                 conversions, *(_count(v) for v in counts)))
            yield buffer.getvalue()
