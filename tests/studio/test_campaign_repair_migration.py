import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from social.db import uid
from social.models import MediaCampaign, MediaJob, RequestRecord, Transition
from social.publishing.pipeline import draft


def test_restore_unattended_campaign_repairs_only(db, post):
    campaign = MediaCampaign(name=post.campaign, brief={})
    db.add(campaign)
    db.flush()

    def attempt(previous=None, *, recurring=True, human=False, status="awaiting_review", ad=False):
        # Old workers set review_required on the replaced post and every replacement.
        row = draft(db, post.platform, campaign.name, post.asset_ids, post.facts_id, ad_only=ad, commit=False)
        row.status = status
        if status == "awaiting_review":
            db.add(Transition(post_id=row.id, from_status="checked", to_status=status,
                              actor="pipeline", reason="All checks passed; waiting for human review"))
        brief = {"workflow": "immediate"}
        if previous:
            brief["replaces"] = {"post_id": previous.id, "requested_by": "operator" if human else "pipeline"}
            if not human:
                brief["replaces"]["auto_attempt"] = 1
        job = MediaJob(campaign_id=campaign.id if recurring and not previous else None, state="complete",
                       brief=brief, batch_key=uid(), platform=row.platform, post_id=row.id)
        db.add(job)
        return row, job

    root, _ = attempt(status="failed")
    db.add(Transition(post_id=root.id, from_status="held", to_status="generated",
                      reason="Requested automated recheck", actor="operator"))
    first, _ = attempt(root, status="failed")
    waiting, repaired = attempt(first)
    waiting.approved_digest = "old-checked-content"
    pending_source, _ = attempt(status="held")
    pending = MediaJob(batch_key=uid(), platform=post.platform, state="running", brief={
        "workflow": "immediate", "replaces": {"post_id": pending_source.id, "requested_by": "pipeline", "auto_attempt": 2},
    })
    db.add(pending)
    held_root, _ = attempt(status="failed")
    held, _ = attempt(held_root, status="held")
    manual, _ = attempt(status="failed", recurring=False)
    revised, _ = attempt(status="failed")
    manual_version, _ = attempt(revised, human=True, status="failed")
    stopped, _ = attempt(status="failed")
    db.add(Transition(post_id=stopped.id, from_status="scheduled", to_status="awaiting_review",
                      reason="Stopped by user", actor="operator"))
    paid, _ = attempt(status="failed", ad=True)
    blocked = [attempt(source)[0] for source in (manual, manual_version, stopped, paid)]
    uncertain_root, _ = attempt(status="failed")
    uncertain, _ = attempt(uncertain_root)
    db.add(RequestRecord(post_id=uncertain.id, step="publish", state="pending", request={}, irreversible=True, dry_run=False))
    blocked.append(uncertain)
    edited_root, _ = attempt(status="failed")
    acted_on, _ = attempt(edited_root)
    db.add(Transition(post_id=acted_on.id, from_status="held", to_status="draft",
                      reason="Edited; approval invalidated", actor="operator"))
    blocked.append(acted_on)
    db.commit()

    migration = importlib.import_module("migrations.versions.d1af802b749c_automatic_campaign_repairs")
    for _ in range(2):
        with Operations.context(MigrationContext.configure(db.connection())):
            migration.upgrade()
        db.commit()
    db.expire_all()
    assert repaired.brief["workflow"] == pending.brief["workflow"] == "automatic"
    assert waiting.status == "generated" and not waiting.human_review_required
    assert not waiting.approved_digest and not waiting.human_approved_digest and not waiting.scheduled_at
    assert held.status == "held" and not held.human_review_required
    assert pending_source.status == "held" and pending_source.human_review_required
    assert all(p.status == "awaiting_review" and p.human_review_required for p in blocked)
    assert db.scalars(select(Transition.post_id).where(Transition.actor == "migration")).all() == [waiting.id]
