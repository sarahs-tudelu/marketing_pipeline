"""Tudelu website receipts. Source IDs come from the link, never from customer identity."""

import hashlib
import secrets
from datetime import datetime, time, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import UUID4, AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select

from ..ads.data import Identifier, locked_policy, utc
from ..ads.models import AdCreative, AdLine, WebsiteOutcome
from ..db import now
from ..models import Post
from ..publishing.delivery_privacy import requires_simulation
from ..web.dependencies import DB, mutation

PATH = "/api/website/outcomes"
router = APIRouter()
KINDS = ("plan_quote", "project_inquiry", "consultation", "email", "shop_purchase", "email_click")


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["plan_quote", "project_inquiry", "consultation", "shop_purchase", "email_click"]
    receipt: str = Field(pattern="^[a-f0-9]{64}$")
    click_id: UUID4
    clicked_at: AwareDatetime
    completed_at: AwareDatetime
    utm_source: Identifier
    utm_medium: Literal["organic_social", "paid_social"]
    utm_campaign: Identifier
    utm_content: Identifier
    adStorage: Literal["granted"]
    adUserData: Literal["granted"]
    amount_cents: int | None = Field(default=None, strict=True, gt=0, le=2_000_000_000)
    currency: Literal["USD"] | None = None

    @model_validator(mode="after")
    def validate_receipt(self):
        if self.kind == "shop_purchase":
            if self.amount_cents is None or self.currency != "USD":
                raise ValueError("A paid Shop Designs order needs its USD total.")
        elif self.amount_cents is not None or self.currency is not None:
            raise ValueError("Only a purchase carries a value.")
        click, completed = utc(self.clicked_at), utc(self.completed_at)
        if not click <= completed <= click + timedelta(days=30) or completed > now() + timedelta(minutes=5):
            raise ValueError("Invalid click or completion time.")
        return self


def authorized(settings, request):
    token = settings.website_events_token.get_secret_value()
    return len(token) >= 32 and secrets.compare_digest(
        request.headers.get("authorization", "").encode(), ("Bearer " + token).encode()
    )


def source(db, event):
    if event.utm_medium == "organic_social":
        post = db.get(Post, event.utm_content)
        if (not post or post.ad_only or post.dry_run or post.platform != event.utm_source
                or event.utm_campaign != "studio" or not post.published_at
                or post.published_at > utc(event.clicked_at) + timedelta(minutes=5)):
            return None
        creative = None
    else:
        creative = db.get(AdCreative, event.utm_content)
        if not creative or creative.line_id != event.utm_campaign or not creative.remote_id:
            return None
        line = db.get(AdLine, creative.line_id)
        if not line or line.platform != event.utm_source:
            return None
        post = db.get(Post, creative.post_id)
        # Paid-only drafts have no organic delivery. Their proof of placement is the advertiser ID.
        if not post or (not post.ad_only and post.dry_run):
            return None
    if requires_simulation(db, post):
        return None
    return post.id, creative.id if creative else None


@router.post(PATH)
def receive(event: Receipt, db: DB):
    # Use the same cross-worker lock as CRM imports for first-write-wins on both supported databases.
    locked_policy(db)
    key = (event.kind, event.receipt)
    if db.get(WebsiteOutcome, key):
        return {"recorded": False}
    ids = source(db, event)
    if not ids:
        raise HTTPException(422, "Unknown Studio delivery.")
    post_id, creative_id = ids
    click_id = str(event.click_id)
    clicked_at = utc(event.clicked_at)
    prior = db.scalar(select(WebsiteOutcome).where(WebsiteOutcome.click_id == click_id).limit(1))
    if prior and (prior.post_id, prior.creative_id, prior.clicked_at) != (post_id, creative_id, clicked_at):
        raise HTTPException(409, "This visit already belongs to a different link.")
    db.add(WebsiteOutcome(
        kind=event.kind, receipt=event.receipt, click_id=click_id, clicked_at=clicked_at,
        completed_at=utc(event.completed_at), post_id=post_id, creative_id=creative_id,
        amount_cents=event.amount_cents,
    ))
    db.commit()
    return {"recorded": True}


@router.post("/forms/website/confirm-email", dependencies=mutation)
def confirm_email(db: DB, reference: UUID = Form(...)):
    # The team enters only the reference from a received message. Never take a mailbox or subject.
    digest = hashlib.sha256(f"email_click:{reference}".encode()).hexdigest()
    locked_policy(db)
    click = db.get(WebsiteOutcome, ("email_click", digest))
    if not click:
        raise HTTPException(404, "No tracked email click for this reference.")
    if not db.get(WebsiteOutcome, ("email", digest)):
        completed = now()
        if completed - click.clicked_at > timedelta(days=30):
            raise HTTPException(422, "This reference is outside the 30-day window.")
        db.add(WebsiteOutcome(
            kind="email", receipt=digest, click_id=click.click_id, clicked_at=click.clicked_at,
            completed_at=completed, post_id=click.post_id, creative_id=click.creative_id,
        ))
        db.commit()
    return RedirectResponse("/admin/analytics#website-outcomes", status_code=303)


def report(db, start, end, *, paid=False):
    """Use completion dates so a new purchase from an older post is still visible."""
    outcome = WebsiteOutcome
    query = (
        select(Post, AdCreative, AdLine, outcome.kind, func.count(), func.sum(outcome.amount_cents))
        .join_from(outcome, Post, Post.id == outcome.post_id)
        .outerjoin(AdCreative, AdCreative.id == outcome.creative_id)
        .outerjoin(AdLine, AdLine.id == AdCreative.line_id)
        .where(outcome.completed_at >= datetime.combine(start, time.min),
               outcome.completed_at < datetime.combine(end + timedelta(days=1), time.min))
        .group_by(Post.id, AdCreative.id, AdLine.id, outcome.kind)
        .order_by(func.max(outcome.completed_at).desc(), Post.id)
    )
    if paid:
        query = query.where(outcome.creative_id.is_not(None))
    rows = {}
    totals = dict.fromkeys((*KINDS, "amount_cents"), 0)
    for post, creative, line, kind, count, cents in db.execute(query):
        key = (post.id, creative.id if creative else None)
        if key not in rows:
            rows[key] = dict.fromkeys(totals, 0) | {
                "post": post, "creative": creative, "platform": line.platform if line else post.platform,
                "source_id": (post.style_tags or {}).get("source_post_id") if post.ad_only else None,
            }
        for item in (rows[key], totals):
            item[kind] += count
            item["amount_cents"] += cents or 0
    return {"rows": list(rows.values()), "totals": totals, "start": start, "end": end}
