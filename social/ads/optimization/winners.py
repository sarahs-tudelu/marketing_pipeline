"""Carry a winning experiment into the core lines the weekly budget follows.

A winning audience, location, placement or schedule is its test line's targeting. The line moves into the core pool
and keeps running with its ad, when the core budget has room for it and no core line already reaches the same people
the same way. A winning ad (its emphasis, angle, hook, tone, length, call to action, format or visual) is added to the
platform's core lines that target the audience it was written for, beside the ads they run.

Only a variant that won is carried over. When the control wins, core lines already run what it tested.
"""

import json
from datetime import date, timedelta

from sqlalchemy import select

from social.db import now
from social.models import Post

from .. import line_status
from ..audiences import place, readers
from ..data import audit, locked_policy
from ..models import AdCreative, AdLine
from ..platforms import PAID_ONLY
from ..promotions import creative, line_ads, linkedin, native_ads
from ..providers import AdsAPI
from .allocation import daily_pool
from .experiments import LINE_FIELDS, reported, targeting_test

RECENT = timedelta(days=28)  # Studio carries a winner over on its own within this long of its result


def money(cents):
    return f"${cents / 100:,.2f}"


def core_lines(db, platform):
    return db.scalars(select(AdLine).where(AdLine.platform == platform, AdLine.pool == "core",
                                           AdLine.active.is_(True), AdLine.deleted_at.is_(None))
                      .order_by(AdLine.report_id)).all()


def reach(line):
    """Who and where a line reaches, where its ads show and when: as its platform last reported, or as labelled."""
    found = line.targeting or {}
    if not found.get("read_at"):
        return ("labelled", line.audience, place(line.location))

    def same_order(values):
        return sorted(json.dumps(v, sort_keys=True) for v in values or [])

    return ("reported", same_order(found.get("places")), same_order(found.get("who")),
            *(reported(line, field) for field in LINE_FIELDS))


def status(row):
    """What carrying this winner over has done, for the Experiments page and the weekly review."""
    return row.arms.get("promoted") or {}


def promote(db, settings, client, row, actor, today, *, person=False):
    """Carry a winning variant into core lines. Returns what was done, or raises why it can't be yet.

    person: an administrator chose it. Studio and the weekly review move a line's budget into the core pool only
    within the limits that hold for their own budget increases.
    """
    state = locked_policy(db)
    db.refresh(row)
    if row.status != "winner":
        raise ValueError("Only an experiment whose variant won is carried into core lines.")
    if status(row).get("at"):
        return status(row)
    if targeting_test(row):
        done = move_line(db, settings, client, row, actor, today, state, person)
    else:
        done = add_ad(db, row, actor)
    row.arms = row.arms | {"promoted": {"at": now().isoformat(timespec="seconds"), "by": actor} | done}
    audit(db, actor, "experiment_promoted", row.id, done)
    db.commit()
    if done.get("line") and not db.get(AdLine, done["line"]).active:
        # Its experiment ended, so the daily limits paused the line. It runs again as a core line.
        try:
            line_status.turn_on(db, settings, client, done["line"], actor, today)
        except ValueError as exc:
            db.rollback()
            row.arms = row.arms | {"promoted": status(row) | {
                "note": f"The line is off: {exc} Turn it on under Advertising lines."[:400]}}
            db.commit()
    return status(row)


def move_line(db, settings, client, row, actor, today, state, person):
    line = db.get(AdLine, row.arms.get("variant_line", ""), populate_existing=True)
    if not line or line.deleted_at is not None:
        raise ValueError("The winning arm's test line was deleted. Register a core line with its targeting under "
                         "Advertising lines.")
    if line.pool == "core":
        return {"line": line.id}
    if line.pool != "test":
        raise ValueError("The winning arm's line is no longer a test line.")
    for other in core_lines(db, line.platform):
        if reach(other) == reach(line):
            raise ValueError(f"Core line {other.report_id} already reaches the same people the same way, so the "
                             "weekly budget can already follow this result.")
    cap = daily_pool(db, state, today)
    running = db.scalars(select(AdLine).where(AdLine.active.is_(True), AdLine.pool == "core")).all()
    share = sum(item.daily_cents for item in running if item.network == line.network)
    if (sum(item.daily_cents for item in running) + line.daily_cents > cap
            or share + line.daily_cents > cap * state.platform_percent // 100):
        raise ValueError(f"The core budget has no room for this line's {money(line.daily_cents)} a day. Lower another "
                         f"core line or raise the monthly budget, then promote it again.")
    if not person and state.mode != "managed":
        raise ValueError("This rollout phase permits only budget decreases, so a person promotes the line: choose "
                         "Promote to core lines under Experiments.")
    if not person and line.daily_cents * 7 > state.approval_cents:
        raise ValueError(f"Adding {money(line.daily_cents)} a day to the core budget is more than Studio adds without "
                         "a person's approval. Choose Promote to core lines under Experiments.")
    line.pool = "core"
    audit(db, actor, "line_promoted", line.id, {"experiment": row.id, "daily_cents": line.daily_cents})
    return {"line": line.id}


def add_ad(db, row, actor):
    post = db.get(Post, row.arms.get("variant", ""))
    if not post or post.status not in {"approved", "awaiting_review"}:
        raise ValueError("The winning ad is no longer approved, so it can't run on core lines.")
    added, skipped = {}, {}
    for line in core_lines(db, row.platform):
        try:
            added[line.id] = creative.propose(db, line, post, actor).id
        except ValueError as exc:
            skipped[line.id] = f"{line.report_id}: {exc}"[:300]
    if not added:
        name = PAID_ONLY.get(row.platform) or row.platform.title()
        why = " ".join(skipped.values()) or f"There is no active core {name} line."
        raise ValueError(f"No core line can run the winning ad, which is written for "
                         f"{readers(post.style_tags.get('audience', 'general'))}. {why}"[:600])
    return {"creatives": added, "skipped": skipped}


def recent(row, today):
    through = (row.result or {}).get("through")
    return bool(through) and today <= date.fromisoformat(through) + RECENT


def carry(db, settings, client, row, actor, done, waiting):
    """Review the winning ad on each core line, place it and start it. What still needs a person is raised last."""
    notes = []
    for line_id, key in (status(row).get("creatives") or {}).items():
        line, c = db.get(AdLine, line_id, populate_existing=True), db.get(AdCreative, key, populate_existing=True)
        if not c or not line or line.deleted_at is not None or not line.active or line.pool != "core":
            continue
        before = c.status
        if c.status == "pending":
            creative.review(db, settings, c, actor)
        if c.status == "held":
            notes.append(f"Core line {line.report_id}: {creative.held_message(c)} Correct it under Ad drafts.")
            continue
        api = AdsAPI(db, settings, line, client)
        try:
            if c.status == "reviewed" and not c.remote_id:
                if line.network in line_ads.NETWORKS:
                    line_ads.place(db, settings, c, api, actor, running=True)
                else:
                    creative.deliver(db, settings, c, api, actor)
            if c.status == "created_paused" and line.network in {"meta", "linkedin"}:
                creative.start_test_ad(db, settings, c, api, actor)
        except (linkedin.MediaProcessing, native_ads.MediaProcessing):
            notes.append(f"The ad platform is still preparing the winning ad's media for core line "
                         f"{line.report_id}. Studio looks again in a few minutes.")
        if c.status == "created_paused" and line.network not in {"meta", "linkedin"}:
            notes.append(f"The winning ad is placed, paused, on core line {line.report_id}. Start it in the ad "
                         "platform: Studio starts ads on Meta, LinkedIn, Google Ads, ChatGPT Ads and Reddit.")
        if c.status != before:
            done.append(f"promote_ad {row.id} {line.id}")
    if notes:
        raise waiting(" ".join(notes))
