import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from social.ads.models import AdCreative, AdLine
from social.app import create_app
from social.db import now
from social.events import convention_delivery as delivery
from social.events import convention_sources as sources
from social.events import conventions
from social.facts import content_digest
from social.models import Control, ConventionFlight, ConventionSource, MediaCampaign


def html_for(source):
    if source.key == "ihfra":
        return "<h2>High Point Market</h2><p>(Pre-Market: Feb 01-02, 2031)</p><p>Spring: April 10-14, 2031</p><p>Fall: Oct 23-27, 2031</p>"
    if source.key == "agc":
        return "<table><tr><th>Meeting</th><th>2031</th></tr><tr><td>AGC Conference</td><td>June 2–5<br>Grand Hotel<br>Atlanta, GA</td></tr></table>"
    if source.key == "ibs":
        return "<table><tr><td>2031</td><td>March 8–10</td><td>Sat – Mon</td><td>Las Vegas, NV, Las Vegas Convention Center</td></tr></table>"
    if source.key in {"woc", "tise"}:
        event = {
            "@type": "Event",
            "name": source.label,
            "startDate": "2031-02-20",
            "endDate": "2031-02-23",
            "location": {
                "@type": "Place",
                "name": "Mandalay Bay",
                "address": {"addressLocality": "Las Vegas NV"},
            },
        }
        return '<script type="application/ld+json">' + json.dumps({"@graph": [event]}) + "</script>"
    if source.key == "hd":
        return "<b>Mandalay Bay, Las&nbsp;Vegas</b> • May 4-5 2031"
    if source.key == "icff":
        return "<p>Nov. 14-16, 2031 • Javits Center, NYC</p>"
    if source.key == "csc":
        return "<p>December 1-3, 2031</p><p>Hyatt Regency, Huntington Beach, Huntington Beach, CA</p>"
    return """<div data-card-title="HD Expo" data-card-date="May 04 - 05, 2031" data-card-location="Las Vegas, NV"></div>
              <div data-card-title="Construction Expo" data-card-date="May 31, 2031 - Jun 03, 2031" data-card-location="Austin, TX"></div>
              <div data-card-title="Construction Super Conference" data-card-date="Dec 01 - 03, 2031" data-card-location="Bonita Springs, FL"></div>
              <div data-card-title="Awards" data-card-date="May 07 - 07, 2031" data-card-location="Chicago"></div>"""


def test_scan_parsers_cache_and_failure_isolation(db, monkeypatch):
    monkeypatch.setattr(sources, "public_url", lambda u: u)
    calls = []

    def handle(request):
        calls.append(request.url)
        if request.url.path == "/robots.txt":
            return httpx.Response(
                200,
                text="User-agent: *\nDisallow: /"
                if request.url.host == "icff.com"
                else "User-agent: *\nAllow: /",
            )
        source = next(s for s in sources.SOURCES if s.url == str(request.url))
        return httpx.Response(200, text=html_for(source))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert conventions.refresh(db, client) == (8, ["ICFF"])
        count = len(calls)
        assert conventions.refresh(db, client) == (0, []) and len(calls) == count
    events, rows = conventions.listings(db)
    assert len(events) == 9
    assert events["construction-super-conference-2031"]["city"] == "Huntington Beach, CA"
    rows["csc"].listings = []
    db.flush()
    fallback = conventions.listings(db)[0]["construction-super-conference-2031"]
    assert not fallback["city"] and "constructionsuperconference.com" in fallback["venue_confirmation_url"]
    assert events["high-point-market-fall-2031"]["starts"] == "2031-10-23"
    assert events["agc-conference-2031"]["city"] == "Atlanta, GA"
    assert events["hd-expo-2031"]["source"] == "hd"
    assert events["construction-expo-2031"]["ends"] == "2031-06-03"
    assert events["nahb-builders-show-2031"]["venue"] == "Las Vegas Convention Center"
    assert "robots" in rows["icff"].error
    assert not any(u.host == "icff.com" and u.path == "/" for u in calls)
    # Both the agent and the Ads workspace read the same organizer cache and 14-day window.
    from social.ads.optimization.review import convention_calendar

    review_day = datetime(2031, 5, 30).date()
    calendar = convention_calendar(db, review_day)
    assert [e["id"] for e in calendar["events"]] == ["construction-expo-2031", "agc-conference-2031"]
    assert [e["venue_needs_verification"] for e in calendar["events"]] == [True, False]
    assert calendar["sources"]["icff"]["status"] == "error"
    rows["agc"].checked_at = now() - timedelta(hours=37)
    rows["emerald"].listings = [e | {"withdrawn": True} for e in rows["emerald"].listings]
    db.flush()
    assert convention_calendar(db, review_day)["events"] == []


@pytest.fixture
def event(db):
    source = sources.SOURCES[0]
    item = sources.parse(source, html_for(source))[0]
    db.add(ConventionSource(id=source.key, listings=[item], checked_at=now()))
    db.commit()
    return item


@pytest.fixture
def spec(db, post, assets):
    post.platform, post.status, post.ad_only = "facebook", "approved", True
    campaign = MediaCampaign(name=post.campaign, brief={})
    db.add(campaign)
    db.flush()
    line = AdLine(campaign_ids=[campaign.id], account="111", platform="facebook", network="meta",
                  report_id="444", budget_id="444", daily_cents=500)
    db.add(line)
    db.flush()
    row = AdCreative(post_id=post.id, line_id=line.id, remote_id="234", status="created_paused",
                     evidence={"review_mode": "live", "meta_creative_id": "333", "digest": content_digest(post, assets)})
    db.add(row)
    db.commit()
    return conventions.FlightInput(
        studio_creative_id=row.id, studio_post_id=post.id,
        venue="Las Vegas Convention Center",
        latitude=36.1324,
        longitude=-115.1523,
        zone="America/Los_Angeles",
        radius=5,
        lead_days=0,
        budget="125.55",
        creative_id="333",
    )


def test_ad_plan_dst_city_changes_and_stale_submissions(db, event, spec):
    digest = sources.fingerprint(event)
    conventions.save(db, event["id"], digest, 0, spec, "admin")
    f = db.get(ConventionFlight, event["id"])
    assert f.plan["budget_cents"] == 12555 and f.plan["start"] == "2031-03-08T00:00:00-08:00"
    assert f.plan["end"] == "2031-03-11T00:00:00-07:00"
    hours = spec.model_copy(update={"start_clock": "09:00", "end_clock": "17:30"})
    plan = conventions.make_plan(event, hours, now())
    assert plan["start"] == "2031-03-08T09:00:00-08:00" and plan["end"] == "2031-03-10T17:30:00-07:00"
    with pytest.raises(ValueError, match="daylight-saving gap"):
        conventions.make_plan(
            event | {"starts": "2031-03-09"}, spec.model_copy(update={"start_clock": "02:30"}), now()
        )
    with pytest.raises(ValueError, match="changed"):
        conventions.save(db, event["id"], digest, 0, spec, "second admin")
    row = db.get(ConventionSource, event["source"])
    row.listings = [event | {"venue": "New hall"}]
    db.commit()
    with pytest.raises(ValueError, match="organizer listing changed"):
        conventions.save(db, event["id"], digest, 1, spec, "admin")
    row.checked_at -= timedelta(days=2)
    db.commit()
    with pytest.raises(ValueError, match="again"):
        conventions.reviewable(db, event["id"], sources.fingerprint(row.listings[0]))
    with pytest.raises(ValueError, match="ended"):
        conventions.make_plan(event, spec, datetime(2031, 3, 11, 7))
    with pytest.raises(ValueError, match="time zone"):
        conventions.make_plan(event, spec.model_copy(update={"zone": "Mars/Crater"}), now())


def test_cancelled_or_online_structured_show_is_not_a_target():
    s = next(s for s in sources.SOURCES if s.key == "woc")
    for flags in (
        '"eventStatus": "https://schema.org/EventCancelled"',
        '"eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode"',
    ):
        result = sources.parse(s, html_for(s).replace('"location":', flags + ', "location":'))
        assert result[0]["withdrawn"]


def test_studio_form_to_review(db, event, settings, spec):
    with TestClient(create_app(settings)) as client:
        csrf = client.get("/api/session").json()["csrf"]
        assert "Ads Optimizer" in client.get("/").text
        assert "Convention ads" in client.get("/admin/ads?tab=events").text
        assert (
            "NAHB Builders"
            not in client.get("/admin/conventions?sector=Interior+design").text.split("Organizer calendars")[
                0
            ]
        )
        selected = client.get("/admin/conventions", params={"event": event["id"]})
        assert selected.status_code == 200 and 'value="36.1324"' in selected.text
        values = spec.model_dump(mode="json") | {
            "studio_source": "creative:" + spec.studio_creative_id,
            "event_id": event["id"],
            "digest": sources.fingerprint(event),
            "revision": "0",
        }
        assert client.post("/forms/conventions/plan", data=values).status_code == 403
        rejected = client.post("/forms/conventions/plan", data=values | {"csrf": csrf, "studio_source": "creative:unknown"})
        assert "Choose a reviewed Studio ad" in rejected.text
        page = client.post("/forms/conventions/plan", data=values | {"csrf": csrf, "creative_id": "999999"})
        assert db.get(ConventionFlight, event["id"]).plan["creative_id"] == "333"
        planned = client.post("/forms/conventions/plan", data=values | {"csrf": csrf, "revision": 1,
                              "studio_source": "post:" + spec.studio_post_id})
        assert "Awaiting paid creative" in planned.text
        assert "Reviewed flight" in page.text and "$125.55" in page.text
        assert "Schedule up to" not in page.text
        assert (
            "Configure the Meta ad account"
            in client.post(
                "/forms/conventions/schedule",
                data={"event_id": event["id"], "revision": 1, "csrf": csrf, "destination": "//"},
            ).text
        )


@pytest.fixture
def ads(settings):
    return settings.model_copy(
        update=dict(
            auth_mode="basic",
            convention_meta_token=SecretStr("fixture"),
            convention_meta_account_id="111",
            convention_meta_campaign_id="222",
            meta_page_id="888",
        )
    )


class FakeMeta:
    def __init__(self, failure):
        self.failure = failure
        self.writes = []
        self.set = {}

    def __call__(self, r):
        path = r.url.path.split("/")[-1]
        if r.method == "GET":
            data = {
                "act_111": {"account_status": 1, "currency": "USD"},
                "222": {
                    "account_id": "111",
                    "objective": "OUTCOME_AWARENESS",
                    "effective_status": "ACTIVE",
                    "is_adset_budget_sharing_enabled": False,
                },
                "333": {"id": "333", "account_id": "111", "status": "ACTIVE"},
                "444": self.set,
                "555": {"adset_id": "444", "status": "ACTIVE", "creative": {"id": "333"}},
            }[path]
            return httpx.Response(200, json=data)
        body = {k: v[0] for k, v in parse_qs(r.content.decode()).items()}
        self.writes.append((path, body))
        if path == "adsets":
            self.set = body | {"targeting": json.loads(body["targeting"])}
            if self.failure == "mismatch":
                self.set["targeting"]["geo_locations"]["custom_locations"][0]["radius"] = 50
            return httpx.Response(200, json={"id": "444"})
        if path == "ads":
            if self.failure == "timeout":
                raise httpx.ReadTimeout("ambiguous")
            return httpx.Response(200, json={"id": "555"})
        return httpx.Response(200, json={"success": True})


@pytest.mark.parametrize("failure", ["", "mismatch", "timeout"])
def test_reviewed_flight_delivery_and_recovery(db, event, spec, ads, failure):
    conventions.save(db, event["id"], sources.fingerprint(event), 0, spec, "operator")
    api = FakeMeta(failure)
    key = event["id"]
    with httpx.Client(transport=httpx.MockTransport(api)) as client:
        db.get(Control, 1).killed = True
        db.commit()
        with pytest.raises(ValueError, match="Resume"):
            delivery.schedule(db, ads, client, key, 1, "operator")
        assert not api.writes
        db.get(Control, 1).killed = False
        db.commit()
        if failure:
            with pytest.raises(ValueError, match="Ads Manager"):
                delivery.schedule(db, ads, client, key, 1, "operator")
            assert [p for p, _ in api.writes] == ["adsets", "ads"]
            assert db.get(ConventionFlight, key).state == "needs_review"
        else:
            delivery.schedule(db, ads, client, key, 1, "operator")
            assert [p for p, _ in api.writes] == ["adsets", "ads", "444"]
            assert api.writes[0][1]["status"] == "PAUSED" and api.writes[0][1]["lifetime_budget"] == "12555"
            assert api.writes[-1][1]["status"] == "ACTIVE"
            assert db.get(ConventionFlight, key).state == "scheduled"
        with pytest.raises(ValueError):
            delivery.schedule(db, ads, client, key, 1, "operator")
        if failure:
            delivery.pause(db, ads, client, key, 2, "operator")
        else:
            # A confirmed venue move pauses the original placement.
            db.get(ConventionSource, event["source"]).listings = [event | {"venue": "Other hall"}]
            db.commit()
            delivery.check_schedules(db, ads, client)
        assert db.get(ConventionFlight, key).state == "paused"
        assert api.writes[-1] == ("444", {"status": "PAUSED"})
        current = db.get(ConventionSource, event["source"]).listings[0]
        conventions.save(db, key, sources.fingerprint(current), 3, spec, "operator")
        replacement = db.get(ConventionFlight, key)
        assert replacement.state == "draft" and not replacement.adset_id
        assert replacement.plan["history"][0]["adset_id"] == "444"


def test_admin_schedules_reviewed_creative_from_studio(db, event, spec, ads, monkeypatch):
    settings = ads.model_copy(update={"admin_username": "operator", "admin_password": SecretStr("fixture")})
    key = event["id"]
    api = FakeMeta("")
    send = delivery.request
    with (
        httpx.Client(transport=httpx.MockTransport(api)) as provider,
        TestClient(create_app(settings)) as client,
    ):
        monkeypatch.setattr(delivery, "request", lambda _, *args, **kwargs: send(provider, *args, **kwargs))
        assert client.get("/admin/conventions").status_code == 401
        client.auth = ("operator", "fixture")
        csrf = client.get("/api/session").json()["csrf"]
        base = {"csrf": csrf, "event_id": key}
        review = client.post(
            "/forms/conventions/plan",
            data=base
            | spec.model_dump(mode="json")
            | {
                "digest": sources.fingerprint(event),
                "revision": 0,
                "end_clock": "17:00",
                "studio_source": "creative:" + spec.studio_creative_id,
            },
        )
        assert "Schedule up to $125.55 in Meta" in review.text and "17:00" in review.text
        submit = base | {"revision": 1, "destination": delivery.destination(settings)}
        assert (
            "destination account changed"
            in client.post(
                "/forms/conventions/schedule", data=submit | {"destination": "old/account/page"}
            ).text
        )
        assert not api.writes
        scheduled = client.post("/forms/conventions/schedule", data=submit)
        assert (
            "Meta accepted the convention ad schedule." in scheduled.text
            and "Pause ad set in Meta" in scheduled.text
        )
        assert len(api.writes) == 3
        client.post("/forms/conventions/schedule", data=submit)
        assert len(api.writes) == 3
