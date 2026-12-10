"""Cached convention discovery and the operator's reviewed flight plan."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from ..db import now
from ..models import ConventionFlight, ConventionSource
from . import convention_sources as calendars


def refresh(db, client):
    """Refresh each due source independently. A committed lease also covers overlapping web/worker scans."""
    scanned, failed = 0, []
    for source in calendars.SOURCES:
        at = now()
        row = db.get(ConventionSource, source.key)
        if not row:
            db.add(ConventionSource(id=source.key))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
        claim = db.execute(
            update(ConventionSource)
            .where(
                ConventionSource.id == source.key,
                or_(
                    ConventionSource.attempted_at.is_(None),
                    ConventionSource.attempted_at < at - timedelta(minutes=10),
                ),
                or_(
                    ConventionSource.checked_at.is_(None),
                    ConventionSource.error != "",
                    ConventionSource.checked_at < at - timedelta(hours=6),
                ),
            )
            .values(attempted_at=at)
        )
        db.commit()
        if not claim.rowcount:
            continue
        try:
            records = calendars.fetch(client, source)
            values = dict(listings=records, checked_at=at, error="")
            scanned += 1
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            reason = (
                str(exc) if isinstance(exc, ValueError) else f"Calendar unavailable ({type(exc).__name__})."
            )
            values = dict(error=reason[:200])
            failed.append(source.label)
        db.execute(
            update(ConventionSource)
            .where(
                ConventionSource.id == source.key,
                ConventionSource.attempted_at == at,
            )
            .values(**values)
        )
        db.commit()
    return scanned, failed


def listings(db):
    rows = {r.id: r for r in db.scalars(select(ConventionSource))}
    events = {}
    organizer_pages = {
        s.label.casefold(): s.url
        for s in calendars.SOURCES
        if s.parser in {"banner", "structured", "conference_venue"}
    }
    for source in calendars.SOURCES:  # The organizer's own show page precedes directory entries.
        row = rows.get(source.key)
        if row:
            for event in row.listings:
                if source.parser == "directory" and (
                    organizer := organizer_pages.get(event["name"].casefold())
                ):
                    # Keep directory-only dates discoverable without targeting last year's exhibition city.
                    event = event | {"city": "", "venue": "", "venue_confirmation_url": organizer}
                events.setdefault(event["id"], event)
    return events, rows


def reviewable(db, key, digest):
    events, sources = listings(db)
    event = events.get(key)
    if not event or event.get("withdrawn") or calendars.fingerprint(event) != digest:
        raise ValueError("The organizer listing changed. Review the current dates and venue.")
    row = sources[event["source"]]
    if row.error or not row.checked_at or row.checked_at < now() - timedelta(hours=36):
        raise ValueError("Scan the organizer calendar again before using this listing.")
    return event


# Suggested venue pins. A person verifies the pin against the organizer's current location.
def suggested_pin(event):
    city, venue = event["city"].casefold(), event["venue"].casefold()
    if "las vegas" in city:
        if "las vegas convention center" in venue:
            return {"latitude": 36.1324, "longitude": -115.1523, "zone": "America/Los_Angeles"}
        if "mandalay bay" in venue:
            return {"latitude": 36.0908, "longitude": -115.1765, "zone": "America/Los_Angeles"}
    if "new york" in city and "javits" in venue:
        return {"latitude": 40.7576, "longitude": -74.0025, "zone": "America/New_York"}
    return {}


class FlightInput(BaseModel):
    venue: str = Field(min_length=1, max_length=200, pattern=r"\S")
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    zone: str = Field(min_length=1, max_length=60)
    radius: int = Field(ge=1, le=50)
    lead_days: int = Field(ge=0, le=7)
    start_clock: str = Field(default="00:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end_clock: str = Field(default="00:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    budget: Decimal = Field(gt=0, max_digits=9, decimal_places=2)
    studio_post_id: str = Field(default="", max_length=36)
    studio_creative_id: str = Field(default="", max_length=36)
    creative_id: str = Field(pattern=r"^(?:[1-9][0-9]{0,39})?$")


def make_plan(event, spec, at):
    try:
        zone = ZoneInfo(spec.zone)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("Choose a valid venue time zone, such as America/New_York.") from None
    start = date.fromisoformat(event["starts"]) - timedelta(days=spec.lead_days)
    end = date.fromisoformat(event["ends"]) + timedelta(days=int(spec.end_clock == "00:00"))
    start = datetime.combine(start, time.fromisoformat(spec.start_clock), zone)
    end = datetime.combine(end, time.fromisoformat(spec.end_clock), zone).replace(fold=1)
    if any(
        t.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != t.replace(tzinfo=None)
        for t in (start, end)
    ):
        raise ValueError("That local time falls in a daylight-saving gap. Choose another time.")
    if end.astimezone(UTC) <= start.astimezone(UTC):
        raise ValueError("The delivery end must follow the start.")
    if end <= at.replace(tzinfo=UTC):
        raise ValueError("The convention has ended in its local time zone.")
    return spec.model_dump(mode="json") | {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "budget_cents": int(spec.budget * 100),
    }


def save(db, key, digest, revision, spec, actor):
    event = reviewable(db, key, digest)
    plan = make_plan(event, spec, now())
    values = dict(
        event=event,
        plan=plan,
        actor=actor,
        updated_at=now(),
        revision=revision + 1,
        state="draft",
        detail="",
        adset_id="",
        ad_id="",
    )
    conflict = "This flight changed. Reload its current plan before editing."
    previous = db.get(ConventionFlight, key)
    if not previous:
        if revision != 0:
            raise ValueError(conflict)
        db.add(ConventionFlight(event_id=key, **values))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise ValueError(conflict) from None
    else:
        if previous.revision != revision or previous.state not in {"draft", "paused"}:
            raise ValueError(conflict)
        history = list(previous.plan.get("history", []))
        if previous.state == "paused":
            history.append(
                {
                    "adset_id": previous.adset_id,
                    "ad_id": previous.ad_id,
                    "plan": {k: v for k, v in previous.plan.items() if k != "history"},
                    "event": previous.event,
                    "paused_by": previous.actor,
                    "paused_at": previous.updated_at.isoformat(),
                }
            )
        plan["history"] = history
        result = db.execute(
            update(ConventionFlight)
            .where(
                ConventionFlight.event_id == key,
                ConventionFlight.revision == revision,
                ConventionFlight.state == previous.state,
            )
            .values(**values)
        )
        if not result.rowcount:
            raise ValueError(conflict)
        db.commit()


def refresh_schedules(db, settings, client):
    from .convention_delivery import check_schedules

    result = refresh(db, client)
    check_schedules(db, settings, client)
    return result


def scan_job(factory, settings):
    with factory() as db, httpx.Client(timeout=12, trust_env=False) as client:
        refresh_schedules(db, settings, client)
