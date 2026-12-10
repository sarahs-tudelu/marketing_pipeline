"""Do the steps a person otherwise does, where administrators have switched them on.

Each step calls the function a person's button calls, so the same checks, limits and stops apply, and
the record names "automation" as who acted. A step that can't be taken yet says why on the experiment;
a step that failed at the ad platform or a check is tried again later, not at once.
"""

from datetime import datetime, timedelta

import httpx
from sqlalchemy import func, select

from social.db import now
from social.facts import content_digest
from social.models import Account, Control, Post, Transition
from social.monitoring import event
from social.publishing.lifecycle import PostConflict
from social.storage import load_assets

from .. import limits, targeting
from ..data import policy
from ..models import AdCreative, AdExperiment, AdLine, AdLineRequest
from ..platforms import PAID_ONLY, TARGETED_ONLY
from ..promotions import creative, line_ads, linkedin, native_ads
from ..providers import AdsAPI
from ..switches import ACTOR, on, since
from . import experiments, winners

REWRITES = 2  # New captions asked for one post before it is left for a person
APPROVALS = 3  # Approvals asked for one post, so a post the checks keep returning is left for a person
RETRY_AFTER = timedelta(hours=6)  # Before a step that failed at a platform or a check is tried again
# Posts whose review failed for a reason retrying at once won't cure, and when to look again. Kept by the worker.
later = {}


class Waiting(ValueError):
    """Something a later pass will find done. It costs nothing to look again."""


def acted(db, post, target):
    """How many times automation has moved this post to a status."""
    return db.scalar(select(func.count()).select_from(Transition).where(
        Transition.post_id == post.id, Transition.actor == ACTOR, Transition.to_status == target))


def checks_put(db, post, after):
    """Whether the automated checks, not a person, last moved this post, and after the switch was turned on."""
    last = db.scalar(select(Transition).where(Transition.post_id == post.id).order_by(Transition.id.desc()).limit(1))
    return bool(last and last.to_status == post.status and last.from_status == "checked"
                and (after is None or last.created_at >= after))


def review_queue(db, settings):
    """A reviewer's part for posts and ads: approve what passed every check, ask again for what a caption held."""
    from social.publishing.pipeline import rewrite_caption
    from social.publishing.post_actions import apply_action
    from social.publishing.scheduler import schedule
    from social.studio.recovery import held_reason

    done = []
    if db.get(Control, 1, populate_existing=True).killed:
        return done
    state = policy(db)

    def attempt(post, act):
        key = post.id
        if key in later and now() < later[key]:
            return
        try:
            account = db.get(Account, post.platform)
            if account and not account.paused:
                act()
                done.append(key)
        except (PostConflict, ValueError):
            db.rollback()  # A person or another worker has the post, or it no longer qualifies.
        except Exception as exc:
            # A service failed mid-review. The worker passes every few seconds, so this post waits.
            db.rollback()
            later[key] = now() + RETRY_AFTER
            event("automation_review_failed", post=key, error=type(exc).__name__)

    def last_move(post):
        return db.scalar(select(Transition).where(Transition.post_id == post.id).order_by(Transition.id.desc()).limit(1))

    for key, ad_only in (("review_ads", True), ("review_posts", False)):
        if not on(db, key, state):
            continue
        waiting = db.scalars(select(Post).where(Post.status == "awaiting_review", Post.ad_only.is_(ad_only))
                             .order_by(Post.created_at).limit(20)).all()
        for post in waiting:
            if checks_put(db, post, since(state, key)) and acted(db, post, "generated") < APPROVALS:
                attempt(post, lambda: apply_action(
                    db, settings, post, "approve", ACTOR,
                    reviewed_digest=content_digest(post, load_assets(db, post.asset_ids))))
    if on(db, "review_posts", state):
        # A post automation approved when no posting time was free is scheduled once one is.
        approved = db.scalars(select(Post).where(Post.status == "approved", Post.ad_only.is_(False))
                              .order_by(Post.created_at).limit(20)).all()
        for post in approved:
            if (last := last_move(post)) and last.actor == ACTOR:
                attempt(post, lambda: schedule(db, settings, post))
    if on(db, "rewrite_held", state):
        after = since(state, "rewrite_held")
        held = db.scalars(select(Post).where(Post.status == "held").order_by(Post.created_at.desc()).limit(20)).all()
        for post in held:
            last = last_move(post)
            if not last or (after and last.created_at < after) or acted(db, post, "draft") >= REWRITES:
                continue
            why = held_reason(db, post)
            if why["fixes"] != {"caption"}:
                continue  # Something a new caption can't fix, or a check that couldn't run.
            asked = " ".join(f"{p['title']} {' '.join(p['details'])}" for p in why["problems"]) or why["caption_error"]
            attempt(post, lambda: rewrite_caption(
                db, settings, post, ACTOR,
                ("The automated checks held this caption. Write it again so it passes them. " + asked)[:1900]))
    return done


def arm_creative(db, settings, client, line, post, arm):
    """The arm's ad on its line, reviewed for paid use and created paused there."""
    row = db.scalar(select(AdCreative).where(AdCreative.post_id == post.id, AdCreative.line_id == line.id))
    if row is None or row.status == "held":
        # A held ad is proposed again only to notice a correction: unchanged content stays held.
        row = creative.propose(db, line, post, ACTOR)
        db.commit()
    if row.status == "pending":
        creative.review(db, settings, row, ACTOR)
    if row.status == "held":
        raise Waiting(f"{arm.capitalize()} arm: {creative.held_message(row)} Correct it under Ad drafts.")
    if row.status == "reviewed" and not row.remote_id and line.platform in PAID_ONLY:
        api = AdsAPI(db, settings, line, client)
        if not row.evidence.get("placed"):
            # An ad a person already created there, from the ad's packet, is the arm's ad. Studio adds no other.
            holds = targeting.HOLDS_ADS.get(line.network)
            if holds and holds(api, line):
                return row
            if line.platform not in TARGETED_ONLY:
                name = PAID_ONLY[line.platform]
                raise Waiting(f"{arm.capitalize()} arm: its ad is reviewed. Under Ad drafts, open its packet, create "
                              f"the ad in {name} campaign {line.report_id} and start it. Studio doesn't place ads on "
                              f"{name}, and carries on once that line holds an ad.")
        try:
            line_ads.place(db, settings, row, api, ACTOR)
        except native_ads.MediaProcessing:
            raise Waiting(f"{PAID_ONLY[line.platform]} is still preparing the {arm} arm's ad media. Studio looks "
                          "again in a few minutes.") from None
        return row
    if row.status == "reviewed" and not row.remote_id:
        try:
            creative.deliver(db, settings, row, AdsAPI(db, settings, line, client), ACTOR)
        except linkedin.MediaProcessing:
            # Sent, and LinkedIn is preparing it. The next pass finds it ready, so nothing waits six hours.
            raise Waiting(f"LinkedIn is still preparing the {arm} arm's ad media. Studio looks again in a few "
                          "minutes.") from None
    return row


def step(db, settings, client, today, row, done):
    """Take every step this experiment is ready for."""
    state = policy(db)
    planned = row.arms.get("planned_lines") or {}
    # Arms are saved before caption generation and checks. Resume those same posts after an interruption.
    unfinished = row.status == "drafted" and any(
        (post := db.get(Post, row.arms.get(arm))) is not None and post.status in {"draft", "generated"}
        for arm in ("control", "variant") if row.arms.get(arm)
    )
    if (row.status == "proposed" or unfinished) and on(db, "experiment_ads", state):
        experiments.request_variants(db, settings, row)
        db.commit()
        if row.status == "drafted":
            done.append("experiment_ads " + row.id)
    if row.status == "drafted" and len(planned) != 2 and on(db, "experiment_start", state):
        raise Waiting("No test lines are planned for this experiment. Choose its two lines under Experiments.")
    if row.status in {"proposed", "drafted"} and len(planned) == 2:
        lines = {arm: db.get(AdLine, key, populate_existing=True) for arm, key in planned.items()}
        if on(db, "line_on", state):
            for line in lines.values():
                if not line or not targeting.can_turn_on(db, line):
                    continue
                made = db.scalar(select(AdLineRequest).where(AdLineRequest.line_id == line.id))
                if made and made.plan.get("differs"):
                    raise Waiting(f"{targeting.NAMES[line.network]} saved different targeting than Studio sent for a "
                                  "planned line. Check it, then turn the line on under Advertising lines.")
                targeting.turn_on(db, settings, client, line.id, ACTOR, today)
                done.append("line_on " + line.id)
        if row.status == "drafted" and on(db, "experiment_start", state):
            if any(db.get(Post, row.arms[arm], populate_existing=True).status != "approved"
                   for arm in ("control", "variant")):
                raise Waiting("Both arms' ads must be approved before the experiment starts.")
            if any(not line or not line.active for line in lines.values()):
                raise Waiting("Both planned lines must be on before the experiment starts.")
            experiments.bind(db, row, planned["control"], planned["variant"], ACTOR)
            db.commit()
            done.append("experiment_start " + row.id)
    if row.status == "running" and today <= row.starts + timedelta(days=13):
        arms = [(arm, db.get(AdLine, row.arms[arm + "_line"], populate_existing=True),
                 db.get(Post, row.arms[arm], populate_existing=True)) for arm in ("control", "variant")]
        if on(db, "ad_delivery", state) or on(db, "ad_start", state):
            for arm, line, _ in arms:
                if reason := limits.stop_reason(db, line, today):
                    raise Waiting(f"{arm.capitalize()} arm: {reason}")
        if on(db, "ad_delivery", state):
            for arm, line, post in arms:
                before = db.scalar(select(AdCreative.status).where(AdCreative.post_id == post.id,
                                                                   AdCreative.line_id == line.id))
                if arm_creative(db, settings, client, line, post, arm).status != before:
                    done.append(f"ad_delivery {row.id} {arm}")
        if on(db, "ad_start", state):
            placed = [db.scalar(select(AdCreative).where(AdCreative.post_id == post.id, AdCreative.line_id == line.id))
                      for _, line, post in arms]
            for c, (arm, _, _) in zip(placed, arms):
                if c and c.status in {"sending", "uncertain"}:
                    raise Waiting(f"The ad platform hasn't confirmed the {arm} arm's ad. Studio reads it again at "
                                  "the daily sync. If it stays unconfirmed, check it in the ad account.")
            # Both arms start together, so neither runs ahead of the other.
            if all(c and c.status in {"created_paused", "active"} for c in placed):
                if any(c.status == "created_paused" and line.network not in {"meta", "linkedin"}
                       and line.platform not in TARGETED_ONLY for c, (_, line, _) in zip(placed, arms)):
                    # Nothing to try again: a person starts these, and Studio isn't told when they have.
                    raise Waiting("Studio starts experiment ads on Meta, LinkedIn, Google Ads, ChatGPT Ads and Reddit "
                                  "only. If you haven't yet, start this experiment's two ads in the ad platform.")
                for c, (arm, line, _) in zip(placed, arms):
                    if c.status == "created_paused":
                        api = AdsAPI(db, settings, line, client)
                        if line.platform in TARGETED_ONLY:
                            line_ads.start(db, settings, c, api, ACTOR)
                        else:
                            creative.start_test_ad(db, settings, c, api, ACTOR)
                        done.append(f"ad_start {row.id} {arm}")
    if row.status == "winner" and on(db, "style_guidance", state) and not experiments.targeting_test(row):
        change = experiments.propose_playbook(db, row)
        if change.status == "pending":
            experiments.approve_playbook(db, change, ACTOR)
            db.commit()
            done.append("style_guidance " + row.id)
    if row.status == "winner" and on(db, "agent_promote", state):
        if not winners.status(row).get("at") and winners.recent(row, today):
            winners.promote(db, settings, client, row, ACTOR, today)
            done.append("promote " + row.id)
        winners.carry(db, settings, client, row, ACTOR, done, Waiting)


def advance(db, settings, client, today, *, force=False):
    """Move each open experiment as far as the switches allow. Returns what was done."""
    done = []
    state = policy(db)
    if not settings.ads_enabled or state.killed or db.get(Control, 1, populate_existing=True).killed:
        return done
    ids = db.scalars(select(AdExperiment.id).where(AdExperiment.status.in_(["proposed", "drafted", "running", "winner"]))
                     .order_by(AdExperiment.starts.desc()).limit(30)).all()
    for key in ids:
        row = db.get(AdExperiment, key, populate_existing=True)
        last = row.arms.get("automation") or {}
        if (not force and last.get("retry_after")
                and now() < datetime.fromisoformat(last["retry_after"])):
            continue
        note = {}
        try:
            step(db, settings, client, today, row, done)
        except Waiting as exc:
            db.rollback()
            note = {"waiting": str(exc)[:400]}
        except Exception as exc:
            # A platform, a check or a limit refused, or a service failed. Looking again at once would only
            # repeat it, and the other experiments still get their turn.
            db.rollback()
            why = str(exc) if isinstance(exc, ValueError) else "A step could not be completed."
            if not isinstance(exc, ValueError):
                event("automation_step_failed", experiment=key, error=type(exc).__name__)
            note = {"waiting": why[:400], "retry_after": (now() + RETRY_AFTER).isoformat()}
        row = db.get(AdExperiment, key, populate_existing=True)
        if (row.arms.get("automation") or {}).get("waiting") != note.get("waiting") or note.get("retry_after"):
            row.arms = {k: v for k, v in row.arms.items() if k != "automation"} | ({"automation": note} if note else {})
        db.commit()
    return done


def tick(factory, settings):
    if not settings.ads_enabled:
        return
    with factory() as db, httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as client:
        advance(db, settings, client, now().date())
