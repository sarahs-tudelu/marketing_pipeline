"""Human decisions bind to the exact media, caption, facts and usage permissions."""

from sqlalchemy import select, update

from ..facts import content_digest
from ..models import Account, Control, RequestRecord
from ..storage import load_assets
from .delivery_privacy import requires_simulation
from .lifecycle import lock_post, transition

UNPUBLISHED_STATES = frozenset({"draft", "generated", "held", "awaiting_review", "approved", "scheduled"})


def delivery_reported(post):
    return bool(post.remote_id or post.published_at or post.live_url or post.error.startswith("ambiguous:"))


def possible_delivery_requests():
    return select(RequestRecord.post_id).where(
        RequestRecord.irreversible.is_(True) | RequestRecord.step.in_(["publish", "inbox-init"]),
        RequestRecord.state.not_in(["rejected", "retryable"]),
    )


def human_approval_current(db, post):
    return not post.human_review_required or (
        bool(post.human_approved_digest)
        and post.human_approved_digest == content_digest(post, load_assets(db, post.asset_ids))
    )


def lock_delivery(db):
    # Same lock order as the scheduler and publisher: control first, then post.
    db.execute(update(Control).where(Control.id == 1).values(revision=Control.revision + 1))


def require_unpublished(db, post):
    if post.status not in UNPUBLISHED_STATES:
        raise ValueError("This post has started delivery or is closed; it cannot be stopped or deleted here.")
    if delivery_reported(post):
        raise ValueError("Delivery may have started. Reconcile the platform result before changing this post.")
    if db.scalar(possible_delivery_requests().where(RequestRecord.post_id == post.id).limit(1)):
        raise ValueError("Delivery may have started. Reconcile its request record before changing this post.")


def require_no_replacement(db, post):
    from social.studio.editing.clip_replace import replacement

    if replacement(db, post):
        raise ValueError("A replacement is already in progress. Review that result, or cancel its generation first.")


def approve(db, settings, post, actor, reviewed_digest, *, anyway=False, note=""):
    from social.ads.platforms import PAID_ONLY
    from social.ads.switches import ACTOR

    from .editorial import REVIEW_STATES
    from .gate import run_gate

    lock_post(db, post)
    db.refresh(post, None if anyway else ["simulation_only"])
    post.simulation_only = requires_simulation(db, post)
    if anyway:
        if not actor or actor == ACTOR:
            raise ValueError("Approve anyway requires an administrator.")
        if post.status not in REVIEW_STATES or not post.caption.strip():
            raise ValueError("Approve anyway requires an unpublished post with a finished caption.")
    elif post.status != "awaiting_review":
        raise ValueError("Run the automated checks first, then review the completed media and caption.")
    require_unpublished(db, post)
    require_no_replacement(db, post)
    assets = load_assets(db, post.asset_ids)
    if not assets or None in assets or not reviewed_digest or reviewed_digest != content_digest(post, assets):
        raise ValueError("This post changed since you opened it. Refresh and review the current media and caption.")

    # The record says who asked: a person, or Studio where administrators allow it.
    if anyway:
        post.human_review_required = True
        post.human_approved_digest = post.approved_digest = ""
    if post.status != "generated":
        reason = "Human requested approval; rerunning checks"
        if actor == ACTOR:
            reason = "Studio requested approval, as administrators allow; rerunning checks"
        elif anyway:
            reason = "Administrator requested Approve anyway"
        transition(db, post, "generated", reason, actor)
    live = (settings.ai_mode == "live" if post.ad_only and post.platform in PAID_ONLY
            else settings.wants_live(post.platform, db.get(Account, post.platform)))
    return run_gate(db, settings, post, human_actor=actor, live=not post.simulation_only and live,
                    editorial_note=" ".join(note.split())[:500] if anyway else None)


def stop(db, post, actor):
    lock_delivery(db)
    lock_post(db, post)
    require_unpublished(db, post)
    if post.status not in {"approved", "scheduled"}:
        raise ValueError("Only approved or scheduled posts need delivery stopped.")
    post.human_review_required, post.human_approved_digest = True, ""
    post.scheduled_at, post.next_attempt_at = None, None
    transition(db, post, "awaiting_review", "Stopped by user before scheduled delivery; human approval required to resume", actor)
    db.commit()
