"""Administrator acceptance of editorial findings on one reviewed post version."""

from sqlalchemy import select

from ..facts import content_digest
from ..models import CheckResult, Transition

REVIEW_STATES = {"draft", "generated", "held", "awaiting_review"}
EDITORIAL = {"model_review", "vision_review", "audio_review", "duplicates", "video_finish"}


def can_accept(check):
    """A missing review, a restored repost source or an explicit brand ban is not a warning."""
    details = check.details or {}
    if check.name not in EDITORIAL or "error_type" in details:
        return False
    if check.name == "duplicates":
        return all(item.get("state") == "unavailable" for item in details.get("repost_sources", []))
    if check.name == "audio_review":
        return not details.get("errors") and not details.get("banned_phrases")
    return True


def _approval_id(db, post):
    # Stopping and approving normally must supersede an exception even for identical content.
    return db.scalar(select(Transition.id).where(
        Transition.post_id == post.id, Transition.to_status == "approved",
    ).order_by(Transition.id.desc()).limit(1))


def _accept(checks, decision):
    # Annotate only this new check run. Keep the automated verdict and all findings visible.
    for check in checks:
        if not check.passed and check.name in decision["scope"] and can_accept(check):
            check.details = check.details | {
                "automated_passed": False,
                "admin_approval": {"by": decision["by"], "approval_id": decision["approval_id"]},
            }
            check.passed = True


def record(db, post, checks, actor, note, live):
    decision = {
        "approval_id": _approval_id(db, post), "by": actor, "note": note,
        "digest": post.approved_digest, "live": live, "ad_only": post.ad_only,
        "scope": sorted(EDITORIAL), "accepted": [c.name for c in checks if not c.passed],
    }
    _accept(checks, decision)
    db.add(CheckResult(
        post_id=post.id, run_id=checks[0].run_id, name="editorial_approval", passed=True, details=decision,
    ))


def apply_at_delivery(db, post, assets, checks, live):
    """A decision travels only to the approved post's own delivery or ad creative recheck."""
    if post.status != ("approved" if post.ad_only else "publishing"):
        return
    if not post.human_approved_digest or post.human_approved_digest != post.approved_digest:
        return
    if not any(not c.passed and can_accept(c) for c in checks):
        return
    decision = db.scalar(select(CheckResult.details).where(
        CheckResult.post_id == post.id, CheckResult.name == "editorial_approval",
    ).order_by(CheckResult.id.desc()).limit(1))
    if (decision and decision["live"] == live and decision["ad_only"] == post.ad_only
            and decision["digest"] == post.approved_digest == content_digest(post, assets)
            and decision["approval_id"] == _approval_id(db, post)):
        _accept(checks, decision)
