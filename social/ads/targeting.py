"""What each ad platform targets: read an ad account's audiences and its lines' targeting, look up the
platform's targeting options, and create paused test lines for experiments.

Studio reads targeting on every platform in NETWORKS: who a line reaches, where, where its ads appear and
when they run. It creates test lines on those in CREATES. A new line copies a registered line's campaign,
bidding and placements and replaces only who it reaches or where. On X it is a new paused campaign holding
one line item; on Google and ChatGPT a new paused campaign holding copies of the campaign's ad groups;
elsewhere a paused ad set, campaign or ad group with its own daily budget. It is read back and registered
inactive. A person turns it on, while it holds no ads, before it can carry an arm.
"""

import hashlib
import json
from datetime import datetime, timedelta

from sqlalchemy import select

from ..db import now
from ..models import Account, Control
from .audiences import label, listed
from .data import LineInput, audit, locked_policy, policy, register
from .models import AdAccountSync, AdExperiment, AdLine, AdLineRequest, AdTarget
from .promotions import linkedin
from .providers import AdsAPI
from .switches import on
from .targeting_providers.chatgpt import (
    chatgpt_account,
    chatgpt_build,
    chatgpt_holds_ads,
    chatgpt_search,
    chatgpt_stored,
)
from .targeting_providers.criteria import (
    ACCOUNT_KINDS,
    CREATES,
    HOURS,
    KINDS,
    NAMES,
    NETWORKS,
    WEEKLY_LINES,
    LineSpec,  # noqa: F401
    Refused,
    accounts,
    chosen_placements,
    network_of,
    placement_options,
)
from .targeting_providers.google import google_account, google_search
from .targeting_providers.google_lines import google_build, google_holds_ads, google_stored
from .targeting_providers.linkedin import (
    criteria_urns,
    linkedin_account,
    linkedin_create,
    linkedin_described,
    linkedin_names,
    linkedin_search,
    linkedin_targeting,
)
from .targeting_providers.meta import (
    meta_account,
    meta_atoms,
    meta_create,
    meta_described,
    meta_line,
    meta_placed,
    meta_search,
    meta_targeting,
)
from .targeting_providers.microsoft import microsoft_account, microsoft_search
from .targeting_providers.pinterest import (
    pinterest_account,
    pinterest_build,
    pinterest_holds_ads,
    pinterest_search,
    pinterest_stored,
)
from .targeting_providers.reddit import (
    reddit_account,
    reddit_build,
    reddit_holds_ads,
    reddit_search,
    reddit_stored,
)
from .targeting_providers.tiktok import (
    tiktok_account,
    tiktok_build,
    tiktok_holds_ads,
    tiktok_search,
    tiktok_stored,
)
from .targeting_providers.x import x_account, x_build, x_holds_ads, x_search, x_stored

# How Studio reads each network's targeting and searches its catalogue.
READERS = {"meta": meta_account, "linkedin": linkedin_account, "pinterest": pinterest_account, "x": x_account,
           "tiktok": tiktok_account, "google": google_account, "microsoft": microsoft_account,
           "reddit": reddit_account, "chatgpt": chatgpt_account}
SEARCHES = {
    "meta": lambda api, line, kind, query: meta_search(api, line.account, kind, query),
    "linkedin": lambda api, line, kind, query: linkedin_search(api, kind, query),
    "pinterest": pinterest_search, "x": x_search, "tiktok": tiktok_search, "google": google_search,
    "microsoft": microsoft_search, "reddit": reddit_search, "chatgpt": chatgpt_search,
}
# How Studio builds a test line on each network beyond Meta and LinkedIn, reads it back, and checks it holds no ads.
BUILDERS = {"x": x_build, "tiktok": tiktok_build, "pinterest": pinterest_build, "google": google_build,
            "chatgpt": chatgpt_build, "reddit": reddit_build}
READ_BACK = {"x": x_stored, "tiktok": tiktok_stored, "pinterest": pinterest_stored, "google": google_stored,
             "chatgpt": chatgpt_stored, "reddit": reddit_stored}
HOLDS_ADS = {"x": x_holds_ads, "tiktok": tiktok_holds_ads, "pinterest": pinterest_holds_ads,
             "google": google_holds_ads, "chatgpt": chatgpt_holds_ads, "reddit": reddit_holds_ads}


def remember(db, network, kind, remote_id, name, *, account="", detail="", size=None, spec=None, usable=True,
             seen=None):
    """Keep one audience or catalogue option the platform described."""
    remote_id = str(remote_id)
    row = db.scalar(select(AdTarget).where(AdTarget.network == network, AdTarget.account == account,
                                           AdTarget.kind == kind, AdTarget.remote_id == remote_id))
    if row is None:
        row = AdTarget(network=network, account=account, kind=kind, remote_id=remote_id)
        db.add(row)
    row.name, row.detail = " ".join(str(name or remote_id).split())[:300], " ".join(str(detail or "").split())[:300]
    # A worldwide interest can outgrow a 32-bit count.
    row.size = min(int(size), 2_000_000_000) if isinstance(size, (int, float)) and size > 0 else None
    row.spec, row.usable, row.seen_at = spec or {}, bool(usable), seen or now()
    db.flush()
    return row


# Reading and searching


def sync_account(db, settings, lines, client):
    """Read what one ad account's lines target and the audiences it holds.

    A part the platform won't share is recorded on the account and leaves what was read before in place.
    """
    network, account = lines[0].network, lines[0].account
    started = now()
    try:
        api = AdsAPI(db, settings, lines[0], client)
        found = READERS[network](db, api, lines)
    except ValueError as exc:
        found = {"lines": {}, "audiences": {}, "options": [], "problems": [str(exc)]}
    except (TypeError, KeyError, AttributeError, IndexError):
        found = {"lines": {}, "audiences": {}, "options": [], "problems": [
            f"{NAMES[network]} answered in a form Studio didn't expect, so nothing was read this time."]}
    locked_policy(db)
    for line in lines:
        if line.id in found["lines"]:
            line.targeting = found["lines"][line.id] | {"read_at": started.isoformat(timespec="seconds")}
    for kind, rows in found["audiences"].items():
        current = {remember(db, network, kind, account=account, seen=started, **row).id for row in rows}
        for gone in db.scalars(select(AdTarget).where(AdTarget.network == network, AdTarget.account == account,
                                                      AdTarget.kind == kind)):
            if gone.id not in current:
                db.delete(gone)
    for option in found["options"]:
        remember(db, network, seen=started, **option)
    sync = db.get(AdAccountSync, (network, account))
    if sync is None:
        sync = AdAccountSync(network=network, account=account, error="", list_error="")
        db.add(sync)
    sync.audiences_at, sync.audiences_error = started, " ".join(found["problems"])[:1500]
    db.commit()
    return found["problems"]


def search(db, settings, client, platform, kind, query):
    """Look up options in a platform's targeting catalogue, and keep the ones it returns."""
    network = network_of(platform)
    if network not in SEARCHES or kind not in KINDS.get(network, ()):
        raise ValueError("Search one of these platforms for one of its kinds: "
                         + "; ".join(f"{NAMES[n]}: {', '.join(KINDS[n])}" for n in SEARCHES) + ".")
    registered = [line for (found, _), lines in accounts(db).items() if found == network for line in lines]
    if not registered:
        raise ValueError(f"Register a {NAMES[network]} advertising line first.")
    line = registered[0]
    query = " ".join(str(query or "").split())[:100]
    api = AdsAPI(db, settings, line, client)
    rows = SEARCHES[network](api, line, kind, query)
    locked_policy(db)
    seen = now()
    return [remember(db, network, seen=seen, **row) for row in rows[:25]]


def overview(db, settings, platform, today):
    """What the weekly review can build a test line from on one platform."""
    network = network_of(platform)
    if network not in NETWORKS:
        raise ValueError("Studio doesn't read targeting on this platform. Use recommend_targeting to ask an "
                         "administrator for the test line.")
    state = policy(db)
    lines = [line for (found, _), rows in accounts(db).items() if found == network for line in rows]
    held = db.scalars(select(AdTarget).where(AdTarget.network == network, AdTarget.kind.in_(ACCOUNT_KINDS),
                                             AdTarget.account.in_({line.account for line in lines}))
                      .order_by(AdTarget.kind, AdTarget.name)).all()
    blocked = writable(db, settings, state, lines[0].platform, today) if lines else "No line is registered here."
    if network not in CREATES or platform == "youtube":
        blocked = (f"Studio reads targeting on {NAMES[network] if platform != 'youtube' else 'YouTube'} but doesn't "
                   "create lines there. Use recommend_targeting to ask an administrator for the test line.")
    elif not on(db, "agent_test_lines", state):
        blocked = "Administrators have turned off creating test lines."
    return {
        "lines": [
            {"line": line.id, "platform": line.platform, "pool": line.pool, "active": line.active,
             "audience": line.audience, "location": line.location, "daily_cents": line.daily_cents,
             "targets": (line.targeting or {}).get("summary"), "notes": (line.targeting or {}).get("notes", [])}
            for line in lines
        ],
        "saved_audiences": [{"ref": t.id, "name": t.name, "people": t.size, "targets": t.detail}
                            for t in held if t.kind == "saved"],
        "custom_audiences": [{"ref": t.id, "name": t.name, "type": t.detail, "people": t.size, "usable": t.usable}
                             for t in held if t.kind == "custom"],
        "search_kinds": list(KINDS.get(network, ())) if network in SEARCHES else [],
        # Where a created line's ads can show, and whether its days and hours can be set
        "placement_options": placement_options(platform) if network in CREATES else {},
        "can_set_hours": network in HOURS,
        "can_create_lines": not blocked,
        "why_not": blocked,
        "max_daily_cents": state.monthly_cents * state.reserve_percent // 100 // 28,
        "unread": [sync.audiences_error for (found, account) in accounts(db) if found == network
                   if (sync := db.get(AdAccountSync, (found, account))) and sync.audiences_error],
    }


# Creating and turning on


def writable(db, settings, state, platform, today):
    """Why Studio can't create or turn on a line now. Empty when it can."""
    if not (settings.ads_enabled and settings.ads_writes_enabled):
        return "Ad writes are off in this Studio."
    if state.mode != "managed" or not state.started or today < state.started + timedelta(days=14):
        return "Creating lines needs the managed rollout, after 14 days of recommendations."
    account = db.get(Account, platform, populate_existing=True)
    if state.killed or db.get(Control, 1).killed or account is None or account.paused:
        return "Ad changes are stopped or this platform is paused."
    return ""


def chosen(db, line, spec):
    """The audiences and options a request names, each one read from this line's platform."""
    def rows(refs, kinds, what):
        found = [db.get(AdTarget, ref) for ref in refs]
        if any(t is None or t.network != line.network or t.account not in ("", line.account)
               or t.kind not in kinds or not t.usable for t in found):
            raise ValueError(f"Use {what} that get_platform_targeting or find_targeting returned for this platform.")
        return found

    who = set(KINDS[line.network]) - {"location"} | {"custom"}
    saved = rows([spec.saved_audience], {"saved"}, "a saved audience")[0] if spec.saved_audience else None
    places = rows(spec.locations, {"location"}, "location refs")
    include = [rows(group, who, "option or custom-audience refs") for group in spec.include if group]
    exclude = rows(spec.exclude, who, "option or custom-audience refs")
    if saved and (include or exclude):
        raise ValueError("A saved audience already says who the line reaches. Give it alone, or with locations.")
    return saved, places, include, exclude


def create_line(db, settings, client, spec, actor, today):
    """Create one paused test line on its ad platform and register it, inactive, for a person to turn on."""
    state = locked_policy(db)
    model = db.get(AdLine, spec.like_line)
    if not model or model.deleted_at is not None or model.network not in CREATES or model.platform == "youtube":
        names = [NAMES[n] for n in CREATES]
        raise ValueError(f"Copy a registered line on {', '.join(names[:-1])} or {names[-1]}.")
    if issue := writable(db, settings, state, model.platform, today):
        raise ValueError(issue)
    audience, network = listed(spec.audience), model.network
    ceiling = state.monthly_cents * state.reserve_percent // 100 // 28
    if not state.daily_floor <= spec.daily_cents <= ceiling:
        raise ValueError(
            f"A test line's daily budget must be at least {state.daily_floor} cents and at most {ceiling}, "
            "so two arms can run 14 days inside the monthly testing reserve."
        )
    saved, places, include, exclude = chosen(db, model, spec)
    placements = chosen_placements(model.platform, spec.placements)
    if spec.hours and network not in HOURS:
        raise ValueError(f"Studio can't set the days and hours a line runs on {NAMES[network]}.")
    location = " ".join(spec.location.split()) or (", ".join(t.name for t in places)[:200] if places else model.location)
    week = today - timedelta(days=today.weekday())
    key = hashlib.sha256(json.dumps([str(week), spec.model_dump(exclude={"reason"})], sort_keys=True).encode()).hexdigest()
    if previous := db.scalar(select(AdLineRequest).where(AdLineRequest.key == key)):
        return previous  # Asked again in the same week: the line is made once.
    asked = db.scalars(select(AdLineRequest).where(AdLineRequest.created_at >= datetime.combine(week, datetime.min.time()),
                                                   AdLineRequest.state != "refused")).all()
    if len(asked) >= WEEKLY_LINES:
        raise ValueError(f"Studio creates at most {WEEKLY_LINES} test lines a week.")
    api = AdsAPI(db, settings, model, client)
    api.check_currency()
    request = AdLineRequest(key=key, platform=model.platform, network=network, account=model.account,
                            spec=spec.model_dump(), actor=actor)
    # The tag tells one requested line from another in an ads manager.
    name = " · ".join(filter(None, [f"Studio test {key[:6]}", label(audience), location]))[:150]
    notes = []  # What the new line couldn't copy, kept with its targeting
    if network == "meta":
        source = api.request("GET", "/" + model.budget_id, params={"fields": (
            "account_id,campaign_id,daily_budget,billing_event,optimization_goal,bid_strategy,bid_amount,"
            "promoted_object,destination_type,attribution_spec,targeting")})
        if str(source.get("account_id")) != model.account:
            raise ValueError("Meta account mismatch.")
        targeting = meta_targeting(source.get("targeting") or {}, saved, places, include, exclude)
        if placements:
            targeting = meta_placed(targeting, model.platform, placements)
        names = {t.remote_id: t.name for t in places}
        send = meta_create(api, model, source, name, spec.daily_cents, targeting)
        summary = meta_described(targeting, names, source)  # Placements and dates as the copied ad set has them
    elif network == "linkedin":
        source = api.request("GET", api.path)
        if not isinstance(source.get("targetingCriteria"), dict):
            raise ValueError("LinkedIn shows no targeting on that campaign to copy.")
        targeting = linkedin_targeting(source["targetingCriteria"], saved, places, include, exclude)
        if placements:
            source = source | {"offsiteDeliveryEnabled": placements == ["audience_network"]}
        names, _ = linkedin_names(db, api, model.account, criteria_urns(targeting))
        send = linkedin_create(api, model, source, name, spec.daily_cents, targeting)
        summary = linkedin_described(targeting, names, campaign=source)
    else:
        targeting, names, send, summary, notes = BUILDERS[network](db, api, model, name, spec.daily_cents, places,
                                                                    include, exclude, placements, spec.hours)
    request.plan = {"name": name, "summary": summary["summary"], "like": model.id, "audience": audience,
                    "location": location, "daily_cents": spec.daily_cents, "reason": spec.reason}
    # Saved before anything is sent, so an answer that never arrives can't lead to a second line.
    db.add(request)
    db.flush()
    request_id = request.id
    audit(db, actor, "line_create_claim", request_id, {"platform": model.platform, "name": name,
                                                        "daily_cents": spec.daily_cents})
    db.commit()

    def close(outcome, detail, action):
        db.rollback()
        locked_policy(db)
        row = db.get(AdLineRequest, request_id, populate_existing=True)
        row.state, row.detail = outcome, detail
        audit(db, actor, action, request_id, {"platform": row.platform, "name": name})
        db.commit()
        return detail

    try:
        if writable(db, settings, locked_policy(db), model.platform, today):
            raise Refused("Ad changes were stopped before the line was sent.")
        remote = send()
        # On X the budget sits on a campaign of its own, above the line item that reports.
        report_id, budget_id = remote if isinstance(remote, tuple) else (remote, remote)
    except Refused as exc:
        raise ValueError(close("refused", str(exc), "line_create_refused")) from None
    except Exception:
        raise ValueError(close(
            "uncertain", f"{NAMES[network]} didn't confirm the line. Look for “{name}” in the ad account before "
            "asking for it again.", "line_create_unverified")) from None
    request = db.get(AdLineRequest, request_id, populate_existing=True)
    request.remote_id = report_id
    db.commit()
    try:
        locked_policy(db)
        row = register(db, LineInput(campaign_ids=model.campaign_ids, platform=model.platform, account=model.account,
                                     report_id=report_id, budget_id=budget_id, daily_cents=spec.daily_cents,
                                     currency="USD",
                                     pool="test", location=location, audience=audience), actor)
        verified = AdsAPI(db, settings, row, client)
        if verified.budget(row) != 0 or verified.budget(row, include_paused=True) != spec.daily_cents:
            raise ValueError("Provider did not confirm the paused line.")
        row.active = False
        row.targeting = stored(verified, row, targeting, names, summary) | {"read_at": now().isoformat(timespec="seconds")}
        row.targeting["notes"] = list(row.targeting.get("notes") or []) + notes
        request = db.get(AdLineRequest, request_id, populate_existing=True)
        request.state, request.line_id = "created", row.id
        if row.targeting.get("differs"):
            # Kept with the request: the daily read replaces the line's own note.
            request.plan = request.plan | {"differs": True}
        audit(db, actor, "line_created", row.id, {"platform": row.platform, "name": name, "targets": summary["summary"][:300]})
        db.commit()
        return request
    except Exception:
        raise ValueError(close(
            "uncertain", f"{NAMES[network]} made “{name}” ({report_id}) but Studio couldn't confirm it is paused "
            "with the right budget. Check it in the ad account.", "line_create_unverified")) from None


def stored(api, line, sent, names, planned):
    """What the platform now says a new line targets, with a note if that isn't what Studio sent."""
    try:
        if line.network == "meta":
            seen, spec = meta_line(api, line, names)
            kept = meta_atoms(sent) <= meta_atoms(spec)
        elif line.network == "linkedin":
            campaign = api.request("GET", api.path)
            spec = campaign.get("targetingCriteria") or {}
            seen = linkedin_described(spec, names, bool(campaign.get("audienceExpansionEnabled")), campaign)
            kept = criteria_urns(sent) <= criteria_urns(spec)
        else:
            seen, kept = READ_BACK[line.network](api, line, sent, names)
    except (ValueError, TypeError, KeyError):
        return planned  # The line exists and is paused. Its targeting is read again with the daily job.
    if not kept:
        seen["differs"] = True
        seen["notes"].append("The targeting the platform saved differs from what Studio sent. Check it in the "
                             "ad account before turning this line on.")
    return seen


def can_turn_on(db, line):
    """Whether a line is one Studio created that is still waiting, never yet an experiment arm."""
    if line.deleted_at is not None or line.active or line.pool != "test":
        return False
    made = db.scalar(select(AdLineRequest.id).where(AdLineRequest.line_id == line.id, AdLineRequest.state == "created"))
    used = db.scalar(select(AdExperiment.id).where(
        (AdExperiment.arms["control_line"].as_string() == line.id)
        | (AdExperiment.arms["variant_line"].as_string() == line.id)).limit(1))
    return bool(made) and not used


def turn_on(db, settings, client, key, actor, today):
    """Start a line Studio created. It holds no ads, so nothing is spent until an experiment's ads start."""
    state = locked_policy(db)
    line = db.get(AdLine, key, populate_existing=True)
    if not line or not can_turn_on(db, line):
        raise ValueError("Only a paused test line that Studio created, and no experiment has used, can be turned on here.")
    if issue := writable(db, settings, state, line.platform, today):
        raise ValueError(issue)
    api = AdsAPI(db, settings, line, client)
    if line.network == "meta":
        holds = api.request("GET", "/" + line.budget_id + "/ads", params={"fields": "id", "limit": 1}).get("data")
    elif line.network == "linkedin":
        holds = linkedin.creative_page(api, line.account, "campaigns",
                                       ["urn:li:sponsoredCampaign:" + line.budget_id]).get("elements")
    else:
        holds = HOLDS_ADS[line.network](api, line)
    if holds:
        raise ValueError("This line already holds ads, so turning it on would start spending. Turn it on in the "
                         "ad account once you have checked them.")
    if api.budget(line, include_paused=True) != line.daily_cents:
        raise ValueError("The line's budget in the ad account differs from Studio's. Check it before turning it on.")
    audit(db, actor, "line_on_claim", key, {"daily_cents": line.daily_cents})
    db.commit()
    try:
        state = locked_policy(db)
        db.refresh(line)
        if writable(db, settings, state, line.platform, today) or not can_turn_on(db, line):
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
        raise ValueError("The ad platform didn't confirm the line is on. Check it in the ad account.") from None
