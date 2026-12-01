"""Read the existing Tudelu CRM using the current Studio administrator session."""

import re
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from ..config import validate_crm_access
from ..db import now
from .data import LeadBatch, LeadInput, import_leads, locked_policy
from .models import AdLead


def sync_session(db, settings, cookie, pipeline_id, stage_ids, actor, client):
    if (
        settings.auth_mode != "crm"
        or not cookie
        or not re.fullmatch(r"[A-Za-z0-9._~-]{1,4096}", cookie)
        or pipeline_id <= 0
        or not stage_ids
        or any(s <= 0 for s in stage_ids)
    ):
        raise ValueError("Sign into Studio through Tudelu CRM and select the qualified pipeline and stages.")
    validate_crm_access(settings.crm_access_url, settings.crm_session_cookie)
    url = settings.crm_access_url.removesuffix("/auth/social-studio/access") + "/leads"
    seen, leads = set(), []
    total = None
    for page in range(1, 1001):
        resp = client.get(
            url,
            params={"page": page, "pageSize": 100, "pipelineId": pipeline_id},
            headers={"Cookie": settings.crm_session_cookie + "=" + cookie},
            follow_redirects=False,
        )
        if not resp.is_success:
            raise ValueError(f"Tudelu CRM lead access returned HTTP {resp.status_code}.")
        data = resp.json()
        if total is None:
            total = data["total"]
        if data["total"] != total or data["page"] != page:
            raise ValueError("CRM records changed during the scan. Refresh to retry.")
        for row in data["data"]:
            if row["id"] in seen or row["pipelineId"] != pipeline_id:
                raise ValueError("CRM returned an inconsistent lead page.")
            seen.add(row["id"])
            if "publicIntake" not in row:
                raise ValueError("CRM lead attribution is unavailable in this response.")
            receipt = row["publicIntake"] or {}
            attrs = receipt.get("attribution") or {}
            if not receipt.get("acceptedLeadId"):
                continue
            consent = attrs.get("adStorage") == attrs.get("adUserData") == "granted"
            leads.append(
                LeadInput(
                    id="tudelu-" + receipt["acceptedLeadId"],
                    day=receipt["acceptedAt"][:10],
                    updated_at=row["updatedAt"],
                    qualified=bool(row.get("isActive", True) and row["stageId"] in stage_ids and consent),
                    **{
                        k: (attrs.get(k) or "") if consent else ""
                        for k in ("utm_source", "utm_medium", "utm_campaign", "utm_content")
                    },
                )
            )
        if len(seen) == total:
            break
        if not data["data"] or page >= data["totalPages"]:
            raise ValueError("CRM lead scan is incomplete.")
    else:
        raise ValueError("CRM lead page limit reached.")
    locked_policy(db)
    # A full snapshot handles withdrawal, deletions and moves out of the selected pipeline.
    prefix = "tudelu-"
    present = {item.id for item in leads}
    for old in db.scalars(select(AdLead).where(AdLead.id.startswith(prefix))):
        if old.id not in present:
            db.delete(old)
    count = import_leads(
        db, LeadBatch(through=now().date() - timedelta(days=1), leads=leads), actor, reclassify=True
    )
    from .data import audit

    audit(db, actor, "crm_qualification", "tudelu", {"pipeline": pipeline_id, "stages": sorted(stage_ids)})
    return count


def stage_choices(settings, cookie, client):
    if settings.auth_mode != "crm" or not cookie or not re.fullmatch(r"[A-Za-z0-9._~-]{1,4096}", cookie):
        raise ValueError("Sign into Studio through Tudelu CRM to load lead stages.")
    validate_crm_access(settings.crm_access_url, settings.crm_session_cookie)
    url = settings.crm_access_url.removesuffix("/auth/social-studio/access") + "/pipelines"
    response = client.get(
        url,
        params={"audience": "lead", "isActive": "true"},
        headers={"Cookie": settings.crm_session_cookie + "=" + cookie},
        follow_redirects=False,
    )
    if not response.is_success:
        raise ValueError(f"Tudelu CRM pipeline access returned HTTP {response.status_code}.")
    return [
        {
            "id": int(row["id"]),
            "name": row["name"],
            "stages": [{"id": int(s["id"]), "name": s["name"]} for s in row["stages"]],
        }
        for row in response.json()
        if row.get("audience") == "lead" and row.get("isActive", True)
    ]


def sync_feed(db, settings, client):
    url = urlsplit(settings.ads_crm_feed_url)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
        raise ValueError("Set the approved CRM HTTPS export URL.")
    token = settings.ads_crm_feed_token.get_secret_value()
    if not token:
        raise ValueError("Configure the CRM export service credential.")
    response = client.get(url.geturl(), headers={"Authorization": "Bearer " + token}, follow_redirects=False)
    if not response.is_success:
        raise ValueError(f"CRM feed returned HTTP {response.status_code}.")
    return import_leads(db, LeadBatch.model_validate(response.json()), "crm-feed")


def client():
    return httpx.Client(timeout=20, follow_redirects=False, trust_env=False)
