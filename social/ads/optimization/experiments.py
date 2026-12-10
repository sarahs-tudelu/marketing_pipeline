"""Matched paid splits and versioned, human-approved changes to generation guidance."""

import hashlib
import random
from datetime import timedelta

from pydantic import Field
from sqlalchemy import func, select

from social.db import now
from social.models import Account, Control, FactSheet, MediaJob, Post
from social.prompts.ads.copy import experiment_caption
from social.publishing.lifecycle import PostConflict
from social.storage import load_assets

from ..audiences import AUDIENCES, EMPHASES, default_emphasis, label, listed, place, readers
from ..data import Input, audit, locked_policy
from ..models import AdDay, AdExperiment, AdLine, AdPlaybook
from ..platforms import PAID_ONLY, TARGETED_ONLY
from .allocation import daily_pool, monday, reserved_tests, totals
from .ideas import VisualIdea, queue_visual

STYLE_FIELDS = {"format", "hook", "visual", "tone", "length", "cta", "angle", "audience", "emphasis"}
# Who sees the ad, where they are, and where and when on the platform it shows. Each arm's test line carries
# these; only the audience is written into the ad.
TARGETING_FIELDS = {"audience", "location", "placement", "schedule"}
# Where a line's ads show and the days and hours it runs, compared as the platform reports each line
LINE_FIELDS = {"placement": "placements", "schedule": "schedule"}
DIFFERS_IN = {"placement": "where their ads show", "schedule": "the days and hours they run"}
TEST_FIELDS = STYLE_FIELDS | TARGETING_FIELDS
# What the ad's words do. On an ads-only platform an experiment tests these or the targeting; its media is the
# social post's, so format and visual tests run on the social platforms.
WORDING_FIELDS = {"emphasis", "angle", "hook", "tone", "length", "cta"}

# Ad copy dimensions and what each value asks of the writer. Experiments and the playbook may also
# use values of their own; the writer then reads the value as written.
AD_COPY = {
    "angle": {
        "scene": "open on what the media shows, then say why it matters",
        "benefit": "lead with what one approved fact means for the reader",
        "problem": "name a common design or project challenge, then show how the product answers it, "
        "without promising a result",
        "curiosity": "open with an intriguing question or detail that makes people want to see more",
        "use_case": "show where or how the system could be used on a kind of project",
        "detail": "zoom in on one standout detail from the approved facts",
    },
    "hook": {
        "question": "a genuine question the reader would ask themselves",
        "statement": "a short, confident statement",
        "direct": "speak straight to the reader about their project",
        "bold": "a bold, surprising but accurate first line",
    },
    "tone": {
        "warm": "warm and inviting",
        "confident": "confident and direct, still warm and human",
        "plain": "plain and clear",
        "technical": "precise and practical, for professionals",
        "light humor": "light, friendly humor",
    },
    "length": {
        "short": "one or two sentences in all",
        "long": "up to three short paragraphs, with a first sentence that works alone",
    },
    "cta": {
        "invitation": "a friendly invitation to learn more",
        "explore": "invite them to explore the options",
        "talk": "invite them to talk to Tudelu about their project",
        "see": "invite them to see how it works",
        "none": "a soft, low-key next step",
    },
    "audience": {key: entry["who"] for key, entry in AUDIENCES.items()}
    | {
        "contractors": "general contractors, builders and estimators planning a project",
        "designers": "architects and interior designers specifying a space",
        "owners": "property and business owners improving their space",
    },
    "emphasis": EMPHASES,
}
# Each Studio ad draft tries a different combination, so ad results can be compared by style.
# The audience is the one the ad's line targets, and the emphasis follows the audience unless an
# experiment or the playbook sets it. Ads start in the warm voice; plain, technical and humorous
# tones are left to experiments and the approved playbook.
ROTATED = ("angle", "hook", "tone", "length", "cta")
ROTATION = {
    "angle": list(AD_COPY["angle"]),
    "hook": list(AD_COPY["hook"]),
    "tone": ["warm", "confident"],
    "length": list(AD_COPY["length"]),
    "cta": ["invitation", "explore", "talk", "see"],
}
COPY_FIELDS = set(AD_COPY) | {"copy_brief"}
# The organic caption's voice settings an ad keeps: how it opens, its rhythm and punctuation, and a
# detail to dwell on (style_brief.voice). The organic shape (structure) stays out; length shapes an ad.
AD_VOICE = ("opening", "rhythm", "punctuation", "focus")


def copy_style(db, post):
    """The ad copy approach: a rotating start, what the audience's ads lean into, then the approved
    playbook for that audience, then the post's own tags."""
    n = int(hashlib.sha256(post.id.encode()).hexdigest()[:8], 16)
    chosen = {}
    for dim in ROTATED:
        options = ROTATION[dim]
        chosen[dim] = options[n % len(options)]
        n //= len(options)
    own = {k: v for k, v in (post.style_tags or {}).items() if k in COPY_FIELDS}
    audience = own.get("audience") or playbook(db, post.platform).get("audience") or "general"
    approved = {k: v for k, v in playbook(db, post.platform, audience).items() if k in COPY_FIELDS}
    return chosen | {"emphasis": default_emphasis(audience)} | approved | own | {"audience": audience}


def written_for(tags, audience):
    """Style tags for an ad addressed to an audience. Its emphasis is chosen again for that audience."""
    tags = {k: v for k, v in (tags or {}).items() if k != "emphasis"}
    return tags | {"audience": audience}


def writer_brief(style_tags):
    """What the ad writer receives: each chosen value with its meaning, and any specific direction."""
    return {
        "approach": {
            dim: {"value": value, "means": AD_COPY[dim].get(value, value)}
            for dim, value in style_tags.items()
            if dim in AD_COPY
        },
        "copy_brief": style_tags.get("copy_brief", ""),
    }


def playbook(db, platform, audience=""):
    """Approved style guidance for a platform: what guides every audience, then this audience's own."""
    rows = db.scalars(
        select(AdPlaybook)
        .where(
            AdPlaybook.platform == platform,
            AdPlaybook.status == "approved",
            AdPlaybook.audience.in_(("", audience) if audience else ("",)),
        )
        .order_by(AdPlaybook.audience != "", AdPlaybook.approved_at, AdPlaybook.id)
    )
    tags = {}
    for row in rows:
        tags.update(row.tags)
    return tags


def audience_playbooks(db, platform):
    """Approved guidance that applies to one audience only, by audience."""
    scoped = db.scalars(
        select(AdPlaybook.audience)
        .where(AdPlaybook.platform == platform, AdPlaybook.status == "approved", AdPlaybook.audience != "")
        .distinct()
    )
    everyone = playbook(db, platform)
    return {
        audience: {k: v for k, v in playbook(db, platform, audience).items() if everyone.get(k) != v}
        for audience in sorted(scoped)
    }


def style(db, p, assets=None):
    assets = load_assets(db, p.asset_ids) if assets is None else assets
    video = any(a and a.media["mime"].startswith("video/") for a in assets)
    fmt = (
        "short video"
        if video
        else "carousel"
        if len(assets) > 1
        else "single image"
        if assets
        else "text only"
    )
    return {
        "format": fmt,
        "visual": "AI illustration" if p.ai_disclosure else "company media",
        "hook": "question" if "?" in (p.caption or "").split("\n")[0] else "statement",
        "tone": "plain",
        "length": "short" if len(p.caption or "") < 280 else "long",
        "cta": "invitation" if p.kind == "promotional" else "none",
        "angle": "scene",
        "audience": "general",
        "emphasis": "balanced",
        "origin": "organic",
        "experiment_id": "",
    } | (p.style_tags or {})


class ExperimentInput(Input):
    source_id: str
    hypothesis: str = Field(min_length=5, max_length=600)
    tag: str = Field(
        description="The one thing the variant changes: a style tag (format, visual, hook, tone, length, cta, "
        "angle, emphasis), or the targeting of its test line (audience, location, placement, schedule). The arms of "
        "a placement or schedule test are two test lines that differ only in where or when their ads show. On "
        "google, chatgpt and reddit, any of these but format and visual."
    )
    value: str = Field(
        min_length=1, max_length=100,
        description="The variant's value. For audience, a listed audience. For location, the place the "
        "variant's test line targets, as that line is labelled. For placement or schedule, a short name for "
        "the variant line's; when the split starts, Studio records what each line's platform reports.",
    )
    cap_cents: int = Field(gt=1, le=100000000)
    origin: str = Field("internal", max_length=150)
    variant_asset_ids: list[str] = Field(default_factory=list, max_length=10)
    generate_visual: VisualIdea | None = None
    # How the variant's ad copy should carry out the changed tag, in the agent's or admin's words.
    copy_brief: str = Field("", max_length=800)
    audience: str = Field(
        "", max_length=40,
        description="The listed audience both arms' test lines target and the copy is written for. In an "
        "audience test, the control arm's. Empty keeps the source's audience.",
    )
    location: str = Field(
        "", max_length=200,
        description="Where both arms' test lines run. Required in a location test, as the control arm's place.",
    )
    platform: str = Field(
        "", max_length=20,
        description="Where the experiment runs. Empty runs it on the source post's platform. On google, chatgpt or "
        "reddit, each arm's ad is made from the source post for that platform, and the test changes the ad's "
        "wording (emphasis, angle, hook, tone, length, cta) or its line's targeting (audience, location, placement, "
        "schedule). The source must then be a social post.",
    )
    control_line: str = Field(
        "", max_length=36,
        description="The test line meant to carry the control arm, such as one create_test_line made. Give "
        "both lines or neither. The person who starts the split confirms them.",
    )
    variant_line: str = Field("", max_length=36, description="The test line meant to carry the variant arm.")


def tested(row):
    """What an experiment changes: the targeting of its lines, or else one style tag."""
    changed = [k for k, v in row.variant.items() if row.control.get(k) != v and k != "copy_brief"]
    return next((k for k in ("location", "audience", *LINE_FIELDS) if k in changed), changed[0] if changed else "")


def same_creative(row):
    """Whether both arms run one ad: nothing about its copy or media differs between them."""
    return not row.arms.get("variant_asset_ids") and not row.arms.get("media_job_id") and all(
        row.control.get(k) == row.variant.get(k) for k in (STYLE_FIELDS | COPY_FIELDS)
    )


def companion_arms(db, post):
    """Only the registered arms of an open paid split may deliberately repeat each other's message."""
    if not post.ad_only or not (key := (post.style_tags or {}).get("experiment_id")):
        return set()
    row = db.get(AdExperiment, key)
    if not row or row.platform != post.platform or row.status not in {"proposed", "generating", "drafted", "running"}:
        return set()
    arms = {row.arms.get(arm) for arm in ("control", "variant")} - {None}
    if post.id not in arms:
        return set()
    return {key for key in arms - {post.id} if (other := db.get(Post, key)) is not None
            and other.ad_only and other.platform == post.platform}


def targeting_test(row):
    """Whether the arms' lines differ in who or where they target.

    Audience tests proposed before lines recorded their audience changed only the copy.
    """
    change = tested(row)
    return change in {"location", *LINE_FIELDS} or (change == "audience" and "location" in row.control)


def reported(line, field):
    """Where a line's ads show, or the days and hours it runs, as its platform last reported them."""
    found = (line.targeting or {}).get(LINE_FIELDS[field]) or []
    if field == "schedule":
        found = [s for s in found if s.startswith("Runs ")]  # Start and end dates aren't what is tested.
    return "; ".join(found) or ("Where the platform chooses" if field == "placement" else "Every day, all hours")


def line_issue(change, control_line, variant_line):
    """Why two lines can't carry a placement or schedule test: they must differ in that alone."""
    for arm, line in (("control", control_line), ("variant", variant_line)):
        if not (line.targeting or {}).get("read_at"):
            return (f"Studio hasn't read the {arm} arm's test line from its ad platform yet. Under Advertising lines, "
                    "select Read targeting and audiences from the ad platforms, then try again.")
    if reported(control_line, change) == reported(variant_line, change):
        return f"The two test lines don't differ in {DIFFERS_IN[change]}, so there is nothing to compare."
    other = next(f for f in LINE_FIELDS if f != change)
    a, b = control_line.targeting, variant_line.targeting
    if (a.get("places"), a.get("who"), reported(control_line, other)) != (
            b.get("places"), b.get("who"), reported(variant_line, other)):
        return f"The two test lines must reach the same people in the same places and differ only in {DIFFERS_IN[change]}."
    return ""


def tailored(row):
    """Whether each arm speaks to its own reader, so it may lead with different approved facts."""
    return tested(row) in {"audience", "emphasis"}


def targeting_issue(row, control_line, variant_line):
    """Why two test lines can't carry the arms: each must target who and where its arm says."""
    lines = {"control": control_line, "variant": variant_line}
    targeted = targeting_test(row)
    for arm, tags in (("control", row.control), ("variant", row.variant)):
        wanted = (tags if targeted else row.control).get("audience", "general")
        line = lines[arm]
        if wanted in AUDIENCES and line.audience != wanted:
            return (
                f"The {arm} arm's test line must target {readers(wanted)}; this one targets "
                f"{readers(line.audience)}. Choose another test line, or change the line's audience under "
                "Advertising lines."
            )
        if tags.get("location") and place(line.location) != place(tags["location"]):
            return (
                f"The {arm} arm's test line must target {tags['location']}; this one "
                + (f"is labelled {line.location}" if line.location else "has no location")
                + ". Choose another test line, or change the line's location under Advertising lines."
            )
    change = tested(row) if targeted else ""
    if change in LINE_FIELDS and (issue := line_issue(change, control_line, variant_line)):
        return issue
    if change != "audience" and control_line.audience != variant_line.audience:
        return "Both test lines must target the same audience."
    if change != "location" and place(control_line.location) != place(variant_line.location):
        return "Both test lines must target the same location."
    return ""


def propose_experiment(db, spec, today, actor, *, settings=None):
    policy = locked_policy(db)
    source = db.get(Post, spec.source_id)
    if not source or spec.tag not in TEST_FIELDS or spec.cap_cents % 2:
        raise ValueError(
            "Select a source, one style tag or targeting setting to change, and an evenly divisible split budget."
        )
    platform = spec.platform or source.platform
    if platform in TARGETED_ONLY:
        name = PAID_ONLY[platform]
        if spec.tag not in TARGETING_FIELDS | WORDING_FIELDS:
            raise ValueError(f"On {name}, an experiment tests the ad's wording, or who sees it, where, or where and "
                             "when it shows. Its media is the social post's: test format and visuals on a social "
                             "platform.")
        if source.ad_only:
            raise ValueError(f"Choose a social post as the source. Each arm's {name} ad is made from it.")
        if not db.get(Account, platform):
            db.add(Account(platform=platform, live_enabled=False))  # As registering a line or an ad draft does
            db.flush()
    elif platform != source.platform:
        raise ValueError("Run the experiment on the source post's platform, or on Google Ads, ChatGPT Ads or Reddit.")
    visual_test = spec.tag in {"format", "visual"}
    has_assets = bool(spec.variant_asset_ids)
    wants_generation = spec.generate_visual is not None
    if (has_assets and wants_generation) or visual_test != (has_assets or wants_generation):
        raise ValueError("For a visual or format test, choose existing assets or request new media.")
    if spec.generate_visual:
        if settings is None:
            raise ValueError("Media generation requires Studio settings.")
        if settings.ai_mode == "live" and db.get(FactSheet, source.facts_id).document.get("demo_only"):
            raise ValueError("Use a control with approved live facts for generated media.")
        # A repeated agent request in the same review must not reserve or render twice.
        previous = db.scalars(select(AdExperiment).where(
            AdExperiment.source_id == source.id, AdExperiment.starts.between(monday(today), today)))
        for old in previous:
            if old.arms.get("generation_request") == spec.model_dump():
                return old
    if spec.variant_asset_ids and (
        not all(load_assets(db, spec.variant_asset_ids)) or spec.variant_asset_ids == source.asset_ids
    ):
        raise ValueError("Choose existing alternative assets for the visual variant.")
    observed = style(db, source)
    audience = listed(spec.audience) if spec.audience else (observed | playbook(db, platform))["audience"]
    # Copy for another audience than the source's leans into what that audience cares about.
    kept = audience == observed["audience"] and "emphasis" in (source.style_tags or {})
    lean = {} if kept else {"emphasis": default_emphasis(audience)}
    approved = playbook(db, platform, audience)
    control = {k: v for k, v in (observed | lean | approved | {"audience": audience}).items() if k in STYLE_FIELDS}
    control["location"] = " ".join(spec.location.split())
    value = " ".join(spec.value.split())
    if spec.tag == "audience":
        # The variant's line targets another audience, and its copy is written for that audience.
        theirs = audience_playbooks(db, platform).get(listed(value), {})
        change = {"emphasis": default_emphasis(value)} | {k: v for k, v in theirs.items() if k in STYLE_FIELDS}
        change["audience"] = value
    elif spec.tag == "location":
        if not control["location"]:
            raise ValueError("For a location test, enter the location the control arm's line targets.")
        change = {"location": value}
    elif spec.tag in LINE_FIELDS:
        # The split records what each line reports when it starts. Lines named now are checked now, once read.
        named = [db.get(AdLine, key) for key in (spec.control_line, spec.variant_line) if key]
        control[spec.tag] = ""
        if len(named) == 2 and all(line and (line.targeting or {}).get("read_at") for line in named):
            if issue := line_issue(spec.tag, *named):
                raise ValueError(issue)
            control[spec.tag], value = (reported(line, spec.tag) for line in named)
        change = {spec.tag: value}
    else:
        change = {spec.tag: value}
    if place(control[spec.tag]) == place(value):
        raise ValueError("The variant must change one tag.")
    planned = {arm: key for arm, key in (("control", spec.control_line), ("variant", spec.variant_line)) if key}
    if planned and (len(set(planned.values())) != 2 or any(
        not (line := db.get(AdLine, key)) or line.deleted_at is not None or line.pool != "test"
        or line.platform != platform for key in planned.values()
    )):
        raise ValueError("Name two different registered test lines on the experiment's platform, or neither.")
    retired = db.scalars(
        select(AdExperiment).where(
            AdExperiment.platform == platform,
            AdExperiment.status == "retired",
            AdExperiment.starts > today - timedelta(days=90),
        )
    )
    if any(
        place(old.variant.get(spec.tag)) == place(value)
        and place(old.control.get(spec.tag)) != place(value)
        # What lost with one audience can still be tried with another.
        and old.control.get("audience", "general") == audience
        for old in retired
    ):
        raise ValueError(
            f"This {spec.tag if spec.tag in TARGETING_FIELDS else 'style'} is retired until its 90-day retest window."
        )
    week = monday(today)
    if (
        db.scalar(
            select(func.count())
            .select_from(AdExperiment)
            .where(AdExperiment.starts.between(week, week + timedelta(days=6)))
        )
        >= 3
    ):
        raise ValueError("Three experiments already use this week's testing reserve.")
    # Count every reservation overlapping either calendar month of the two-week flight.
    end = today + timedelta(days=13)
    end_month = (end.replace(day=28) + timedelta(days=4)).replace(day=1)
    reserved = reserved_tests(db, today.replace(day=1), end_month)
    from ..models import AdReport

    report = db.get(AdReport, week)
    extra = 0
    if report and report.data["ready"] and end.month == today.month:
        committed = (
            db.scalar(
                select(func.sum(AdLine.daily_cents)).where(AdLine.active.is_(True), AdLine.pool == "core")
            )
            or 0
        )
        spare = min(report.data["spare_daily_cents"], max(0, daily_pool(db, policy, today) - committed))
        extra = spare * (7 - today.weekday())
    if reserved + spec.cap_cents > policy.monthly_cents * policy.reserve_percent // 100 + extra:
        raise ValueError("Insufficient unreserved testing budget.")
    brief = spec.copy_brief.strip()
    row = AdExperiment(
        platform=platform,
        source_id=source.id,
        starts=today,
        control=control,
        variant=control | change | ({"copy_brief": brief} if brief else {}),
        hypothesis=spec.hypothesis,
        cap_cents=spec.cap_cents,
        # Planned lines are a suggestion. Binding checks them and starts the split.
        arms={"origin": spec.origin, "variant_asset_ids": spec.variant_asset_ids}
        | ({"planned_lines": planned} if planned else {}),
    )
    db.add(row)
    db.flush()
    if spec.generate_visual:
        job = queue_visual(db, settings, spec.generate_visual, today, platform=platform,
                           facts_id=source.facts_id, product=source.product, title=source.campaign,
                           batch="experiment:" + row.id, create_posts=False)
        row.arms = row.arms | {"media_job_id": job.id, "generation_request": spec.model_dump(),
                               "trend_idea": job.brief["trend_idea"]}
        row.status = "generating"
    audit(db, actor, "experiment_proposed", row.id, {"cap_cents": spec.cap_cents})
    return row


def request_variants(db, settings, row):
    from social.publishing.delivery_privacy import requires_simulation
    from social.publishing.gate import run_gate
    from social.publishing.pipeline import draft, generate

    locked_policy(db)
    db.refresh(row)
    source = db.get(Post, row.source_id)
    if row.status not in {"proposed", "drafted", "generating"}:
        raise ValueError("Experiment is no longer in draft.")
    if job_id := row.arms.get("media_job_id"):
        job = db.get(MediaJob, job_id, populate_existing=True)
        if not job or job.state != "complete" or not job.output_asset_id:
            return row
        row.arms = row.arms | {"variant_asset_ids": [job.output_asset_id]}
    # On an ads-only platform each arm is an ad made from the social post, like Create ad draft makes one.
    elsewhere = row.platform in PAID_ONLY and row.platform != source.platform
    for arm, tags in (("control", row.control), ("variant", row.variant)):
        if arm not in row.arms:
            if arm == "variant" and same_creative(row):
                # Only the lines' targeting differs, so both arms run the control's ad.
                row.arms = row.arms | {"variant": row.arms["control"]}
                continue
            media = (row.arms.get("variant_asset_ids") if arm == "variant" else None) or source.asset_ids
            if elsewhere:
                from ..promotions.console import prepare_media

                media = [a.id for a in prepare_media(db, settings, row.platform, load_assets(db, media))]
            p = draft(
                db,
                row.platform,
                source.campaign,
                media,
                source.facts_id,
                source.product,
                source.kind,
                commit=False,
                ad_only=True,
            )
            p.ad_only = True
            p.simulation_only = requires_simulation(db, source)
            # Where an arm runs is its line's targeting, not part of the ad.
            p.style_tags = {k: v for k, v in tags.items() if k not in {"location", *LINE_FIELDS}} | {
                "experiment_id": row.id, "origin": row.arms["origin"], "source_post_id": source.id} | (
                {"source_caption": source.caption, "source_platform": source.platform} if elsewhere else {})
            row.arms = row.arms | {arm: p.id}
    if not job_id:
        row.status = "drafted"
    db.commit()
    request = experiment_caption(tailored(row))
    for arm in ("control", "variant"):
        p = db.get(Post, row.arms[arm])
        if p.status == "draft":
            generate(
                db,
                settings,
                p,
                revision_request=request + source.caption,
                previous_caption=source.caption,
            )
        if p.status == "generated":
            run_gate(db, settings, p, live=settings.ai_mode == "live")
    if job_id:
        locked_policy(db)
        db.refresh(row)
        if row.status in {"generating", "proposed"}:
            row.status = "drafted"
    return row


def finish_generated_variants(db, settings):
    """Resume the matched split after its durable Studio render completes."""
    if db.get(Control, 1, populate_existing=True).killed:
        return
    ready = select(AdExperiment).join(MediaJob, MediaJob.id == AdExperiment.arms["media_job_id"].as_string()).where(
        AdExperiment.status == "generating", MediaJob.state == "complete",
    )
    for row in db.scalars(ready).all():
        try:
            request_variants(db, settings, row)
            db.commit()
        except PostConflict:
            db.rollback()  # Another request is advancing this draft.
        except ValueError as exc:
            db.rollback()
            locked_policy(db)
            db.refresh(row)
            if row.status == "generating":
                row.status = "proposed"
                audit(db, "worker", "experiment_variants_held", row.id, {"reason": str(exc)[:500]})
            db.commit()


def bind(db, row, control_id, variant_id, actor):
    locked_policy(db)
    db.refresh(row)
    if row.status != "drafted" or control_id == variant_id:
        raise ValueError("Assign two distinct testing lines to a drafted experiment.")
    from social.ads.promotions.creative_sources import carries

    # Arms that share one ad, or that each speak to their own reader, aren't held to the source's facts. Ads made
    # for an ads-only platform are held to each other's.
    matched = not tailored(row) and row.arms["control"] != row.arms["variant"]
    source = db.get(Post, row.source_id)
    reference = db.get(Post, row.arms["control"]) if row.platform != source.platform else source
    for arm, key in (("control", control_id), ("variant", variant_id)):
        line, p = db.get(AdLine, key, populate_existing=True), db.get(Post, row.arms[arm])
        if (
            not line
            or line.pool != "test"
            or line.platform != row.platform
            or not line.active
            or p.status not in {"approved", "awaiting_review"}
            or not carries(db, line, p)
        ):
            raise ValueError("Use reviewed creatives and dedicated test lines that run their Studio campaign.")
        if matched and set(p.fact_ids) != set(reference.fact_ids):
            raise ValueError("Both arms must use the same approved facts and message.")
    a, b = db.get(AdLine, control_id), db.get(AdLine, variant_id)
    if a.daily_cents != b.daily_cents or not 0 < a.daily_cents * 14 <= row.cap_cents // 2:
        raise ValueError("The arms need equal daily budgets that fit the experiment's budget over 14 days.")
    if issue := targeting_issue(row, a, b):
        raise ValueError(issue)
    if (change := tested(row)) in LINE_FIELDS:
        # What the experiment compares: each line as its platform reports it when the split starts
        row.control = row.control | {change: reported(a, change)}
        row.variant = row.variant | {change: reported(b, change)}
    occupied = db.scalars(
        select(AdExperiment).where(AdExperiment.id != row.id, AdExperiment.status == "running")
    )
    if any(
        {control_id, variant_id}.intersection({e.arms["control_line"], e.arms["variant_line"]})
        for e in occupied
    ):
        raise ValueError("A testing line is in another experiment.")
    row.arms = row.arms | {
        "control_line": control_id,
        "variant_line": variant_id,
        "audience": " / ".join(dict.fromkeys(label(line.audience) for line in (a, b))),
    }
    row.status = "running"
    audit(db, actor, "split_bound", row.id, {"per_arm_cap": row.cap_cents // 2})


def conclude(db, row, today):
    policy = locked_policy(db)
    db.refresh(row)
    if row.status != "running":
        raise ValueError("A running matched split is required.")
    lines = [db.get(AdLine, row.arms[a + "_line"]) for a in ("control", "variant")]
    end = min(today - timedelta(days=1), row.starts + timedelta(days=13))
    if end < row.starts or any(not item.through or item.through < end for item in lines):
        raise ValueError("Wait for complete paid reporting.")
    for line in lines:
        n = db.scalar(
            select(func.count())
            .select_from(AdDay)
            .where(AdDay.line_id == line.id, AdDay.day.between(row.starts, end))
        )
        if n != (end - row.starts).days + 1:
            raise ValueError("Missing experiment reporting dates.")
    stats = [totals(db, item, row.starts, end) for item in lines]
    mature = policy.crm_through and policy.crm_through >= end + timedelta(days=policy.lag_days)
    leads = bool(mature and all(s["spend"] for s in stats) and sum(s["leads"] for s in stats) >= 4)
    rng = random.Random(row.id + str(end))
    # Before leads mature, website clicks per impression show which arm's ads work better. Arms on a platform
    # that doesn't say which clicks opened the website compare all clicks instead.
    website = all(s["website_clicks"] is not None for s in stats)
    clicks, shown = ("website_clicks", "website_impressions") if website else ("clicks", "impressions")

    def draw(s):
        if leads:
            return rng.gammavariate(0.5 + s["leads"], 1 / (5 + s["spend"] / 10000))
        return rng.betavariate(1 + s[clicks], 1 + max(0, s[shown] - s[clicks]))

    measured = all(s[shown] >= 100 for s in stats) if not leads else True
    probability = sum(draw(stats[1]) > draw(stats[0]) for _ in range(4000)) / 4000 if measured else 0.5
    # Grossly mismatched delivery cannot establish a winning style.
    balanced = min(s["spend"] for s in stats) >= 0.8 * max(1, max(s["spend"] for s in stats))
    ended = end >= row.starts + timedelta(days=13) or any(s["spend"] >= row.cap_cents // 2 for s in stats)
    outcome = (
        "winner" if balanced and probability >= 0.9 else "retired" if balanced and probability <= 0.1 else ""
    )
    if not outcome and not ended:
        raise ValueError("The confidence, time and spend stop rules have not been reached.")
    row.status = outcome or "no_difference"
    row.result = {
        "probability": probability,
        "metric": "qualified leads per dollar" if leads
        else "website click rate (early indicator)" if website else "CTR (early indicator)",
        "arms": stats,
        "through": str(end),
        "balanced": balanced,
    }
    return row


def propose_playbook(db, row):
    if row.status != "winner":
        raise ValueError("A completed winning experiment is required.")
    if targeting_test(row):
        raise ValueError(
            "A winning audience, location, placement or schedule is a targeting result, not style guidance. "
            "Promote it to core lines, so its line runs as a core line and the weekly budget can follow it."
        )
    existing = db.scalar(select(AdPlaybook).where(AdPlaybook.experiment_id == row.id))
    if existing:
        return existing
    audience = row.control.get("audience", "general")
    change = AdPlaybook(
        experiment_id=row.id,
        platform=row.platform,
        tags={k: v for k, v in row.variant.items() if row.control.get(k) != v},
        # A style proven with one audience guides that audience's ads only.
        audience=audience if audience in AUDIENCES and audience != "general" else "",
    )
    db.add(change)
    db.flush()
    return change


def approve_playbook(db, change, actor):
    locked_policy(db)
    db.refresh(change)
    if change.status != "pending":
        raise ValueError("This playbook change has already been reviewed.")
    change.status, change.actor, change.approved_at = "approved", actor, now()
    audit(db, actor, "playbook_approved", str(change.id), change.tags)
