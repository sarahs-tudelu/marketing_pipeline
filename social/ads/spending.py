"""Download the optimizer's recorded daily ad spend, in USD."""

import csv
import io
from decimal import Decimal

from sqlalchemy import select

from ..models import MediaCampaign
from .models import AdDay, AdLine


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
        "Date (UTC)", "Studio campaign", "Network", "Platform", "Budget pool", "Advertising line ID",
        "Provider reporting ID", "Spend (USD)", "Impressions", "Clicks", "Platform conversions",
    ))
    yield "\ufeff" + buffer.getvalue()
    query = (
        select(AdDay.day, MediaCampaign.name, AdLine.network, AdLine.platform, AdLine.pool, AdLine.id,
               AdLine.report_id, AdDay.spend, AdDay.impressions, AdDay.clicks, AdDay.conversions)
        .select_from(AdDay)
        .join(AdLine, AdLine.id == AdDay.line_id)
        .join(MediaCampaign, MediaCampaign.id == AdLine.campaign_id)
        .where(AdDay.day.between(start, end))
        .order_by(AdDay.day, MediaCampaign.name, AdLine.platform, AdLine.id)
        .execution_options(yield_per=500)
    )
    with factory() as db:
        for batch in db.execute(query).partitions():
            buffer.seek(0)
            buffer.truncate()
            for day, name, network, platform, pool, line, provider_id, spend, impressions, clicks, conversions in batch:
                writer.writerow((day, _cell(name), _cell(network), _cell(platform), _cell(pool), _cell(line),
                                 _cell(provider_id), f"{Decimal(spend) / 100:.2f}", impressions, clicks, conversions))
            yield buffer.getvalue()
