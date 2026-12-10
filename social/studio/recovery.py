"""Plain-language reasons a post or media job stopped, and which step can be redone."""

import re
from datetime import timedelta

from pydantic import ValidationError
from sqlalchemy import select

from ..db import now
from ..models import Asset, CheckResult, Transition
from ..provider_errors import ProviderError
from .generation.prompting import PROMPT_LIMIT
from .generation.video_segments import current_segment

CAPTION_FAILED = "Caption generation rejected: "
TASK_FAILED = "Runway couldn't make "
LEGACY_TASK_FAILED = "Runway task failed or was cancelled"
MUSIC_PROMPT_LIMIT = 1800
RATE_LIMIT_CODE = "THIRD_PARTY.RATE_LIMITED"
MUSIC_RETRY_BASE_SECONDS = 120

# validate_parts() messages, reworded for someone reading the post page.
CAPTION_REASONS = {
    "Caption contains a quantity absent from its cited facts": "The writer used a number that isn't in the approved facts it cited.",
    "Caption cites an unknown fact": "The writer cited a fact that isn't in the approved facts.",
    "Prices, offers and testimonials must keep exact approved wording": "The writer reworded a price, offer or testimonial. Those must keep the approved wording.",
    "Claims require fact IDs; nonfactual copy must use an empty citation list": "The writer made a claim without citing an approved fact.",
    "Caption needs approved fact content": "The writer didn't include any approved fact.",
    "A caption needs between one and twelve source-linked parts": "The writer returned an empty or overlong caption.",
    "Caption parts need nonempty text within the supported length": "The writer returned an empty or overlong line.",
    "Caption parts must be objects": "The writer's answer wasn't in the expected format.",
    "Composed caption parts need kind, text and fact_ids": "The writer's answer wasn't in the expected format.",
    "Topical hashtags must be one part of #Tags with no citations": "The hashtags aren't one line of plain #Tags without numbers.",
}

# check name: (what went wrong, what fixes it). Fix kinds pick the buttons on the post page.
CHECKS = {
    "grounding": ("The caption doesn't match the approved facts it was written from.", "caption"),
    "urls": ("A link in the caption isn't approved or doesn't load.", "caption"),
    "media_urls": ("The platform couldn't load the media file from storage.", "recheck"),
    "length": ("The caption is longer than this platform allows.", "caption"),
    "title": ("The caption's first paragraph is the video's title, and it doesn't fit.", "caption"),
    "hashtags": (
        "The caption has too many hashtags, a banned phrase in a hashtag, or one that isn't the platform's "
        "brand hashtag or listed in the post's hashtags.",
        "caption",
    ),
    "mentions_links": ("The caption has @mentions or links this platform's settings don't allow.", "caption"),
    "banned_phrases": ("The caption uses a banned phrase.", "caption"),
    "testimonials": (
        "The caption reads like a customer quote, and no customer permission is recorded.",
        "caption",
    ),
    "disclosure": ("Studio could not verify the required AI disclosure.", "recheck"),
    "rights": ("Media rights or customer permission are missing or expired.", "media"),
    "media": ("The media doesn't meet this platform's format limits.", "media"),
    "provenance_integrity": ("The media file changed after it was saved.", "media"),
    "drive_media": ("This platform only posts real photos and videos from Google Drive.", "replace"),
    "video_finish": ("Every video needs sound and must end with a cut to the Tudelu logo.", "finish"),
    "duplicates": ("The caption is too similar to another recent post.", "caption"),
    "audio_review": ("The audio check found a problem with the sound.", "music"),
    "vision_review": ("The visual check found a problem in the picture.", "visual"),
    "model_review": ("The caption reviewer found a claim its cited facts don't support.", "caption"),
    "live_readiness": (
        "Live posting isn't ready: it needs live AI mode and facts and media that aren't demo-only.",
        "recheck",
    ),
    "console_ad_format": ("The ad text doesn't fit the advertising console's fields.", "caption"),
    "paid_media": ("The media can't be used in a paid ad.", "media"),
}
# The paid-use review's own checks (social/ads/promotions/creative.py paid_checks), and a change found mid-review.
PAID_CHECKS = {
    "simulation_only": "This post, or the post it was made from, is marked for internal use only.",
    "deleted_post": "The post was deleted.",
    "missing_source_media": "Media this ad was made from is missing from the asset library.",
    "paid_media_rights": "A photo or video was removed, is marked not public, or its rights have expired.",
    "business_audio_license": "The soundtrack isn't licensed for business use in ads.",
    "event_eligibility": "The event this line advertises isn't confirmed or has ended, or the post isn't an ad draft.",
    "event_affiliation": "The ad names the event or implies an official partnership with it.",
    "unverified_booth": "The ad gives a booth number that no approved fact confirms.",
    "content_changed": "The ad's caption or media changed while it was being reviewed. Recheck it.",
}
FIXES = {
    "caption": "Write a new caption, or edit the current one.",
    "visual": "Regenerate the part with the problem below.",
    "music": "Regenerate the music below.",
    "media": "Correct the media details, then recheck the post.",
    "recheck": "Correct the cause, then recheck the post.",
    "replace": "Reject this post, then create it again from a real photo or video imported from Google Drive.",
    "finish": (
        "Add them with the button below. A generated video gets calm ambient music from Runway; a real video "
        "keeps its own sound or gets an ambient track from the asset library. The app adds the logo ending."
    ),
}


def caption_error(exc):
    """A caption failure in words, without raw provider or validation output."""
    if isinstance(exc, ProviderError):
        return str(exc)
    if isinstance(exc, ValidationError):
        return "The writer's answer wasn't in the expected format."
    if type(exc) is ValueError:
        return CAPTION_REASONS.get(str(exc), str(exc))
    return f"An unexpected error stopped it ({type(exc).__name__})."


def _legacy_caption_reason(reason):
    # Before 2026-11-13 only the error type was saved for anything but provider errors.
    if not re.fullmatch(r"[A-Za-z_]+", reason):
        return reason
    if reason == "ValueError":
        return "The written caption didn't pass the fact rules (the exact reason wasn't saved for this post)."
    if reason == "ValidationError":
        return "The writer's answer wasn't in the expected format."
    return f"An unexpected error stopped it ({reason})."


def _short(value, limit=300):
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def rights_reasons(details):
    messages = {
        "not_public_for_live": "Media marked not public can't be posted live.",
        "missing_source_assets": "Media it was made from is missing from the asset library.",
        "missing_customer_permission": "Customer media needs a recorded permission.",
        "expired_usage_rights": "The recorded usage rights have expired.",
        "missing_usage_rights": "The media is missing its usage rights.",
    }
    return [f"{message} Asset {', '.join(details[key])}." for key, message in messages.items() if details.get(key)]


def check_details(check):
    d = check.details or {}
    if d.get("error_type"):
        return [f"The check couldn't run: {d.get('reason') or 'unknown error'}"]
    out = []
    if check.name == "model_review":
        # What the reviewer objected to, without its praise for the parts that passed.
        out += [f"Unsupported: {claim}" for claim in d.get("unsupported_claims", [])]
        for part in d.get("part_checks", []):
            if isinstance(part, dict) and part.get("supported") is False:
                why = " ".join(part.get("reasons") or []) or "Its cited facts don't support it."
                out.append(f"Paragraph {int(part.get('part_index') or 0) + 1}: {why}")
        if unconfirmed(check):
            out.append("It didn't return a verdict with matching citations for every paragraph. Rechecking "
                       "asks it again.")
        if out:
            return [_short(x) for x in dict.fromkeys(out)][:6]
    review = d.get("review") if isinstance(d.get("review"), dict) else {}
    errors = [PAID_CHECKS.get(e, e) if check.name == "paid_media" else e for e in d.get("errors", [])]
    for item in [*d.get("reasons", []), *review.get("reasons", []), *errors]:
        out.append(item.get("reason", "") if isinstance(item, dict) else item)
    for claim in [*d.get("unsupported_claims", []), *review.get("unsupported_claims", [])]:
        out.append(f"Unsupported: {claim}")
    if d.get("reason"):
        out.append(d["reason"])
    if d.get("matches"):
        out.append("Found: " + ", ".join(d["matches"]))
    if check.name == "length" and "length" in d:
        out.append(f"{d['length']} characters; the limit is {d.get('limit')}.")
    if check.name == "hashtags" and d.get("hashtags"):
        out.append("Hashtags: " + " ".join(d["hashtags"]))
    if check.name == "duplicates":
        if d.get("cross_platform_identical"):
            out.append("It's identical to a caption on another platform.")
        elif isinstance(d.get("maximum"), (int, float)):
            out.append(f"{d['maximum']:.0%} similar to a recent post.")
    if check.name == "rights":
        out.extend(rights_reasons(d))
    return [_short(x) for x in dict.fromkeys(x for x in out if x)][:6]


def unconfirmed(check):
    """A caption review that objected to nothing but didn't confirm every paragraph's citations."""
    d = check.details or {}
    return (check.name == "model_review" and d.get("complete_citation_review") is False
            and not d.get("unsupported_claims")
            and not any(isinstance(p, dict) and p.get("supported") is False for p in d.get("part_checks", [])))


def check_title(name, check=None):
    if check is not None and unconfirmed(check):
        return "The caption reviewer couldn't confirm every paragraph against its cited facts."
    return CHECKS.get(name, (name.replace("_", " ").capitalize() + " failed.", "recheck"))[0]


def paid_review_reasons(checks, paid_failed):
    """Why the paid-use review held an ad, in words: each failed check with what it found."""
    reasons = [
        " ".join([check_title(c.name, c), *check_details(c)[:2]]) for c in checks if not c.passed
    ] + [PAID_CHECKS.get(name, name.replace("_", " ").capitalize() + ".") for name in paid_failed]
    return [_short(r, 400) for r in reasons]


def held_reason(db, post):
    """Why a held post stopped and which steps can fix it, or None for any other status."""
    if post.status != "held":
        return None
    held = db.scalar(
        select(Transition)
        .where(Transition.post_id == post.id, Transition.to_status == "held", Transition.from_status != Transition.to_status)
        .order_by(Transition.id.desc())
    )
    reason = held.reason if held else ""
    if reason.startswith(CAPTION_FAILED):
        return {
            "caption_error": _legacy_caption_reason(reason.removeprefix(CAPTION_FAILED)),
            "problems": [],
            "reason": reason,
            "fixes": {"caption"},
            "assets": [],
        }
    names = reason.removeprefix("Pre-publish checks: ").split(", ")
    problems = []
    if reason and all(n in CHECKS for n in names):
        run = db.scalar(
            select(CheckResult.run_id).where(CheckResult.post_id == post.id).order_by(CheckResult.id.desc())
        )
        failed = db.scalars(
            select(CheckResult)
            .where(CheckResult.post_id == post.id, CheckResult.run_id == run, CheckResult.passed.is_(False))
            .order_by(CheckResult.id)
        ).all()
        for check in failed:
            title, fix = check_title(check.name, check), CHECKS.get(check.name, ("", "recheck"))[1]
            details = check_details(check)
            if details and details[0].startswith("The check couldn't run"):
                fix = "recheck"
            problems.append(
                {"name": check.name, "title": title, "details": details, "fix": FIXES[fix], "kind": fix}
            )
    fixes = {p["kind"] for p in problems}
    return {
        "caption_error": "",
        "problems": problems,
        "reason": reason,
        "fixes": fixes,
        "assets": [i for i in post.asset_ids if db.get(Asset, i)] if "media" in fixes else [],
    }


def task_failed(job):
    """A Runway task that finished as failed or cancelled: polling it again cannot succeed."""
    return (
        job.state == "failed"
        and bool(job.task_id)
        and (job.error or "").startswith((TASK_FAILED, LEGACY_TASK_FAILED))
    )


def pending_step(job):
    """The generation step a job stopped at, with the prompt it would send."""
    brief = job.brief
    done = {h["stage"] for h in job.task_history}
    if brief["operation"] == "audio" or job.stage == "audio":
        # An audio-only job has one step; a video's music step follows its clips.
        finished = bool(job.task_history) if brief["operation"] == "audio" else "audio" in done
        if finished:
            return None
        label = "the audio" if brief["operation"] == "audio" else "the music"
        return {
            "kind": "music",
            "label": label,
            "prompt": brief.get("audio_prompt", ""),
            "limit": MUSIC_PROMPT_LIMIT,
        }
    segment = current_segment(job)
    if brief.get("active_generation") == "scene":
        from .generation.scene_generation import approvable, outdated_canopy_check

        target = segment or brief
        plan = target.get("reference_plan", {})
        retry = target.get("scene_retry", {})
        review = plan.get("scene_check") or retry.get("review", {})
        return {
            "kind": "scene",
            "index": segment["index"] if segment else None,
            "label": f"the scene for clip {segment['index'] + 1}" if segment else "the scene image",
            "prompt": plan.get("scene_prompt")
            or retry.get("requested_prompt")
            or target.get("prompt")
            or brief.get("generation_prompt", ""),
            "limit": PROMPT_LIMIT,
            "scene_reasons": review.get("reasons", []) if review.get("passed") is False else [],
            "approvable": approvable(plan),
            "recheck_saved": approvable(plan) and outdated_canopy_check(plan),
        }
    if segment:
        label = f"clip {segment['index'] + 1}"
        if (segment.get("repair") or {}).get("route") == "aleph":
            label = ("the corrected keyframe for " if not segment["repair"].get("keyframe") else "the video edit for ") + label
        return {
            "kind": "clip",
            "index": segment["index"],
            "label": label,
            "prompt": segment.get("prompt", ""),
            "limit": PROMPT_LIMIT,
        }
    if not brief.get("video_segments") and "visual" not in done:
        label = "the image" if brief["operation"] == "image" else "the video"
        return {
            "kind": "visual",
            "label": label,
            "prompt": brief.get("generation_prompt", ""),
            "limit": PROMPT_LIMIT,
        }
    return None


def runway_failure(job, task):
    """Keep safe codes and a recognized timeout duration, never arbitrary provider free text."""
    step = pending_step(job)
    code = str(task.get("failureCode") or "")
    code = code if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", code) else ""
    upper = code.upper()
    timeout = re.fullmatch(r"Music generation timed out after ([0-9]{1,5})s\.?", str(task.get("failure") or ""), re.I)
    if task.get("status") != "FAILED":
        why = "The task was cancelled in Runway. Generate it again below."
    elif "SAFETY" in upper or "MODERATION" in upper:
        why = "Runway's content moderation declined it. Change the prompt below, then generate it again."
    elif upper == RATE_LIMIT_CODE and timeout and step and step["kind"] == "music":
        why = (
            f"Runway's music provider timed out after {int(timeout[1])} seconds. "
            "The provider returned a rate-limit code, but reported a generation timeout. Saved clips are kept."
        )
    elif upper == RATE_LIMIT_CODE:
        why = (
            "Runway's upstream provider is rate limiting requests. Wait before retrying this step; "
            "the prompt does not need to change for this error. Saved clips are kept."
        )
    elif "INTERNAL" in upper:
        why = "Runway had an internal error. Generate it again to try a new task."
    elif upper.startswith("ASSET") or "INPUT" in upper:
        why = "Runway couldn't use the reference media. Generate it again, or create the post with another image."
    else:
        why = "Runway reported that the task failed. Generating it again usually works."
    return f"{TASK_FAILED}{step['label'] if step else 'this step'}. {why}" + (
        f" Runway code: {code}." if code else ""
    )


def retry_option(job):
    """What the In progress page offers to generate again for a failed job, or None."""
    step = pending_step(job) if job.state == "failed" else None
    if not step or not step["prompt"] or (job.task_id and not task_failed(job)):
        return None
    if rate_limited_music(job):
        step = step | {"rate_limited": True, "music_timeout": music_timed_out(job)}
    if alternate_music_available(job):
        step = step | {"alternate_audio_model": "seed_audio"}
    return step


def rate_limited_music(job):
    step = pending_step(job)
    return bool(
        task_failed(job) and step and step["kind"] == "music"
        and "The task was cancelled in Runway." not in job.error
        and re.search(r"Runway code: " + re.escape(RATE_LIMIT_CODE) + r"\.(?:\s|$)", job.error)
    )


def music_timed_out(job):
    return bool(re.search(r"Runway's music provider timed out after [0-9]+ seconds\.", job.error or ""))


def alternate_music_available(job):
    """Only a definitive failed music task can switch models; uploaded audio retains its direction."""
    return bool(
        rate_limited_music(job) and job.stage == "audio"
        and job.brief["operation"] in {"video", "video_edit"}
        and job.brief.get("soundtrack_model") == "music"
        and not job.brief.get("audio_reference_ids") and not job.brief.get("audio_fallback")
    )


def automatic_music_retries(job):
    """Consecutive provider-rate retries since the last explicit user attempt."""
    count = 0
    for failed in reversed(job.brief.get("failed_tasks", [])):
        if not failed.get("automatic") or failed.get("failure_code") != RATE_LIMIT_CODE:
            break
        count += 1
    return count


def automatic_scene_retries(job, index):
    """Corrected scenes the app has already made automatically for one clip (or the single take)."""
    return sum(
        1
        for f in job.brief.get("failed_tasks", [])
        if f.get("automatic") and f.get("stage") == "scene" and f.get("segment_index") == index
    )


def auto_retry(db, settings, job):
    """Bounded scene corrections, delayed music retries, and one alternate Runway music attempt."""
    if job.state != "failed" or not settings.media_auto_retries:
        return False
    if job.stage == "audio" and job.brief.get("audio_fallback"):
        # Never cycle models or spend another retry budget when the alternate task fails.
        if task_failed(job) and "Automatic music recovery stopped" not in job.error:
            job.error += " Automatic music recovery stopped after the Seed Audio attempt. Saved clips are kept."
            db.commit()
        return False
    if rate_limited_music(job):
        if alternate_music_available(job) and (
            music_timed_out(job) or automatic_music_retries(job) >= settings.media_auto_retries
        ):
            retry_step(db, job, pending_step(job)["prompt"], automatic=True, audio_model="seed_audio")
            return True
        if automatic_music_retries(job) >= settings.media_auto_retries:
            if "Automatic music retries exhausted" not in job.error:
                job.error += " Automatic music retries exhausted. Wait for the provider to recover, then retry the music."
                db.commit()
            return False
        retry_step(db, job, pending_step(job)["prompt"], automatic=True)
        return True
    if job.task_id:
        return False
    step = retry_option(job)
    if not step or step["kind"] != "scene" or step.get("recheck_saved"):
        return False
    from .generation.reference_grounding import current_plan

    review = (current_plan(job) or {}).get("scene_check") or {}
    if review.get("passed") is not False or not review.get("reasons"):
        return False
    conflict = str(review.get("request_conflict") or "").strip()
    if conflict:
        # Making the scene again can't fix a shot that asks for something Tudelu doesn't make.
        if "doesn't make" not in job.error:
            job.error += (
                f" The review found the shot itself asks for something Tudelu doesn't make: {conflict[:400]} "
                "Change the scene below, or plan the idea again, then generate it."
            )
            db.commit()
        return False
    target = current_segment(job) or job.brief
    # A held video's findings guide the new scene prompt. Only actual scene corrections
    # for this shot establish that a still-image defect has already been addressed.
    tried_components = []
    repair = target.get("repair") or {}
    if repair.get("route") == "scene":
        tried_components.append(set(repair.get("components") or []))
    for task in job.brief.get("failed_tasks", []):
        if task.get("stage") == "scene" and task.get("segment_index") == step["index"]:
            previous = (task.get("reference_plan") or {}).get("scene_check") or {}
            if previous.get("passed") is False:
                tried_components.append(set(previous.get("defect_components") or []))
    components = set(review.get("defect_components") or [])
    repeated = components & set().union(*tried_components)
    if repeated or (tried_components and (not components or not all(tried_components))):
        reason = (
            f"The review flagged a component already targeted for correction ({', '.join(sorted(repeated))})."
            if repeated else "The reviews do not identify which component would receive a new correction."
        )
        job.error += f" {reason} Review the saved scene against the product reference."
        db.commit()
        return False
    tries = automatic_scene_retries(job, step["index"])
    if tries >= settings.media_auto_retries:
        if "automatically" not in job.error:
            job.error += (
                f" The app already made {tries} corrected scene{'s' if tries > 1 else ''} automatically "
                "and the review still found problems."
            )
            db.commit()
        return False
    retry_step(db, job, step["prompt"], automatic=True)
    return True


def operator_edit(target, step, text):
    """Record an admin's change to a prompt the planner reads. Only the admin's own words count as
    instructions; the generated text around them does not."""
    if text == " ".join(step["prompt"].split()):
        return {}
    return {"operator_edits": [*target.get("operator_edits", []), {"before": step["prompt"], "after": text}]}


def retry_step(db, job, prompt, *, automatic=False, audio_model=""):
    """Submit the failed step again with a new seed, and the edited prompt when one is given."""
    step = retry_option(job)
    if not step:
        raise ValueError("This step can't be generated again from here. Refresh the page, or use Resume.")
    if audio_model and (audio_model != "seed_audio" or not alternate_music_available(job)):
        raise ValueError("An alternate audio model isn't available for this step. Refresh the page.")
    text = " ".join(str(prompt or "").split()) or step["prompt"]
    too_long = (
        len(text) > MUSIC_PROMPT_LIMIT
        if step["kind"] == "music"
        else len(text.encode("utf-16-le")) > PROMPT_LIMIT * 2
    )
    if too_long:
        raise ValueError(f"Keep the prompt under {step['limit']} characters")
    brief = dict(job.brief)
    brief.pop("runway_retry_at", None)
    failed = {"task_id": job.task_id, "stage": job.stage, "error": job.error[:500], "at": now().isoformat()}
    if automatic:
        failed["automatic"] = True
    if rate_limited_music(job):
        failed["failure_code"] = RATE_LIMIT_CODE
        if not audio_model:
            delay = MUSIC_RETRY_BASE_SECONDS
            if automatic:
                delay = min(delay * 2 ** automatic_music_retries(job), 1800)
            brief["runway_retry_at"] = (now() + timedelta(seconds=delay)).isoformat()
            failed["retry_delay_seconds"] = delay
    if audio_model:
        brief["audio_fallback"] = {
            "from_model": brief.get("runway_music_model", "eleven_music_v2_5"),
            "to_model": audio_model, "failed_task_id": job.task_id,
            "reason": "generation_timeout" if music_timed_out(job) else "provider_rate_limit",
            "original_prompt": step["prompt"], "automatic": automatic, "at": failed["at"],
        }
        brief["soundtrack_model"] = brief["runway_audio_model"] = audio_model
    if step["kind"] == "scene":
        from .generation.reference_grounding import current_plan

        plan = current_plan(job) or {}
        failed["reference_plan"] = plan
        target = current_segment(job) or job.brief
        retry = dict(target.get("scene_retry", {}))
        if plan:
            retry.update(
                {
                    "previous_prompt": plan.get("scene_prompt", ""),
                    "creative_changes": plan.get("creative_changes", ""),
                    "scene_requirements": plan.get("scene_requirements", []),
                    **({"scale_anchor": plan["scale_anchor"]} if plan.get("scale_anchor") else {}),
                }
            )
            if plan.get("scene_check", {}).get("passed") is False:
                retry.update(review=plan["scene_check"], scene=plan.get("scene_reference"))
        # A provider failure before a replacement exists must not erase the last visual
        # diagnosis or an operator's earlier edit on the next unchanged retry.
        if retry.get("prompt_edited") and not retry.get("operator_prompt"):
            retry["operator_prompt"] = retry.get("requested_prompt", "")
        edited = text != " ".join(step["prompt"].split())
        if edited:
            edits = retry.get("operator_edits", [])
            if not edits and retry.get("operator_prompt"):
                edits = [{"before": "", "after": retry["operator_prompt"]}]
            retry["operator_edits"] = [*edits, {"before": step["prompt"], "after": text}]
            retry["operator_prompt"] = text
        retry.update(
            {
                "requested_prompt": text,
                "prompt_edited": edited,
            }
        )
        failed["stage"] = "scene"
        if step["index"] is not None:
            failed["segment_index"] = step["index"]
            brief["video_segments"] = [
                {k: v for k, v in s.items() if k != "reference_plan"}
                | {"prompt": text, "seed": (s["seed"] + 1) % 2**32, "scene_retry": retry}
                if s["index"] == step["index"]
                else s
                for s in brief["video_segments"]
            ]
        else:
            brief.pop("reference_plan", None)
            brief["generation_prompt"], brief["seed"] = text, (brief["seed"] + 1) % 2**32
            brief["scene_retry"] = retry
    elif step["kind"] == "clip":
        segment = current_segment(job)
        repair = dict((segment or {}).get("repair") or {})
        if repair.get("route") == "aleph":
            if text != step["prompt"] or (repair.get("keyframe_check") or {}).get("passed") is False:
                repair.pop("keyframe", None)
                repair.pop("keyframe_check", None)
            repair["prompt"] = text
        failed["segment_index"] = step["index"]
        brief["video_segments"] = [
            s | {"prompt": text, "seed": (s["seed"] + 1) % 2**32} | ({"repair": repair} if repair else {})
            | operator_edit(s, step, text)
            if s["index"] == step["index"] else s
            for s in brief["video_segments"]
        ]
        if step["index"] == 0:
            brief["generation_prompt"] = text
    elif step["kind"] == "visual":
        brief["generation_prompt"], brief["seed"] = text, (brief["seed"] + 1) % 2**32
        brief |= operator_edit(brief, step, text)
    else:
        brief["audio_prompt"] = text
    brief["failed_tasks"] = [*brief.get("failed_tasks", []), failed]
    job.brief = brief
    job.task_id, job.submitted_at, job.state, job.error = "", None, "queued", ""
    db.commit()
    return job
