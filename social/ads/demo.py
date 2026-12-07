"""Open an isolated Ads workspace using generated campaign and CRM data."""

import argparse
import io
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path

from cryptography.fernet import Fernet
from PIL import Image

from ..config import Settings
from ..db import Base, make_engine, now, sessions
from ..facts import load_facts
from ..models import MediaCampaign
from ..pipeline import bootstrap, draft, generate
from ..storage import ingest
from .allocation import plan_week
from .data import LeadBatch, LineInput, PolicyInput, import_leads, register, replace_days, set_policy
from .events import EventInput, record_event
from .experiments import ExperimentInput, propose_experiment


def seed(db, settings, today):
    bootstrap(db)
    set_policy(db, PolicyInput(monthly_cents=400000, event_cents=60000, approval_cents=5000), "sample", today)
    from ..media_studio import CreativeBrief

    sheet = load_facts(db, settings.facts_path)
    name = "Sample · contractor demos"
    brief = CreativeBrief(
        campaign=name,
        prompt="Sample contractor outreach.",
        platforms=["linkedin", "facebook", "x", "tiktok"],
        facts_id=sheet.id,
        rights="not_public",
        operation="video",
    )
    c = MediaCampaign(name=name, brief=brief.model_dump(mode="json"))
    db.add(c)
    db.flush()
    leads = []
    for i, (platform, daily, count) in enumerate(
        [("linkedin", 3500, 12), ("facebook", 3000, 4), ("x", 2500, 1), ("tiktok", 1800, 0)]
    ):
        line = register(
            db,
            LineInput(
                campaign_ids=[c.id],
                platform=platform,
                account="sample",
                report_id=str(100 + i),
                budget_id=str(100 + i),
                daily_cents=daily,
                currency="USD",
            ),
            "sample",
        )
        first = today - timedelta(days=42)
        # Deterministic day-to-day variation (weekday rhythm and a slow drift) so the preview's charts
        # look like real delivery. Spend stays within 15% of the daily budget.
        rhythm = (0.92, 1.04, 1.08, 1.06, 1.0, 0.9, 0.88)
        replace_days(
            db,
            line,
            first,
            today - timedelta(days=1),
            [
                {
                    "day": (d := first + timedelta(days=j)),
                    "spend": round(daily * rhythm[d.weekday()] * (0.97 + 0.06 * ((j * 7 + i * 3) % 11) / 10)),
                    "impressions": round((1000 + i * 50) * rhythm[d.weekday()]),
                    "clicks": round((30 - i * 5) * rhythm[(d.weekday() + i) % 7]),
                    "conversions": 1 if j % 3 == 0 else 0,
                }
                for j in range(42)
            ],
        )
        for j in range(count):
            # Spread the leads over the mature weeks rather than one run of days.
            day = today - timedelta(days=9 + (j * 29 // max(count, 1)) + i)
            leads.append(
                dict(
                    id=f"sample-{platform}-{j}",
                    day=day,
                    qualified=True,
                    updated_at=datetime.combine(day + timedelta(days=3), time.min),
                    utm_medium="paid_social",
                    utm_source=platform,
                    utm_campaign=line.id,
                )
            )
    import_leads(db, LeadBatch(through=today - timedelta(days=1), leads=leads), "sample")
    event = EventInput(
        id="sample-expo",
        name="Sample construction expo",
        starts=today + timedelta(days=9),
        ends=today + timedelta(days=11),
        venue="Sample exhibition hall",
        city="Las Vegas",
        latitude=36.13,
        longitude=-115.15,
        postal_codes=["89109"],
        attendance=8000,
        relevance=0.85,
        audience=["General contractors"],
        source_url="https://example.org/sample-expo",
    )
    record_event(db, event, "sample", "sample-organizer", human=True)
    img = io.BytesIO()
    Image.new("RGB", (720, 720), (34, 81, 72)).save(img, format="JPEG")
    a = ingest(
        db, settings, img.getvalue(), "sample-project.jpg", rights="Owned by company", tags={"sample": True}
    )
    p = draft(db, "linkedin", c.name, [a.id], sheet.id, commit=False)
    db.commit()
    generate(db, settings, p)
    propose_experiment(
        db,
        ExperimentInput(
            source_id=p.id,
            hypothesis="A question attracts more project inquiries.",
            tag="tone",
            value="technical",
            cap_cents=10000,
        ),
        today,
        "sample",
    )
    report = plan_week(db, today)
    report.narrative = "Sample CRM-qualified leads and paid results. Suggested budgets use 28 mature days."
    db.commit()
    return report


def seed_ad_results(db, settings, today):
    """Two pieces of content promoted on several platforms, and one ad Studio didn't create."""
    from sqlalchemy import select

    from ..facts import load_facts
    from ..models import MediaJob
    from .ad_results import replace_items
    from .models import AdCreative, AdDay, AdLead, AdLine

    sheet = load_facts(db, settings.facts_path)
    campaign = db.scalar(select(MediaCampaign).order_by(MediaCampaign.name))
    lines = {line.platform: line for line in db.scalars(select(AdLine))}
    pieces = [
        ("Built to spec, on schedule", (34, 81, 72), ["linkedin", "facebook", "x"], 0.55),
        ("See a finished remodel up close", (176, 98, 52), ["linkedin", "facebook", "tiktok"], 0.35),
    ]
    first = today - timedelta(days=42)
    creatives = {}
    for n, (title, colour, platforms, share) in enumerate(pieces):
        img = io.BytesIO()
        Image.new("RGB", (720, 720), colour).save(img, format="JPEG")
        asset = ingest(db, settings, img.getvalue(), f"sample-content-{n}.jpg", rights="Owned by company",
                       tags={"sample": True})
        for platform in platforms:
            post = draft(db, platform, campaign.name, [asset.id], sheet.id, commit=False)
            post.parts = [{"kind": "headline", "text": title}]
            post.caption = title + ". Ask for a walkthrough."
            post.status, post.published_at = "published", datetime.combine(first, time(15))
            db.add(MediaJob(campaign_id=campaign.id, batch_key=f"sample:{n}:{platform}", platform=platform,
                            brief={}, state="done", post_id=post.id))
            line = lines[platform]
            row = AdCreative(post_id=post.id, line_id=line.id, status="active", remote_id=f"{line.report_id}{n}7",
                             evidence={"origin": "organic", "delivery_state": "ACTIVE"})
            db.add(row)
            db.flush()
            creatives.setdefault(line.id, []).append((row, share))
    for line in lines.values():
        days = {d.day: d for d in db.scalars(select(AdDay).where(AdDay.line_id == line.id))}
        ads = creatives.get(line.id, []) + [(None, 0.1)]
        rows = []
        for day, total in days.items():
            for k, (row, share) in enumerate(ads):
                spend = round(total.spend * share)
                impressions = round(total.impressions * share)
                rows.append({
                    "remote_id": row.remote_id if row else f"{line.report_id}99", "day": day,
                    "name": "" if row else "Retargeting test (made in the ads manager)", "spend": spend,
                    "impressions": impressions, "clicks": round(total.clicks * share),
                    "conversions": total.conversions if k == 0 else 0,
                    "engagements": round(impressions * 0.031), "reactions": round(impressions * 0.012),
                    "comments": round(impressions * 0.002), "shares": round(impressions * 0.003),
                    "saves": None if line.network == "x" else round(impressions * 0.001),
                    "video_views": round(impressions * 0.2) if line.network == "tiktok" else None,
                })
        replace_items(db, line, first, today - timedelta(days=1), rows)
        for k, lead in enumerate(db.scalars(select(AdLead).where(AdLead.line_id == line.id).order_by(AdLead.id))):
            owners = creatives.get(line.id)
            if owners:
                lead.creative_id = owners[k % len(owners)][0].id
    db.commit()


def build(folder):
    # Supply all settings explicitly to keep the preview independent of the environment and secret backend.
    defaults = {k: v.get_default(call_default_factory=True) for k, v in Settings.model_fields.items()}
    defaults.update(
        database_url="sqlite:///" + str(folder / "sample.sqlite"),
        media_dir=folder / "media",
        watch_dir=folder / "inbox",
        session_secret=Fernet.generate_key().decode(),
        ads_enabled=False,
    )
    settings = Settings(_env_file=None, **defaults)
    engine = make_engine(settings.database_dsn)
    try:
        Base.metadata.create_all(engine)
        with sessions(engine)() as db:
            seed(db, settings, now().date())
            seed_ad_results(db, settings, now().date())
            from .research import weekly_agent

            weekly_agent(db, settings, None, now().date())
    finally:
        engine.dispose()
    return settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--check", action="store_true", help="Run the sample and render its Ads page, then exit."
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="tudelu-ads-") as tmp:
        from ..app import create_app

        app = create_app(build(Path(tmp)))
        if args.check:
            from fastapi.testclient import TestClient

            with TestClient(app) as client:
                r = client.get("/admin/ads")
                r.raise_for_status()
                assert "$4,000.00" in r.text
                assert "Sample construction expo" in client.get("/admin/ads?tab=events").text
                print(
                    "Sample Ads workspace rendered with campaigns, qualified leads, allocation and event flights."
                )
        else:
            import uvicorn

            print(f"Sample Ads workspace: http://127.0.0.1:{args.port}/admin/ads", flush=True)
            uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
