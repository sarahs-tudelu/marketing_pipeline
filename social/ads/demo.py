"""Open an isolated Ads workspace using generated campaign and CRM data."""

import argparse
import io
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path

from cryptography.fernet import Fernet
from PIL import Image

from social.publishing.pipeline import bootstrap, draft, generate

from ..config import Settings
from ..db import Base, make_engine, now, sessions
from ..facts import load_facts
from ..models import MediaCampaign
from ..storage import ingest
from .data import LeadBatch, LineInput, PolicyInput, import_leads, register, replace_days, set_policy
from .events import EventInput, record_event
from .optimization.allocation import plan_week
from .optimization.experiments import ExperimentInput, propose_experiment


def seed(db, settings, today):
    bootstrap(db)
    set_policy(db, PolicyInput(monthly_cents=400000, event_cents=60000, approval_cents=5000), "sample", today)
    from social.studio.media_studio import CreativeBrief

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
    # Who each sample line targets: firms on LinkedIn, homeowners on Facebook, everyone elsewhere.
    reach = {"linkedin": "trade", "facebook": "homeowners"}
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
                audience=reach.get(platform, "general"),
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
                    "clicks": (clicks := round((30 - i * 5) * rhythm[(d.weekday() + i) % 7])),
                    "conversions": 1 if j % 3 == 0 else 0,
                    # Recorded from three weeks ago, as if website clicks were added to reporting then.
                    "website_clicks": round(clicks * (0.55 + 0.08 * i)) if j >= 21 else None,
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


def _swatch(colour):
    import base64

    img = io.BytesIO()
    Image.new("RGB", (96, 96), colour).save(img, format="PNG")
    return "data:image/png;base64," + base64.b64encode(img.getvalue()).decode()


def seed_ad_results(db, settings, today):
    """Two pieces of content promoted on several platforms, a boosted post, and ads made in the ads managers."""
    from sqlalchemy import select

    from ..facts import load_facts
    from ..models import MediaJob
    from .models import AdAccountSync, AdCreative, AdDay, AdLead, AdLine
    from .reporting.ad_reports import state_of
    from .reporting.ad_results import apply_inventory, replace_ads

    sheet = load_facts(db, settings.facts_path)
    campaign = db.scalar(select(MediaCampaign).order_by(MediaCampaign.name))
    lines = {line.platform: line for line in db.scalars(select(AdLine))}
    pieces = [
        ("Built to spec, on schedule", (34, 81, 72), ["linkedin", "facebook", "x"], 0.5),
        ("See a finished remodel up close", (176, 98, 52), ["linkedin", "facebook", "tiktok"], 0.3),
    ]
    first, end = today - timedelta(days=42), today - timedelta(days=1)
    ads = {line.id: [] for line in lines.values()}  # line -> [(remote ID, Studio ad, share, name, listing)]
    boosted = None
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
            post.remote_id = f"sample-{platform}-post-{n}"
            db.add(MediaJob(campaign_id=campaign.id, batch_key=f"sample:{n}:{platform}", platform=platform,
                            brief={}, state="done", post_id=post.id))
            line = lines[platform]
            if platform == "facebook" and n == 1:
                boosted = post  # Boosted from Meta Ads Manager rather than sent from Studio.
                continue
            row = AdCreative(post_id=post.id, line_id=line.id, status="active", remote_id=f"{line.report_id}{n}7",
                             evidence={"origin": "organic", "delivery_state": "ACTIVE"})
            db.add(row)
            db.flush()
            ads[line.id].append((row.remote_id, row, share, row.id, {}))
    meta = lines["facebook"]
    ads[meta.id].append(("meta-boost-1", None, 0.3, "Boost: See a finished remodel up close",
                         {"post_refs": [boosted.remote_id]}))
    for line in lines.values():
        ads[line.id].append((f"{line.report_id}99", None, 0.1, "Retargeting test (made in the ads manager)", {
            "text": "Planning a remodel this spring? See how we keep projects on schedule.",
            "preview_url": _swatch((90, 90, 120))}))
    for line in lines.values():
        days = {d.day: d for d in db.scalars(select(AdDay).where(AdDay.line_id == line.id))}
        rows, listing = [], []
        for k, (remote, row, share, name, extra) in enumerate(ads[line.id]):
            for day, total in days.items():
                impressions = round(total.impressions * share)
                rows.append({
                    "remote_id": remote, "day": day, "name": name, "group_id": line.report_id,
                    "group_name": f"{line.platform.title()} prospecting", "spend": round(total.spend * share),
                    "impressions": impressions, "clicks": round(total.clicks * share),
                    "conversions": total.conversions if k == 0 else 0,
                    "website_clicks": None if total.website_clicks is None else round(total.website_clicks * share),
                    "engagements": round(impressions * (0.031 + 0.01 * k)), "reactions": round(impressions * 0.012),
                    "comments": round(impressions * 0.002), "shares": round(impressions * 0.003),
                    "saves": None if line.network == "x" else round(impressions * 0.001),
                    "video_views": round(impressions * 0.2) if line.network == "tiktok" else None,
                })
            listing.append({"remote_id": remote, "name": name, "group_id": line.report_id,
                            "group_name": f"{line.platform.title()} prospecting", "status": "ACTIVE",
                            "state": "active", "text": "", "preview_url": "", "post_ref": "", "post_url": "",
                            "url": "", "platform": ""} | extra | {"post_refs": extra.get("post_refs", [])})
        if line.network == "meta":
            # An ad set outside the registered line, and a new ad still in review with no delivery yet.
            rows += [{"remote_id": "meta-spring-1", "day": day, "name": "Spring open house", "group_id": "900",
                      "group_name": "Open house (not registered)", "spend": 900, "impressions": 700, "clicks": 9,
                      "conversions": 0, "website_clicks": 6, "engagements": 30, "reactions": 12, "comments": 1, "shares": 2, "saves": 0,
                      "video_views": None} for day in sorted(days)[-14:]]
            listing += [
                {"remote_id": "meta-spring-1", "name": "Spring open house", "group_id": "900",
                 "group_name": "Open house (not registered)", "status": "ACTIVE", "state": "active",
                 "text": "Tour two finished homes this Saturday.", "preview_url": _swatch((60, 120, 160)),
                 "post_ref": "", "post_refs": [], "post_url": "", "url": "", "platform": ""},
                {"remote_id": "meta-new-1", "name": "Kitchen refresh — video", "group_id": meta.report_id,
                 "group_name": "Facebook prospecting", "status": "PENDING_REVIEW", "state": state_of("PENDING_REVIEW"),
                 "text": "A kitchen refresh in five days, start to finish.", "preview_url": _swatch((200, 160, 60)),
                 "post_ref": "", "post_refs": [], "post_url": "", "url": "", "platform": ""},
            ]
        replace_ads(db, line.network, line.account, first, end, rows)
        if line.network != "x":  # The sample X account shows a failed ad list.
            apply_inventory(db, line.network, line.account, listing, now())
        db.add(AdAccountSync(network=line.network, account=line.account, through=end, attempted_at=now(),
                             listed_at=None if line.network == "x" else now(), error="",
                             list_error="X ads returned HTTP 403." if line.network == "x" else "",
                             audiences_at=now() if line.network in {"meta", "linkedin"} else None))
        studio = [row for _, row, *_ in ads[line.id] if row]
        for k, lead in enumerate(db.scalars(select(AdLead).where(AdLead.line_id == line.id).order_by(AdLead.id))):
            if studio:
                lead.creative_id = studio[k % len(studio)].id
    # What the daily read of the ad platforms would find: each line's targeting and the account's audiences.
    from social.ads.targeting_providers.criteria import described, hours

    from .targeting import remember

    read = {"read_at": now().isoformat(timespec="seconds")}
    lines["linkedin"].targeting = read | described(
        ["United States"], ["Industries: Construction, Architecture and Planning"], shows=["LinkedIn"])
    lines["facebook"].targeting = read | described(
        ["US"], ["Ages 30+", "Interests: Home improvement"],
        ["Meta's Advantage+ audience is on, so Meta may show these ads beyond this targeting."],
        ["Facebook (feed, Marketplace)", "Instagram (feed, stories)"])
    lines["x"].targeting = read | described(
        ["United States"], ["Interests: Home and garden", "Keywords: “kitchen remodel”"], shows=["X home timelines"])
    lines["tiktok"].targeting = read | described(
        ["United States"], ["Ages 25–34, 35–44", "Interests: Home Improvement"], shows=["TikTok"],
        runs=hours([(day, 480, 1200) for day in range(5)]))
    remember(db, "meta", "saved", "sample-saved", "Remodelers in Texas", account=meta.account, size=410000,
             detail="Texas · Ages 35+; and Interests: Renovation",
             spec={"geo_locations": {"regions": [{"key": "3886", "name": "Texas"}]}, "age_min": 35})
    remember(db, "meta", "custom", "sample-custom", "Past project inquiries", account=meta.account, size=2300,
             detail="Customer list")
    _seed_promotions(db, settings, sheet, campaign, lines, first)
    db.commit()


def _seed_promotions(db, settings, sheet, campaign, lines, published):
    """Automatic promotions for the Promotions tab: one held for a correction, one waiting to launch."""
    from ..models import Account, MediaJob
    from .models import PostPromotion, PromotionRule

    img = io.BytesIO()
    Image.new("RGB", (720, 720), (96, 128, 88)).save(img, format="JPEG")
    asset = ingest(db, settings, img.getvalue(), "sample-content-pending.jpg", rights="Owned by company",
                   tags={"sample": True})
    jobs = [("linkedin", "held", "The paid caption needs a call to action. Open its draft to correct it, then recheck."),
            ("x", "queued", "")]
    for platform, status, detail in jobs:
        post = draft(db, platform, campaign.name, [asset.id], sheet.id, commit=False)
        post.parts = [{"kind": "headline", "text": "Basement finish, before and after"}]
        post.caption = "Basement finish, before and after. Book a walkthrough."
        post.status, post.published_at = "published", datetime.combine(published, time(15))
        post.remote_id = f"sample-{platform}-post-pending"
        db.add(MediaJob(campaign_id=campaign.id, batch_key=f"sample:pending:{platform}", platform=platform,
                        brief={}, state="done", post_id=post.id))
        if db.get(Account, platform) is None:
            db.add(Account(platform=platform))
        line = lines[platform]
        db.add(PromotionRule(platform=platform, line_id=line.id, daily_cents=line.daily_cents, selection="published",
                             caption_mode="optimize", copy_brief="", enabled=True, revision=1, since=now()))
        db.flush()
        db.add(PostPromotion(source_id=post.id, source_digest="sample", variant="optimized", platform=platform,
                             revision=1, line_id=line.id, status=status, detail=detail))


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
            from .optimization.research import weekly_agent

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
                from social.ads.workspace.views import TABS

                for tab in TABS:
                    client.get("/admin/ads?tab=" + tab).raise_for_status()
                assert "$4,000.00" in client.get("/admin/ads?tab=monthly").text
                assert "Sample construction expo" in client.get("/admin/ads?tab=events").text
                assert "Design, construction and contracting firms" in client.get("/admin/ads?tab=campaigns").text
                lines_page = client.get("/admin/ads?tab=lines").text
                assert "Targeting on LinkedIn" in lines_page and "Remodelers in Texas" in lines_page
                print(
                    "Sample Ads workspace rendered with campaigns, qualified leads, allocation and event flights."
                )
        else:
            import uvicorn

            print(f"Sample Ads workspace: http://127.0.0.1:{args.port}/admin/ads", flush=True)
            uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
