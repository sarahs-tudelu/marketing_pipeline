"""Turn an advertising line off or back on from Studio, on its ad platform.

Off pauses the line where it runs: the ad set, ad group or campaign the line is registered with. Its
ads and budget are kept. On resumes it with the same budget. Each change is recorded before it is
sent and confirmed by reading the line back, like a budget change.
"""

from ..models import Account, Control
from . import limits
from .data import audit, locked_policy, require_registered
from .models import AdLine
from .providers import AdsAPI

OFF_UNCONFIRMED = "The ad platform didn't confirm the line is off. Check it in the ad account."
ON_UNCONFIRMED = "The ad platform didn't confirm the line is on. Check it in the ad account."


def access(db, settings, state, line):
    """Why Studio can't change this line on its platform now. Empty when it can."""
    if not (settings.ads_enabled and settings.ads_writes_enabled):
        return "Ad writes are off in this Studio, so turn the line on or off in the ad platform."
    if state.killed or db.get(Control, 1).killed:
        return "Ad changes are stopped. Resume them before turning a line on or off."
    if line.platform == "youtube":
        return "Manage Video campaigns in Google Ads."
    return ""


def can_resume(line):
    """Whether Studio knows how to turn this line's platform object back on."""
    return (line.network in {"meta", "linkedin", "x", "tiktok", "pinterest", "google", "chatgpt", "reddit"}
            and line.platform != "youtube" and line.daily_cents > 0)


def can_switch(line):
    """Whether Studio turns this line off and on. Video campaigns are managed in Google Ads and read daily."""
    return line.deleted_at is None and line.platform != "youtube"


def current(db, key):
    state = locked_policy(db)
    line = db.get(AdLine, key, populate_existing=True)
    if line is None:
        raise ValueError("This Ads workspace record could not be found.")
    require_registered(db, line)
    return state, line


def turn_off(db, settings, client, key, actor):
    """Pause a line on its ad platform. It stops spending and keeps its ads and budget."""
    state, line = current(db, key)
    if not line.active:
        raise ValueError("Studio already shows this line as off.")
    if issue := access(db, settings, state, line):
        raise ValueError(issue)
    api = AdsAPI(db, settings, line, client)
    before = api.budget(line)
    if before == 0:
        # Already paused there, by a person or by the platform. Studio's record catches up.
        line.active = False
        audit(db, actor, "line_off", key, {"before": 0, "found_off": True})
        db.commit()
        return line
    audit(db, actor, "line_off_claim", key, {"before": before})
    db.commit()  # Recorded before the request, so an unanswered one is checked, never assumed.
    try:
        state, line = current(db, key)
        if access(db, settings, state, line):
            raise ValueError("Approval changed.")
        api.set_budget(line, 0)
        if api.budget(line) != 0:
            raise ValueError("Provider did not confirm the pause.")
        line.active = False
        audit(db, actor, "line_off", key, {"before": before})
        db.commit()
    except Exception:
        db.rollback()
        audit(db, actor, "line_off_unverified", key)
        db.commit()
        raise ValueError(OFF_UNCONFIRMED) from None
    return line


def turn_on(db, settings, client, key, actor, today):
    """Resume a line Studio shows as off, with the budget it had. Its ads start spending again.

    Returns False when the line was already on at its platform and only Studio's record changed.
    """
    state, line = current(db, key)
    if line.active:
        raise ValueError("Studio already shows this line as on.")
    if issue := access(db, settings, state, line):
        raise ValueError(issue)
    account = db.get(Account, line.platform, populate_existing=True)
    if account and account.paused:
        raise ValueError("This platform is paused in Studio. Resume it before turning its lines on.")
    if reason := limits.stop_reason(db, line, today):
        # The daily limit check would pause it again.
        raise ValueError(reason + " Studio would turn this line off again, so it stays off.")
    if not line.daily_cents:
        raise ValueError("Studio holds no daily budget for this line, so it can't resume it. Turn it on in the ad "
                         "platform; the weekly plan sets its budget.")
    api = AdsAPI(db, settings, line, client)
    if api.budget(line) == line.daily_cents:
        # Already on there: someone turned it on in the ad platform. Studio's record catches up.
        line.active = True
        audit(db, actor, "line_on", key, {"daily_cents": line.daily_cents, "found_on": True})
        db.commit()
        return False
    if not can_resume(line):
        raise ValueError("Studio can't turn this platform's lines on. Turn the line on in the ad platform, then "
                         "choose Turn on here so Studio records it.")
    if api.budget(line, include_paused=True) != line.daily_cents:
        raise ValueError("The line's budget in the ad account differs from Studio's. Check it before turning it on.")
    audit(db, actor, "line_on_claim", key, {"daily_cents": line.daily_cents})
    db.commit()
    try:
        state, line = current(db, key)
        if access(db, settings, state, line) or line.active:
            raise ValueError("Approval changed.")
        api.resume(line)
        if api.budget(line, require_active=True) != line.daily_cents:
            raise ValueError("Provider did not confirm the line is on.")
        line.active = True
        audit(db, actor, "line_on", key, {"daily_cents": line.daily_cents})
        db.commit()
    except Exception:
        db.rollback()
        audit(db, actor, "line_on_unverified", key)
        db.commit()
        raise ValueError(ON_UNCONFIRMED) from None
    return True
