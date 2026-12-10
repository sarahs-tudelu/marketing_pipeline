"""Targeting the weekly review wants tried that Studio can't set up itself.

Studio reads what every platform's lines target and the audiences their ad accounts hold. It creates
test lines on Meta, LinkedIn, X, TikTok, Pinterest, Google Ads, ChatGPT Ads and Reddit from targeting those platforms list. It can't create a custom
audience anywhere (a customer or company list, website visitors, a lookalike), and it can't create a line
on Microsoft Advertising or YouTube. For those the review writes down what to set up and why. An administrator sets it up on the ad platform and says so under Advertising lines, and
the next review finds it ready to test.
"""

from datetime import timedelta
from typing import Annotated, Literal

from pydantic import Field
from sqlalchemy import select

from social.ads.targeting_providers.criteria import ACCOUNT_KINDS, NAMES, NETWORKS, network_of
from social.config import PLATFORMS
from social.db import now
from social.models import Account

from ..audiences import listed, place
from ..data import Input, audit, locked_policy
from ..models import AdExperiment, AdLine, AdTarget, TargetingAdvice
from ..platforms import PAID_ONLY, TARGETED_ONLY

WAITING = 8  # Recommendations one platform can have waiting for an administrator
RETRY_DAYS = 90  # Before a recommendation an administrator dismissed can be made again
KINDS = {"audience": "Audience to create", "line": "Test line to create"}
# Platforms an experiment can run on: those a Studio post, and so an experiment's source, is written for.
EXPERIMENT_PLATFORMS = (*(p for p in PLATFORMS if p not in PAID_ONLY), *TARGETED_ONLY)
Item = Annotated[str, Field(min_length=2, max_length=200)]


class Advice(Input):
    platform: str = Field(description="The ad platform, as paid_lines names it: " + ", ".join(EXPERIMENT_PLATFORMS) + ".")
    kind: Literal["audience", "line"] = Field(
        description="audience: a custom audience for an administrator to create in the ad account, such as a "
        "customer or company list, website visitors, people who engaged, or a lookalike. line: an experiment "
        "ad set (a campaign on LinkedIn, an ad group or line item elsewhere) for an administrator to create "
        "with this targeting and register as a test line."
    )
    name: str = Field(
        min_length=3, max_length=120,
        description="The name to give it on the platform. Studio finds a new audience by this name when it "
        "next reads the ad account, so make it specific.",
    )
    audience: str = Field(description="The listed audience it reaches. Studio writes the ads for that audience.")
    location: str = Field("", max_length=200, description="A short label for where it runs, such as 'Chicago'.")
    who: list[Item] = Field(
        default_factory=list, max_length=12,
        description="Who to target, one criterion an item, in the platform's own terms where you know them: "
        "'Job functions: Architecture, Engineering' or 'Custom audience: Past project inquiries'. For an "
        "audience, who belongs in it.",
    )
    where: list[Item] = Field(default_factory=list, max_length=12, description="The places to target.")
    exclude: list[Item] = Field(default_factory=list, max_length=12, description="Who to leave out.")
    source: str = Field(
        "", max_length=400,
        description="For an audience: what to build it from, such as a CRM segment, the pages and number of "
        "days for website visitors, or the audience a lookalike is modelled on.",
    )
    like_line: str = Field(
        "", max_length=36,
        description="For a line: the registered line whose campaign, bidding and placements the new one copies.",
    )
    arm: Literal["control", "variant"] = Field("variant", description="For a line: the arm of the test it carries.")
    daily_cents: int = Field(
        0, ge=0, le=2_000_000_000,
        description="For a line: its daily budget. Both arms of a test need the same.",
    )
    reason: str = Field(
        min_length=5, max_length=600,
        description="What you want to learn with it and the evidence, for the person who sets it up.",
    )


def ceiling(state):
    """The most a test line can spend a day, so two arms run 14 days inside the monthly testing reserve."""
    return state.monthly_cents * state.reserve_percent // 100 // 28


def recommend(db, spec, actor):
    """Record one thing for an administrator to set up. Asking again for the same thing returns the first."""
    state = locked_policy(db)
    if spec.platform not in EXPERIMENT_PLATFORMS:
        raise ValueError("Recommend targeting for one of: " + ", ".join(EXPERIMENT_PLATFORMS) + ".")
    if spec.platform in TARGETED_ONLY and not db.get(Account, spec.platform):
        db.add(Account(platform=spec.platform, live_enabled=False))  # As registering a line there does
        db.flush()
    audience = listed(spec.audience)
    name = " ".join(spec.name.split())
    like = db.get(AdLine, spec.like_line) if spec.like_line else None
    if spec.kind == "line":
        if not (spec.who or spec.where):
            raise ValueError("Say who the line targets or where, so an administrator can set it up.")
        if not state.daily_floor <= spec.daily_cents <= ceiling(state):
            raise ValueError(
                f"Give the line a daily budget of at least {state.daily_floor} cents and at most {ceiling(state)}, "
                "so two arms can run 14 days inside the monthly testing reserve."
            )
        if spec.like_line and (not like or like.deleted_at is not None or like.platform != spec.platform):
            raise ValueError("like_line must be a registered line on the same platform.")
    elif not (spec.source or spec.who):
        raise ValueError("Say what the audience is built from or who belongs in it.")
    earlier = db.scalars(select(TargetingAdvice).where(
        TargetingAdvice.platform == spec.platform, TargetingAdvice.kind == spec.kind)
        .order_by(TargetingAdvice.created_at.desc())).all()
    for row in earlier:
        if place(row.name) != place(name):
            continue
        if row.status != "dismissed":
            return row
        again = row.closed_at + timedelta(days=RETRY_DAYS)
        if now() < again:
            raise ValueError(f"An administrator dismissed this recommendation. It can be made again after {again.date()}.")
    if sum(status(db, row) == "waiting" for row in earlier) >= WAITING:
        raise ValueError(
            f"{WAITING} recommendations for this platform are still waiting for an administrator. Plan with what "
            "is ready before asking for more."
        )
    row = TargetingAdvice(
        platform=spec.platform, kind=spec.kind, name=name, audience=audience,
        location=" ".join(spec.location.split()), reason=" ".join(spec.reason.split()), actor=actor,
        spec={"who": spec.who, "where": spec.where, "exclude": spec.exclude, "source": " ".join(spec.source.split()),
              "like_line": spec.like_line if spec.kind == "line" else "",
              "arm": spec.arm if spec.kind == "line" else "",
              "daily_cents": spec.daily_cents if spec.kind == "line" else 0},
    )
    db.add(row)
    db.flush()
    audit(db, actor, "targeting_advised", row.id, {"platform": row.platform, "kind": row.kind, "name": name})
    return row


def held_audience(db, row):
    """The audience of this name that Studio has read from the platform's ad accounts, if one is there."""
    network = network_of(row.platform)
    if row.kind != "audience" or network not in NETWORKS:
        return None
    accounts = select(AdLine.account).where(AdLine.network == network, AdLine.deleted_at.is_(None))
    found = db.scalars(select(AdTarget).where(AdTarget.network == network, AdTarget.kind.in_(ACCOUNT_KINDS),
                                              AdTarget.account.in_(accounts)).order_by(AdTarget.usable.desc()))
    return next((target for target in found if place(target.name) == place(row.name)), None)


def status(db, row):
    """waiting for an administrator, ready to test, or dismissed. An audience Studio has read is ready."""
    if row.status == "dismissed":
        return "dismissed"
    return "ready" if row.status == "added" or held_audience(db, row) else "waiting"


def experiment_of(db, row):
    """The latest experiment planned or run on the line an administrator registered for this."""
    if not row.line_id:
        return ""
    for e in db.scalars(select(AdExperiment).order_by(AdExperiment.starts.desc()).limit(100)):
        planned = (e.arms.get("planned_lines") or {}).values()
        if row.line_id in {*planned, e.arms.get("control_line"), e.arms.get("variant_line")}:
            return e.id
    return ""


def close(db, key, actor, *, line_id="", dismiss=False):
    """An administrator's answer: it is set up, with the test line registered for it, or it won't be."""
    locked_policy(db)
    row = db.get(TargetingAdvice, key, populate_existing=True)
    if not row or row.status != "open":
        raise ValueError("This recommendation has already been answered.")
    if dismiss:
        row.status = "dismissed"
    else:
        if row.kind == "line":
            line = db.get(AdLine, line_id) if line_id else None
            if not line or line.deleted_at is not None or line.platform != row.platform or line.pool != "test":
                raise ValueError(
                    "Choose the test line you registered for this recommendation. Register it below in the Test "
                    "pool first."
                )
            if db.scalar(select(TargetingAdvice.id).where(TargetingAdvice.line_id == line.id,
                                                          TargetingAdvice.status == "added")):
                raise ValueError("That line already answers another recommendation.")
            if line.audience != row.audience or (row.location and place(line.location) != place(row.location)):
                raise ValueError(
                    "That line's audience and location labels differ from the recommendation's. Change them under "
                    "Change audience or location so its ads are written for the people it reaches, or choose "
                    "another line."
                )
            row.line_id = line.id
        row.status = "added"
    row.reviewer, row.closed_at = actor, now()
    audit(db, actor, "targeting_advice_dismissed" if dismiss else "targeting_advice_added", row.id,
          {"platform": row.platform, "name": row.name} | ({"line": row.line_id} if row.line_id else {}))
    return row


def recent(db, platform=""):
    """What is waiting or ready, and what was dismissed recently enough that it shouldn't be asked again."""
    query = select(TargetingAdvice).where(TargetingAdvice.created_at >= now() - timedelta(days=180))
    if platform:
        query = query.where(TargetingAdvice.platform == platform)
    return db.scalars(query.order_by(TargetingAdvice.created_at.desc()).limit(40)).all()


def listing(db, platform=""):
    """Recommendations as the weekly review reads them, with what it can do with each."""
    rows = []
    for row in recent(db, platform):
        state, target = status(db, row), held_audience(db, row)
        item = {
            "id": row.id, "platform": row.platform, "kind": row.kind, "name": row.name, "status": state,
            "audience": row.audience, "location": row.location, "asked": str(row.created_at.date()),
            "who": row.spec.get("who", []), "where": row.spec.get("where", []),
        }
        if state == "dismissed":
            item["next"] = "An administrator decided against it. Don't ask again for 90 days."
        elif state == "waiting":
            item["next"] = "Waiting for an administrator to set it up on the ad platform."
        elif row.kind == "line":
            line = db.get(AdLine, row.line_id)
            item |= {"line": row.line_id, "line_active": bool(line and line.active and line.deleted_at is None),
                     "daily_cents": line.daily_cents if line else 0, "experiment": experiment_of(db, row)}
            item["next"] = ("Already in an experiment." if item["experiment"] else
                            "Registered as a test line. Give it to propose_experiment as control_line or variant_line.")
        elif target:
            item |= {"ref": target.id, "usable": target.usable, "people": target.size}
            item["next"] = ("In the ad account. Give its ref to create_test_line in include." if target.usable else
                            "In the ad account, and the platform can't deliver to it yet. It may still be filling.")
        else:
            item["next"] = ("An administrator created it, and Studio can't read it from this platform. To test it, "
                            "recommend a line that targets it by name.")
        rows.append(item)
    return rows


def board(db, lines):
    """What the Advertising lines page shows: each open or answered recommendation and the lines that could answer it."""
    shown = []
    for row in recent(db):
        state = status(db, row)
        if state == "dismissed":
            continue
        network = network_of(row.platform)
        shown.append({
            "row": row, "status": state, "kind": KINDS[row.kind], "found": held_audience(db, row),
            "line": db.get(AdLine, row.line_id) if row.line_id else None,
            "like": db.get(AdLine, row.spec.get("like_line")) if row.spec.get("like_line") else None,
            "experiment": experiment_of(db, row),
            # Studio reads audiences from these platforms itself, so it notices a new one by name.
            "read": NAMES.get(network, ""),
            "choices": [line for line in lines if line.platform == row.platform and line.pool == "test"],
        })
    return shown
