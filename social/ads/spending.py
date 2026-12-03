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
        "Date (UTC)", "Studio campaigns", "Network", "Platform", "Budget pool", "Advertising line ID",
        "Provider reporting ID", "Spend (USD)", "Impressions", "Clicks", "Platform conversions",
    ))
    yield "\ufeff" + buffer.getvalue()
    query = (
        select(AdDay.day, AdLine.campaign_ids, AdLine.network, AdLine.platform, AdLine.pool, AdLine.id,
               AdLine.report_id, AdDay.spend, AdDay.impressions, AdDay.clicks, AdDay.conversions)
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
            for day, campaigns, network, platform, pool, line, provider_id, spend, impressions, clicks, conversions in batch:
                label = "; ".join(names.get(c, "Unknown campaign") for c in campaigns) or "All Studio campaigns"
                writer.writerow((day, _cell(label), _cell(network), _cell(platform), _cell(pool), _cell(line),
                                 _cell(provider_id), f"{Decimal(spend) / 100:.2f}", impressions, clicks, conversions))
            yield buffer.getvalue()
