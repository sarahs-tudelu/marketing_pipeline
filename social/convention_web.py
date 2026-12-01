"""Convention finder and Meta flight review in the admin workspace."""

from datetime import UTC, date, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from sqlalchemy import select

from . import convention_delivery as delivery
from . import convention_sources as calendars
from . import conventions
from .db import now
from .models import ConventionFlight

PAGE = "/admin/conventions"


def context(db, settings, params):
    events, sources = conventions.listings(db)
    flights = {
        f.event_id: f
        for f in db.scalars(select(ConventionFlight).order_by(ConventionFlight.updated_at.desc()))
    }
    key = params.get("event", "")
    flight = flights.get(key)
    selected = events.get(key) or (flight.event if flight else None)
    sector = params.get("sector", "")

    # Keep yesterday's listings available until the end of the local day in western time zones.
    def current(event):
        zone = conventions.suggested_pin(event).get("zone")
        today = (
            now().replace(tzinfo=UTC).astimezone(ZoneInfo(zone)).date()
            if zone
            else now().date() - timedelta(days=1)
        )
        return not event.get("withdrawn") and event["ends"] >= today.isoformat()

    upcoming = sorted(
        (e for e in events.values() if current(e) and (not sector or e["sector"] == sector)),
        key=lambda e: (e["starts"], e["name"]),
    )
    pin = conventions.suggested_pin(selected) if selected else {}
    form = {"radius": 5, "lead_days": 0, "start_clock": "00:00", "end_clock": "00:00", **pin}
    if flight:
        form.update(flight.plan)
        if flight.state == "paused":
            form["budget"] = ""
    if selected and (not flight or selected != flight.event):
        # New venue evidence invalidates a previously reviewed pin.
        form.update(venue=selected["venue"], **{k: pin.get(k, "") for k in ("latitude", "longitude", "zone")})
    changed = bool(flight and events.get(key) != flight.event)
    fresh = bool(
        selected
        and current(selected)
        and (row := sources.get(selected["source"]))
        and row.checked_at
        and not row.error
        and row.checked_at >= now() - timedelta(hours=36)
        and key in events
    )
    creatives, creative_error = [], ""
    if selected and params.get("creatives") == "1" and delivery.configured(settings):
        try:
            with httpx.Client(timeout=10, trust_env=False) as client:
                result = delivery.request(
                    client,
                    settings,
                    "GET",
                    "act_" + settings.convention_meta_account_id + "/adcreatives",
                    params={"fields": "id,name,status", "limit": 100},
                )
                creatives = [r for r in result["data"] if r.get("status") == "ACTIVE"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            creative_error = "Could not read the Meta creative library. You can enter a creative ID."
    return dict(
        calendars=calendars.SOURCES,
        sources=sources,
        upcoming=upcoming,
        sector=sector,
        selected=selected,
        directory_listing=bool(
            selected
            and any(s.key == selected["source"] and s.parser == "directory" for s in calendars.SOURCES)
        ),
        flight=flight,
        flights=flights,
        changed=changed,
        fresh=fresh,
        plan_form=form,
        digest=calendars.fingerprint(selected) if selected else "",
        ads_ready=delivery.configured(settings),
        date_label=lambda d: date.fromisoformat(d).strftime("%b %d, %Y"),
        destination=delivery.destination(settings),
        creative_choices=creatives,
        creative_error=creative_error,
    )


async def form_data(request: Request):
    return dict(await request.form())


def install(app, settings, db_session, csrf):
    @app.post("/forms/conventions/{action}", dependencies=[Depends(csrf)])
    def change(action: str, request: Request, values=Depends(form_data), db=Depends(db_session)):
        key = str(values.get("event_id", ""))
        actor = request.state.actor
        try:
            with httpx.Client(timeout=12, trust_env=False) as client:
                if action == "scan":
                    count, failed = conventions.refresh_schedules(db, settings, client)
                    notice = (
                        f"Refreshed {count} calendars."
                        if count or failed
                        else "Calendars are cached or a scan is in progress."
                    )
                    if failed:
                        notice += " Could not refresh " + ", ".join(failed) + "."
                elif action == "plan":
                    spec = conventions.FlightInput.model_validate(values)
                    conventions.save(db, key, values.get("digest"), int(values["revision"]), spec, actor)
                    notice = "Saved the flight for review."
                elif action == "schedule":
                    if values.get("destination") != delivery.destination(settings):
                        raise ValueError("The destination account changed. Review it before scheduling.")
                    delivery.schedule(db, settings, client, key, int(values["revision"]), actor)
                    notice = "Meta accepted the convention ad schedule."
                elif action == "pause":
                    delivery.pause(db, settings, client, key, int(values["revision"]), actor)
                    notice = "Meta confirmed the ad set is paused."
                else:
                    raise ValueError("Unknown convention action.")
        except ValidationError as exc:
            db.rollback()
            notice = "Check " + ", ".join(str(err["loc"][0]).replace("_", " ") for err in exc.errors()) + "."
        except (KeyError, ValueError, httpx.HTTPError) as exc:
            db.rollback()
            notice = (
                str(exc)
                if isinstance(exc, ValueError)
                else "Request incomplete. Check the flight and source status."
            )
        request.session["notice"] = notice[:400]
        return RedirectResponse(PAGE + ("?" + urlencode({"event": key}) if key else ""), status_code=303)
