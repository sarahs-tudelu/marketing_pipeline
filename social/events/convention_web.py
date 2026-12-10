"""Convention finder and Meta flight review in the admin workspace."""

from datetime import UTC, date, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from sqlalchemy import select

from ..db import now
from ..models import ConventionFlight, Post
from . import convention_delivery as delivery
from . import convention_sources as calendars
from . import conventions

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
        studio_posts=db.execute(select(Post.id, Post.campaign, Post.platform, Post.status)
                                .where(Post.platform.in_(["facebook", "instagram"]), Post.status != "deleted")
                                .order_by(Post.created_at.desc())).all() if selected else [],
        creative_choices=db.execute(delivery.studio_creatives(settings)).all() if selected else [],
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
                    kind, _, selected = str(values.get("studio_source", "")).partition(":")
                    if kind == "post":
                        post = db.get(Post, selected)
                        if not post or post.status == "deleted" or post.platform not in {"facebook", "instagram"}:
                            raise ValueError("Choose a current Facebook or Instagram post from Studio.")
                        source = {"creative_id": "", "studio_creative_id": "", "studio_post_id": post.id}
                    else:
                        creative_id, post_id = delivery.reviewed_creative(db, settings, client, selected)
                        source = {"creative_id": creative_id, "studio_creative_id": selected, "studio_post_id": post_id}
                    spec = conventions.FlightInput.model_validate(values | source)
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
