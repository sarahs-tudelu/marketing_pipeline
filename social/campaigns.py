"""Recurring campaign settings, scheduling changes and file imports."""

import hashlib
import json
from datetime import timedelta
from pathlib import Path

import yaml
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError

from .config import PLATFORMS
from .db import now
from .models import FactSheet, MediaCampaign, MediaJob
from .monitoring import event
from .studio.media_studio import CreativeBrief, check_real_media, validate_sources
from .studio.series import Series

# The Recurring campaign form's fields. The facts version is chosen for the whole file, and every campaign
# creates image or video posts on the automatic schedule.
FIELDS = {
    "campaign",
    "ad_only",
    "prompt",
    "operation",
    "platforms",
    "product",
    "kind",
    "rights",
    "owner",
    "reference_ids",
    "audio_reference_ids",
    "audio_prompt",
    "duration",
    "website",
    "interval_hours",
    "series",
}


def campaign_revision(campaign):
    data = json.dumps([campaign.id, campaign.name, campaign.brief], sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


def lock_campaign(db, campaign_id):
    """Serialize edits and batch planning. SQLite takes its write lock on the first update."""
    if db.get_bind().dialect.name == "sqlite":
        db.execute(update(MediaCampaign).where(MediaCampaign.id == campaign_id).values(name=MediaCampaign.name))
    return db.get(MediaCampaign, campaign_id, with_for_update=True, populate_existing=True)


def validate_campaign(db, settings, brief):
    if not brief.create_posts or brief.operation == "audio":
        raise ValueError("Recurring campaigns must create image/video posts")
    check_real_media(db, settings, brief, validate_sources(db, brief))


def update_campaign(db, campaign, brief):
    """Update a locked campaign. Existing jobs own their snapshots of the previous brief."""
    if series := campaign.brief.get("series"):
        Series.model_validate(series).validate_brief(brief)
    if brief.rights == "not_public" and campaign.brief.get("rights") != "not_public":
        from .publishing.delivery_privacy import restrict_private_posts
        from .publishing.human_review import lock_delivery

        lock_delivery(db)
        restrict_private_posts(db.connection(), campaign.id)
        db.expire_all()
    if brief.interval_hours != campaign.brief.get("interval_hours", 24):
        last_batch = db.scalar(select(func.max(MediaJob.created_at)).where(MediaJob.campaign_id == campaign.id))
        if last_batch:
            campaign.next_run_at = last_batch + timedelta(hours=brief.interval_hours)
    campaign.name = brief.campaign
    campaign.brief = campaign.brief | brief.model_dump()
    campaign.error = ""


def approved_facts(db, version=""):
    """The named facts version, or the newest non-demo one as the form preselects."""
    if version:
        sheet = db.scalar(select(FactSheet).where(FactSheet.version == version))
        if not sheet:
            raise ValueError(f"Facts version {version} isn't in the database. Import it under Approved facts first.")
    else:
        sheets = db.scalars(select(FactSheet).order_by(FactSheet.created_at.desc()))
        sheet = next((s for s in sheets if not s.document.get("demo_only")), None)
        if not sheet:
            raise ValueError("No approved non-demo facts version exists. Import one under Approved facts first.")
    if sheet.document.get("demo_only"):
        raise ValueError(f"Facts version {sheet.version} is demo-only; campaigns need approved facts.")
    return sheet


def _reason(exc):
    if isinstance(exc, ValidationError):
        return " ".join(
            f"{'.'.join(map(str, e['loc'])) + ': ' if e['loc'] else ''}"
            + str(e["msg"]).removeprefix("Value error, ").rstrip(".")
            + "."
            for e in exc.errors()[:3]
        )
    return str(exc)


def load_campaigns(path):
    """The file's facts version and its campaigns, each with the file's defaults filled in."""
    try:
        document = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"{path} isn't valid YAML: {exc}") from exc
    if not isinstance(document, dict):
        document = {"campaigns": None}
    defaults = document.get("defaults") or {}
    entries = document.get("campaigns")
    if not isinstance(defaults, dict) or not isinstance(entries, list) or not all(
        isinstance(e, dict) for e in entries
    ):
        raise ValueError(f"{path} needs a `campaigns:` list of briefs and optional `defaults:` fields")
    return str(document.get("facts_version") or ""), [defaults | entry for entry in entries]


def platform_ready(db, settings, platform):
    """Check one publishing account locally. A broken grant only excludes its own destination."""
    from .adapters import ADAPTERS
    from .connections import saved_pinterest_scope_error
    from .models import Account

    account = db.get(Account, platform)
    if (not account or account.paused or account.auth_error or not settings.wants_live(platform, account)
            or (account.expires_at and account.expires_at <= now())):
        return False
    try:
        return not saved_pinterest_scope_error(settings, account) and not ADAPTERS[platform](settings, db, None).dry
    except SQLAlchemyError:
        raise
    except Exception as exc:
        # An adapter can fail while opening credentials. Never log token material.
        event("campaign_connection_unavailable", platform=platform, error=type(exc).__name__)
        return False


def add_listed_platforms(db, settings, name, values):
    """Give a saved campaign the platforms its file entry lists and it lacks. Nothing else in it changes.

    The opt-in import adds only ready social accounts to an existing campaign. Run it again after connecting."""
    campaign_id = db.scalar(select(MediaCampaign.id).where(MediaCampaign.name == name).order_by(MediaCampaign.id))
    campaign = lock_campaign(db, campaign_id)
    listed = values.get("platforms")
    saved = list(campaign.brief.get("platforms") or [])
    missing = [p for p in listed if p not in saved] if isinstance(listed, list) else []
    if not missing:
        db.rollback()
        return {"campaign": name, "status": "exists"}
    ad_only = bool(campaign.brief.get("ad_only"))
    ready = [p for p in missing if p in PLATFORMS and (ad_only or platform_ready(db, settings, p))]
    waiting = [p for p in missing if p not in ready]
    result = {"campaign": name, "status": "exists", "id": campaign.id}
    if ready:
        try:
            brief = CreativeBrief.model_validate(
                campaign.brief | {"platforms": [*saved, *ready]}, context={"stored": True}
            )
            validate_campaign(db, settings, brief)
        except ValueError as exc:
            db.rollback()
            return {"campaign": name, "status": "failed", "reason": _reason(exc)}
        campaign.brief = campaign.brief | {"platforms": brief.platforms}
        campaign.error = ""
        db.commit()
        result |= {"status": "updated", "added_platforms": ready}
    else:
        db.rollback()
    if waiting:
        result["not_added"] = {p: "not live, connected and unpaused yet" for p in waiting}
    return result


def import_campaigns(db, settings, path, *, add_platforms=False, account=None):
    """Save each campaign in the file that passes the form's checks; existing names are left unchanged.

    With add_platforms, a saved campaign also gets the platforms its entry lists and it lacks."""
    version, entries = load_campaigns(path)
    sheet = approved_facts(db, version)
    existing = set(db.scalars(select(MediaCampaign.name)))
    results = []
    for values in entries:
        name = str(values.get("campaign", "")).strip()
        series_id = values["series"].get("id") if isinstance(values.get("series"), dict) else None
        if isinstance(series_id, str):
            # A renamed series still owns its position. Serialize template imports with
            # each other so repeated clicks can't create another copy starting at 01.
            from .publishing.human_review import lock_delivery

            lock_delivery(db)
            saved_name = db.scalar(select(MediaCampaign.name).where(
                MediaCampaign.brief[("series", "id")].as_string() == series_id
            ))
            if saved_name:
                name = saved_name
                existing.add(name)
            if name in existing:
                db.rollback()
        if name in existing:
            results.append(add_listed_platforms(db, settings, name, values) if add_platforms
                           else {"campaign": name, "status": "exists"})
            continue
        try:
            if unknown := sorted(set(values) - FIELDS):
                raise ValueError(f"Unknown fields: {', '.join(unknown)}")
            series = Series.model_validate(values.pop("series")) if "series" in values else None
            chosen = sheet
            if series_id == "tulia-mini" and not version:
                from .studio.tulia_facts import with_tulia_facts

                chosen = with_tulia_facts(db, sheet)
            brief = CreativeBrief(**values, facts_id=chosen.id, create_posts=True, workflow="automatic")
            validate_campaign(db, settings, brief)
            if series:
                series.validate_brief(brief)
        except ValueError as exc:
            db.rollback()
            results.append({"campaign": name, "status": "failed", "reason": _reason(exc)})
            continue
        saved = brief.model_dump() | (account or {})
        if series:
            saved["series"] = series.model_dump()
        campaign = MediaCampaign(name=brief.campaign, brief=saved, enabled=False)
        db.add(campaign)
        db.commit()
        existing.add(name)
        results.append({"campaign": name, "status": "created", "id": campaign.id})
    return {"facts_version": sheet.version, "campaigns": results}
