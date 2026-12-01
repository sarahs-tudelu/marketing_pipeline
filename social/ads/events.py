"""Discover events, corroborate official sources and draft bounded event flights."""

import hashlib
import math
from datetime import date, timedelta
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from pydantic import Field, model_validator
from sqlalchemy import select

from ..db import now
from ..security import public_url
from .allocation import daily_pool, totals
from .data import Identifier, Input, audit, locked_policy, policy
from .models import AdEvent, AdLine


class EventInput(Input):
    id: Identifier
    name: str = Field(min_length=1, max_length=250)
    organizer: str = Field("", max_length=250)
    starts: date
    ends: date
    venue: str = ""
    address: str = ""
    city: str = ""
    postal_codes: list[str] = []
    latitude: float | None = Field(None, ge=-90, le=90)
    longitude: float | None = Field(None, ge=-180, le=180)
    attendance: int = Field(0, ge=0)
    relevance: float = Field(0, ge=0, le=1)
    audience: list[str] = []
    verified_geo_ids: dict[str, list[Identifier]] = Field(default_factory=dict)
    source_url: str
    cancelled: bool = False
    exhibiting: bool = False

    @model_validator(mode="after")
    def valid_event(self):
        url = urlsplit(self.source_url)
        if (
            self.ends < self.starts
            or url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
        ):
            raise ValueError("Check the event dates and source URL.")
        return self


def record_event(db, spec, actor, authority, *, human=False):
    locked_policy(db)
    row = db.get(AdEvent, spec.id)
    data = spec.model_dump(mode="json", exclude={"id", "name", "starts", "ends", "source_url", "cancelled"})
    same = row and (row.starts, row.ends, row.name.casefold()) == (
        spec.starts,
        spec.ends,
        spec.name.casefold(),
    )
    if same and any(
        row.details.get(field)
        and getattr(spec, field)
        and row.details[field].casefold() != getattr(spec, field).casefold()
        for field in ("city", "venue")
    ):
        same = False
    sources = dict(row.details.get("sources", {})) if same else {}
    if row and row.details.get("placements"):
        data["placements"] = row.details["placements"]
    sources[authority] = spec.source_url
    if row and same:
        data = row.details | {k: v for k, v in data.items() if v not in (None, "", [], 0)}
    data["sources"] = sources
    verified_sources = {k: v for k, v in sources.items() if k != "manual"}
    confirmed = human or len(set(verified_sources.values())) >= 2 or (same and row.status == "confirmed")
    status = (
        "cancelled"
        if spec.cancelled or (same and row.status == "cancelled" and not human)
        else ("confirmed" if confirmed else "tentative")
    )
    if not human:
        data["exhibiting"] = bool(row and same and row.details.get("exhibiting"))
        data["verified_geo_ids"] = row.details.get("verified_geo_ids", {}) if same else {}
    row = row or AdEvent(id=spec.id)
    row.name, row.starts, row.ends, row.status, row.details, row.verified_at = (
        spec.name,
        spec.starts,
        spec.ends,
        status,
        data,
        now(),
    )
    db.add(row)
    audit(db, actor, "event_" + status, spec.id, {"source": spec.source_url})
    db.flush()
    return row


def discover(db, settings, client, today):
    token = settings.ads_predicthq_token.get_secret_value()
    if not token:
        raise ValueError("Configure PredictHQ access.")
    for page in range(30):
        r = client.get(
            "https://api.predicthq.com/v1/events/",
            headers={"Authorization": "Bearer " + token},
            params={
                "category": "conferences,expos",
                "q": "construction",
                "country": "US",
                "active.gte": str(today),
                "active.lte": str(today + timedelta(days=180)),
                "limit": 100,
                "offset": page * 100,
            },
        )
        if not r.is_success:
            raise ValueError(f"PredictHQ returned HTTP {r.status_code}.")
        payload = r.json()
        for e in payload["results"]:
            coords = e.get("location") or [None, None]  # PredictHQ uses longitude first.
            venue = next((v for v in e.get("entities", []) if v.get("type") == "venue"), {})
            spec = EventInput(
                id="phq-" + e["id"],
                name=e["title"],
                starts=(e.get("start_local") or e["start"])[:10],
                ends=(e.get("end_local") or e["end"])[:10],
                venue=venue.get("name", ""),
                address=venue.get("formatted_address", ""),
                longitude=coords[0],
                latitude=coords[1],
                attendance=e.get("phq_attendance") or 0,
                source_url="https://control.predicthq.com/events/" + e["id"],
                cancelled=e.get("state") == "deleted",
            )
            record_event(db, spec, "predicthq", "predicthq")
        if not payload.get("next"):
            return
    raise ValueError("PredictHQ search exceeded its page limit.")


def official_event(db, settings, client, url, event_id, sources):
    """Read a terms-reviewed, operator-configured URL once per day. Aliases share an authority."""
    if url not in sources:
        raise ValueError("Select a terms-reviewed official source.")
    entry = sources[url]
    authority = entry["authority"] if isinstance(entry, dict) else entry
    prior = db.get(AdEvent, event_id)
    if prior and prior.details.get("source_dates", {}).get(url) == str(now().date()):
        return prior
    public_url(url)
    parsed = urlsplit(url)
    headers = {"User-Agent": "TudeluEventFinder/1.0"}
    robots = client.get(f"https://{parsed.netloc}/robots.txt", headers=headers)
    if robots.status_code != 404:
        if not robots.is_success:
            raise ValueError("Official site robots policy is unavailable.")
        rules = RobotFileParser()
        rules.parse(robots.text.splitlines())
        if not rules.can_fetch(headers["User-Agent"], url) or rules.crawl_delay(headers["User-Agent"]):
            raise ValueError("This site requires a manual event import.")
    with client.stream("GET", url, headers=headers) as response:
        response.raise_for_status()
        content = bytearray()
        for fragment in response.iter_bytes():
            content.extend(fragment)
            if len(content) > 500000:
                raise ValueError("Event page exceeds the extraction limit.")
    from ..providers import Claude

    if settings.ai_mode != "live":
        raise ValueError("Official-page extraction requires the configured live text provider.")
    result = Claude(settings, client).call(
        "Extract only the specified construction event. Return JSON matching the supplied schema. "
        "Omit unknown optional fields. Never infer exhibiting, endorsement or attendance.",
        {
            "page": content.decode("utf-8", "replace")[:90000],
            "event": prior.name if prior else event_id,
            "schema": EventInput.model_json_schema(),
        },
    )
    spec = EventInput.model_validate(result | {"id": event_id, "source_url": url, "exhibiting": False})
    if spec.latitude is None and spec.address:
        response = client.get(
            "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress",
            params={"address": spec.address, "benchmark": "Public_AR_Current", "format": "json"},
        )
        response.raise_for_status()
        matches = response.json()["result"]["addressMatches"]
        if len(matches) == 1:
            spec.longitude, spec.latitude = matches[0]["coordinates"]["x"], matches[0]["coordinates"]["y"]
    row = record_event(db, spec, "official-source", authority)
    row.details = row.details | {
        "source_dates": row.details.get("source_dates", {}) | {url: str(now().date())}
    }
    return row


def official_calendar(db, settings, client, today):
    import json

    sources = json.loads(settings.ads_official_sources)
    # One terms-reviewed page per source owner per day. Rotate through that owner's configured events.
    visited = set()
    schedule = []
    for url, entry in sources.items():
        if isinstance(entry, dict) and entry.get("authority") and entry.get("event_id"):
            event = db.get(AdEvent, entry["event_id"])
            if event and event.ends < today:
                continue
            checked = event.details.get("source_dates", {}).get(url, "") if event else ""
            schedule.append((checked, url, entry))
            if checked == str(today):
                visited.add(entry["authority"])
    for _, url, entry in sorted(schedule, key=lambda item: item[:2]):
        if entry["authority"] not in visited:
            official_event(db, settings, client, url, entry["event_id"], sources)
            visited.add(entry["authority"])


def event_flights(db, today):
    state = policy(db)
    rows = list(db.scalars(select(AdEvent).where(AdEvent.status == "confirmed", AdEvent.ends >= today)))
    output = []
    weights = {}
    daily_budgets = {}
    for row in rows:
        past = list(db.scalars(select(AdEvent).where(AdEvent.name == row.name, AdEvent.ends < row.starts)))
        history = [
            totals(db, line, old.starts - timedelta(days=3), old.ends)
            for old in past
            for line in db.scalars(select(AdLine).where(AdLine.event_id == old.id))
        ]
        spend, leads = sum(x["spend"] for x in history), sum(x["leads"] for x in history)
        history_factor = min(2, max(0.5, (leads + 1) / (spend / 25000 + 1))) if spend else 1
        weights[row.id] = (
            math.sqrt(max(1, row.details["attendance"])) * row.details["relevance"] * history_factor
        )
    for row in rows:
        d = row.details
        start = max(today, row.starts - timedelta(days=3))
        targets = {}
        if d["latitude"] is not None and d["longitude"] is not None:
            targets["meta"] = {"latitude": d["latitude"], "longitude": d["longitude"], "radius_miles": 5}
        if d["postal_codes"]:
            targets["tiktok"] = {"postal_codes": d["postal_codes"]}
        if d["city"] and d["audience"]:
            targets["linkedin"] = {"city": d["city"], "industry": "construction", "job_titles": d["audience"]}
        for network in ("x", "pinterest"):
            ids = d.get("verified_geo_ids", {}).get(network)
            if ids:
                targets[network] = {"verified_geo_ids": ids}
        budget = 0
        for offset in range((row.ends - start).days + 1):
            day = start + timedelta(days=offset)
            total = sum(weights[e.id] for e in rows if e.starts - timedelta(days=3) <= day <= e.ends)
            if total:
                if day not in daily_budgets:
                    daily_budgets[day] = daily_pool(db, state, day, "event")
                budget += int(daily_budgets[day] * weights[row.id] / total)
        output.append(
            dict(
                id=row.id,
                name=row.name,
                start=str(start),
                end=str(row.ends),
                budget_cents=budget,
                targeting=targets,
                ad_only=True,
            )
        )
    return output


def signal_id(source, text):
    return hashlib.sha256((source + "|" + text).encode()).hexdigest()
