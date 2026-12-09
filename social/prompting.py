"""Write each Runway prompt from the admin idea and Tudelu's own sources.

Sources, by authority:
1. Rules: current owner product corrections, the selected approved facts version (products,
   brand voice, banned phrases, relevant facts), the platform profile, and fixed visual rules
   that mirror the vision gate.
2. tudelu.com: the batch's saved homepage snapshot (systems catalog, headings, image descriptions).
3. Uploaded company media marked Public: observed visual summaries of real products.
4. Previously generated Runway media: observed summaries and what happened to their posts.

The written prompt must depict one Tudelu system named in sources 1-3 (or the explicitly
selected references). Previous generations guide continuity and variety only; they never
establish what Tudelu sells. Prompts are written in the worker before the paid Runway request.
"""

import json
import re
from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from .config import profiles
from .db import now
from .facts import Facts, active, product_index
from .models import Asset, FactSheet, MediaJob, Post
from .product_rules import (
    FRAMING_GUIDANCE,
    SCOPE_REASONING,
    WEATHER_GUIDANCE,
    VisualGuidance,
    constrain_prompt,
    context_for,
    current_constraints,
    profile_for,
)
from .provider_errors import ProviderError
from .rendering_guidelines import (
    DEFAULT_VISUAL_DIRECTION,
    DOORWAY_GUIDANCE,
    MOTION_GUIDANCE,
    STRUCTURE_SELECTION,
)
from .rendering_guidelines import policy as rendering_policy
from .shared_media import media_platform
from .usage import labelled
from .video_shape import brief_shape, video_size

# promptText limit for gen4_image, gen4.5 and aleph2, in UTF-16 code units (Runway OpenAPI).
PROMPT_LIMIT = 1000
UPLOAD_LIMIT = 8
PREVIOUS_LIMIT = 6
# Bounds the extra OpenAI vision calls made for uploads that have no summary yet.
NEW_SUMMARY_LIMIT = 6

VISUAL_RULES = [
    "Show exactly one Tudelu system from the supplied sources as the clear, dominant subject.",
    "Match how tudelu.com and the uploaded media show that system: form, proportions, materials, "
    "finish and how it moves or operates. Never substitute a different kind of building or structure.",
    "Do not depict systems marked 'Coming soon' unless the admin idea names that system.",
    "Use unoccupied scenes unless the idea explicitly requests people. Requested visitors are expected subjects.",
    "Plain, unmarked surfaces: the vision gate rejects readable text, signage, logos and watermarks.",
    "Storefronts, streets, parking and other commercial settings invite generated lettering: frame them so the "
    "system and one plain, unbranded facade fill the shot, with any neighboring buildings described as blank "
    "rendered walls and greenery, windows as clear glass reflecting the sky and awnings as plain solid fabric.",
    "Photorealistic architectural photography with believable scale, physics and the requested lighting.",
]

WRITER_INSTRUCTIONS = (
    "You write the single promptText sent to Runway for one Tudelu social media image or video. "
    'Return only JSON {"system":"...","prompt":"...","sources_used":["..."],"problem":""}. '
    "system is the Tudelu system the media depicts, copied exactly as it is named in website, rules.products, "
    "rules.facts, uploaded_media or selected_references. Choose the system that best fits admin_idea; if "
    "product is not 'company', depict that product. If the idea cannot be shown with a system Tudelu offers "
    "in those sources, return empty system and prompt and explain in problem. "
    "When rules.visual_guidance is present, its global_rules and the matching product profile describe each "
    "system's construction, materials, supports and operation. Choose only a system in its products. Read them "
    "through rules.product_constraints, the owner's current instructions, which apply even when visual_guidance "
    "is absent: " + SCOPE_REASONING + " " + WEATHER_GUIDANCE + " " + FRAMING_GUIDANCE + " "
    "Return problem only for a hard limit you can't work around; otherwise depict the nearest supported "
    "option. Use references for finish and composition. The approved shot controls new settings, "
    "architecture and supported colors, finishes and configurations; reference photos do not lock the scene. "
    "Include the physical product cues in every shot; fixed louvers remain stationary "
    "in video. The camera may move. Never turn installation-angle options into operable blades. "
    "A rod-hung canopy has rods above the roof running up "
    "to higher wall anchors; bottom-supported rods are not a Tudelu configuration. Describe the correct "
    "orientation in each relevant clip. If an idea or starting image requires a forbidden configuration, "
    "return problem rather than preserve or copy it. An explicit video-edit request to correct the geometry "
    "may describe its replacement with the permitted arrangement. "
    "Ground the system's appearance in uploaded_media and selected_references summaries first (they observe "
    "real media), then in the website image descriptions. Use previous_generations only to keep a consistent "
    "look and to choose a different composition, viewpoint and setting from them; they may contain mistakes, "
    "and those with held, failed or deleted posts must never be copied. They are not evidence of what Tudelu sells. "
    "Follow visual_rules, rules.rendering_guidelines, rules.brand_voice and the direction. If the next campaign "
    "scene is specified, use it to choose what to show within the campaign brief and product rules. "
    "Respect rules.banned_phrases. "
    "Runway models do not support negative prompts: describe only what should appear, using positive "
    "wording such as 'plain unmarked surfaces' or 'an empty terrace', never 'no text' or 'without people'. "
    "Write one coherent scene in plain descriptive sentences: subject, setting, composition, lighting, mood. "
    "For video, describe one continuous shot. " + MOTION_GUIDANCE + " " + DOORWAY_GUIDANCE + " Never orbit "
    "the structure or reveal parts the opening frame doesn't show. "
    "For generated video, describe the complete requested scene, appearance and motion. The app will first "
    "create a new scene image using the supplied photos as product references, then animate that new image. "
    "For video_edit, describe the requested change to the supplied video and preserve the geometry outside that edit. "
    "Keep prompt under 900 characters. sources_used lists which sources informed it, such as "
    "'website', 'rules', 'uploaded:<asset_id>', 'reference:<asset_id>', 'previous:<asset_id>'. "
    "When requested_shot is present, depict that setting and, if named, that system and configuration. The "
    "admin approved each planned shot after it was fitted to what Tudelu offers: where admin_idea differs from "
    "a shot, follow the shot and use admin_idea for mood and intent. "
    "When storyboard is present, the video is a series of separate clips joined in order: also return "
    '"shots":[{"system":"...","prompt":"..."}] with exactly one entry per storyboard clip, in order. Each '
    "clip prompt describes one continuous shot of its own setting and one Tudelu system (the clip's named "
    "system in its configuration when given, otherwise one you choose; give clips different systems when the idea asks for several "
    "products), with what happens in it and a specific camera move for its seconds. Keep one consistent "
    "cinematic look across clips "
    "(compatible light, exposure, color grade, lens and camera pacing). Return visual_direction: a concise "
    "shared art direction for the whole film, at most 350 characters, grounded in the admin idea. Allow a "
    "deliberate mix of locations, architecture and supported colors/material finishes; preserve the same "
    "configuration only across shots of the same installation. Plan matched compositions and camera movement "
    "across cuts so the variety feels cohesive. Each clip prompt stays under 700 characters and repeats any "
    "detail it needs, because Runway sees each clip prompt alone. Every product clip will receive its own "
    "new scene image grounded in company product references. Keep the Builder's construction accurate while "
    "following each shot's requested setting and supported appearance. "
    "Set the top-level system and prompt to clip 1's. When end_card is true, the app appends the official logo "
    "afterwards, so never show logos or brand names in any clip. "
    "For campaign_references, use a compatible uploaded product as the starting point. The campaign idea "
    "controls the action and setting. If the idea leaves these open, build on what those references show. "
    "When original_candidates are supplied for a video, you may cut original photos and videos into the "
    "film alongside the new AI scenes. Do so when the idea asks for original material on screen or an "
    "original shot helps tell that story. Use an empty list when it only asks to animate a reference or "
    "when no original fits. Return original_cuts as an ordered list of {asset_id, placement: "
    "opening|middle|closing, seconds, start}. Use each chosen file once for 2 to 5 whole seconds, start 0 "
    "for photos or a playable interval of the original video. moving lists when an original video's picture "
    "moves (from, to) and share, the part of the picture that changes; start a cut while it is still and show a "
    "movement such as a wall lowering whole, since the app plays a cut up to 3 times as fast so a whole movement "
    "fits its seconds. Leave at least 2 seconds of generated footage "
    "plus 3 seconds for the logo. A middle insert needs generated footage on both sides (at least 4 seconds "
    "total). Write the generation prompt for the AI portion and match the cuts visually. An original insert cannot establish "
    "that a generated scene depicts a real installation. "
    + STRUCTURE_SELECTION
)


class WrittenShot(BaseModel):
    system: str = Field(default="", max_length=200)
    prompt: str = Field(default="", max_length=6000)


class OriginalCut(BaseModel):
    asset_id: str
    placement: Literal["opening", "middle", "closing"]
    seconds: int = Field(ge=2, le=5)
    start: float = Field(default=0, ge=0, allow_inf_nan=False)


class WrittenPrompt(BaseModel):
    system: str = Field(default="", max_length=200)
    prompt: str = Field(default="", max_length=6000)
    shots: list[WrittenShot] = Field(default_factory=list, max_length=12)
    sources_used: list[str] = Field(default_factory=list, max_length=40)
    problem: str = Field(default="", max_length=2000)
    visual_direction: str = Field(default="", max_length=1000)
    original_cuts: list[OriginalCut] = Field(default_factory=list, max_length=6)


def utf16_trim(text, limit=PROMPT_LIMIT):
    """Fit Runway's UTF-16 limit, preferring to end on a complete sentence."""
    text = " ".join(text.split())
    if len(text.encode("utf-16-le")) <= limit * 2:
        return text
    cut = text.encode("utf-16-le")[: limit * 2].decode("utf-16-le", errors="ignore")
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > limit // 2 else cut


def _summary(asset):
    saved = asset.media.get("visual_summary")
    return saved.get("summary", "") if isinstance(saved, dict) else ""


def _usable(asset, at, fixture):
    return (
        asset.media.get("mime", "").startswith(("image/", "video/"))
        and (fixture or not asset.demo_only)
        and not (asset.rights_expire_at and asset.rights_expire_at <= at)
        and not (asset.tags.get("real_customer_content") and not asset.customer_permission)
    )


def _describe(db, settings, asset, budget):
    """Return the asset's observed summary, creating one within the per-prompt budget."""
    from .visual_context import current_summary, ensure_visual_summary

    if current_summary(asset, settings):
        return _summary(asset)
    if budget[0] <= 0:
        return _summary(asset)
    budget[0] -= 1
    try:
        ensure_visual_summary(db, settings, asset)
    except Exception:
        # A missing description only narrows the context; it never blocks generation.
        return _summary(asset)
    return _summary(asset)


def _with_motion(db, settings, record):
    """An original video for the writer with when its picture moves, so a cut doesn't stop a movement such as a
    partition lowering partway (social/motion.py)."""
    from .motion import measure_footage

    asset = db.get(Asset, record["asset_id"])
    if record["kind"] != "video" or asset is None:
        return record
    try:
        measure_footage(settings, [asset])
    except Exception:
        # Unmeasured footage is cut where the writer chose, as before; it never blocks generation.
        return record
    moving = (asset.media.get("motion") or {}).get("moving", [])[:20]
    return record | {"moving": [{"from": r["from"], "to": r["to"], "share": r["share"]} for r in moving]}


def gather_sources(db, settings, job):
    """Collect the writer context and a provenance record for one queued visual job."""
    brief = job.brief
    at = now()
    fixture = brief["execution_mode"] == "fixture"
    summary_settings = settings.model_copy(update={"ai_mode": brief["execution_mode"]})
    budget = [NEW_SUMMARY_LIMIT]
    platform = media_platform(job)
    profile = profiles(settings)[platform]

    facts = Facts.model_validate(db.get(FactSheet, brief["facts_id"]).document)
    scope = {brief["product"], "company"}
    rules = {
        "facts_version": facts.version,
        "brand_voice": facts.brand_voice,
        "banned_phrases": facts.banned_phrases,
        # Caption limits stay with the caption review; the writer needs names and availability.
        "products": product_index(facts.products),
        "visual_guidance": context_for(facts.visual_guidance),
        "product_constraints": current_constraints(),
        "rendering_guidelines": rendering_policy(),
        "facts": [f.text for f in facts.facts if active(f, at) and f.product in scope][:20],
    }

    selected = []
    campaign_ids = brief.get("campaign_reference_ids", [])
    cut_ids = brief.get("original_candidates", [])
    selected_ids = dict.fromkeys(brief["reference_ids"] + campaign_ids + cut_ids)
    rejected = set(brief.get("rejected_original_ids", []))
    for asset_id in selected_ids:
        asset = db.get(Asset, asset_id)
        if asset and asset.removed_at is None and _usable(asset, at, fixture) and (
            not asset.tags.get("real_customer_content") or asset.permission_reference
        ) and (asset.rights != "not_public" or brief["rights"] == "not_public"):
            selected.append(
                {
                    "asset_id": asset.id,
                    "name": asset.original_name,
                    "tags": asset.tags,
                    "summary": _describe(db, summary_settings, asset, budget),
                    "kind": "video" if asset.media["mime"].startswith("video/") else "photo",
                    "seconds": asset.media.get("duration", 0),
                }
            )

    candidates = [
        a
        for a in db.scalars(
            select(Asset)
            .where(Asset.source == "company", Asset.rights == "public", Asset.removed_at.is_(None))
            .order_by(Asset.created_at.desc())
            .limit(60)
        ).all()
        # The logo isn't scene material, and platform copies repeat their originals.
        if _usable(a, at, fixture)
        and a.id not in selected_ids
        and a.id not in rejected
        and not a.tags.get("brand_logo")
        and "rendition" not in a.tags
    ]
    if brief["product"] != "company":
        candidates.sort(key=lambda a: a.tags.get("product") != brief["product"])
    uploaded = []
    for asset in candidates[:UPLOAD_LIMIT]:
        uploaded.append(
            {
                "asset_id": asset.id,
                "name": asset.original_name,
                "tags": asset.tags,
                "summary": _describe(db, summary_settings, asset, budget),
            }
        )

    prefix = "fixture/runway/" if fixture else "runway/"
    generated = [
        a
        for a in db.scalars(
            select(Asset)
            .where(
                Asset.source.in_(["ai_generated", "ai_edited"]),
                Asset.generator.like(prefix + "%"),
                Asset.removed_at.is_(None),
            )
            .order_by(Asset.created_at.desc())
            .limit(60)
        ).all()
        if "rendition" not in a.tags and _summary(a) and _usable(a, at, fixture)
    ][:PREVIOUS_LIMIT]
    jobs = {
        j.id: j
        for j in db.scalars(
            select(MediaJob).where(MediaJob.id.in_([a.tags.get("media_job_id") for a in generated]))
        ).all()
    }
    statuses = dict(
        db.execute(
            select(Post.id, Post.status).where(Post.id.in_([j.post_id for j in jobs.values() if j.post_id]))
        ).all()
    )
    previous = []
    for asset in generated:
        source_job = jobs.get(asset.tags.get("media_job_id"))
        post_id = source_job.post_id if source_job else None
        previous.append(
            {
                "asset_id": asset.id,
                "summary": _summary(asset),
                "platform": source_job.platform if source_job else None,
                "concept": asset.tags.get("creative_brief", {}).get("concept"),
                "post_status": statuses.get(post_id, "no post") if post_id else "no post",
                "created_at": asset.created_at.isoformat(),
            }
        )

    website = brief.get("website_snapshot") or {}
    # Mirrors the ratios chosen in runway.payload_for.
    if brief["operation"] == "image":
        orientation = "portrait" if profile.image_height > profile.image_width else "square"
    else:
        width, height = video_size(profile, brief_shape(brief, platform))
        orientation = "portrait" if height > width else "landscape"
    context = {
        "admin_idea": brief["prompt"],
        "campaign": brief["campaign"],
        "product": brief["product"],
        "content_kind": brief["kind"],
        "direction": (brief.get("direction", "") + (
            f" Next campaign scene: {brief['trend_direction']}" if brief.get("trend_direction") else ""
        )).strip(),
        "operation": brief["operation"],
        "has_start_image": brief["operation"] == "video" and bool(brief["reference_ids"]),
        "duration_seconds": brief["duration"] if brief["operation"] != "image" else None,
        "platform": job.platform,
        "platform_tone": profile.tone,
        "orientation": orientation,
        "visual_rules": VISUAL_RULES,
        "end_card": bool(brief.get("end_card")),
        **storyboard_context(brief),
        "rules": rules,
        "website": {k: website.get(k) for k in ("url", "text", "image_descriptions") if website.get(k)},
        "uploaded_media": uploaded,
        "selected_references": selected,
        "previous_generations": previous,
    }
    if campaign_ids:
        context["campaign_references"] = [a["asset_id"] for a in selected if a["asset_id"] in campaign_ids]
    if brief.get("generated_after_no_match"):
        context["media_intent"] = "Create AI design inspiration from the campaign idea and approved product guidance."
    if cut_ids and brief["duration"] >= 7:
        context["original_candidates"] = [
            _with_motion(db, settings, a) for a in selected if a["asset_id"] in cut_ids
        ]
    provenance = {
        "facts_version": facts.version,
        "visual_guidance": facts.visual_guidance.model_dump(mode="json") if facts.visual_guidance else None,
        "product_constraints": current_constraints(),
        "website": {k: website.get(k) for k in ("url", "sha256", "fetched_at", "demo_only") if k in website}
        or None,
        "uploaded_asset_ids": [u["asset_id"] for u in uploaded],
        "reference_ids": [s["asset_id"] for s in selected],
        "previous_asset_ids": [p["asset_id"] for p in previous],
    }
    return context, provenance


def storyboard_segments(brief):
    """Planned clips that each show their own setting and system (from a reviewed idea plan)."""
    if brief["operation"] != "video":
        return []
    segments = brief.get("video_segments") or []
    return segments if segments and all(s.get("shot") for s in segments) else []


def storyboard_context(brief):
    segments = storyboard_segments(brief)
    if segments:
        return {
            "storyboard": [{"clip": s["index"] + 1, "seconds": s["duration"]} | s["shot"] for s in segments]
        }
    shots = brief.get("shots") or []
    return {"requested_shot": shots[0]} if len(shots) == 1 else {}


def grounding_text(context):
    """Everything that may name a system Tudelu offers. Previous generations are excluded."""
    parts = [
        context["website"].get("text", ""),
        " ".join(context["website"].get("image_descriptions", [])),
        json.dumps(context["rules"]["products"]),
        " ".join(context["rules"]["facts"]),
        json.dumps(context["uploaded_media"]),
        json.dumps(context["selected_references"]),
    ]
    if context["product"] != "company":
        parts.append(context["product"])
    return " ".join(parts).casefold()


def grounded(name, text):
    """Whole-word match, allowing a singular form of a plural catalog name such as Pergolas."""
    name = name.casefold()
    return len(name) >= 4 and bool(re.search(r"(?<!\w)" + re.escape(name) + r"s?(?!\w)", text))


def _fixture_prompt(context):
    products = [p.get("name") for p in context["rules"]["products"] if isinstance(p, dict) and p.get("name")]
    default = (
        context["product"] if context["product"] != "company" else (products or ["architectural system"])[0]
    )
    requested = context.get("requested_shot") or {}
    system = requested.get("system") or default
    setting = f" in {requested['setting']}" if requested.get("setting") else ""
    framing = (
        f"{context['orientation'].capitalize()} framing, an unoccupied setting with plain, unmarked surfaces."
    )
    prompt = f"{context['admin_idea'].rstrip('. ')}. Subject: Tudelu {system}{setting}. {context['direction']} {framing}"
    shots = []
    for index, clip in enumerate(context.get("storyboard", [])):
        clip_system = clip.get("system") or (products[index % len(products)] if products else default)
        shots.append(
            WrittenShot(
                system=clip_system,
                prompt=f"Clip {clip['clip']}: Tudelu {clip_system} in {clip.get('setting') or 'a calm setting'}. "
                f"{context['direction']} Slow cinematic camera move. {framing}",
            )
        )
    if shots:
        system, prompt = shots[0].system, shots[0].prompt
    cuts = []
    if re.search(r"\b(original|actual)\b", context["admin_idea"], re.I):
        for item in context.get("original_candidates", []):
            if item["kind"] == "photo" or item["seconds"] >= 2:
                cuts.append(OriginalCut(asset_id=item["asset_id"], placement="opening", seconds=2))
                break
    return WrittenPrompt(system=system, prompt=prompt, shots=shots, sources_used=["rules"], original_cuts=cuts)


def _checked_system(name, context):
    name = re.sub(r"\s+", " ", name).strip()
    if context["rules"].get("visual_guidance"):
        profile_for(VisualGuidance.model_validate(context["rules"]["visual_guidance"]), name)
        return name
    if not grounded(name, grounding_text(context)):
        raise ValueError(
            f"The prompt writer chose '{name[:80]}', which is not named on tudelu.com, in the approved "
            "facts or in uploaded media. Nothing was sent to Runway. Resume to try again, or edit the idea."
        )
    return name


@labelled("prompt_writer")
def write_prompt(db, settings, job):
    """Return brief fields for the composed Runway prompt(s) and their provenance."""
    context, provenance = gather_sources(db, settings, job)
    if job.brief.get("ad_only"):
        context["content_destination"] = "Paid social advertisement"
    if settings.ads_enabled:
        from .ads.experiments import playbook

        context["approved_platform_style"] = playbook(db, job.platform)
    guidance = (VisualGuidance.model_validate(context["rules"]["visual_guidance"])
                if context["rules"].get("visual_guidance") else None)
    storyboard = storyboard_segments(job.brief)
    if job.brief["execution_mode"] == "fixture":
        written, writer = _fixture_prompt(context), "fixture/deterministic"
    else:
        from .providers import Claude

        try:
            written = WrittenPrompt.model_validate(Claude(settings).call(WRITER_INSTRUCTIONS, context))
        except (ValidationError, json.JSONDecodeError, TypeError):
            raise ProviderError(
                "The Runway prompt writer returned an unusable response. Resume the job to try again; "
                "nothing was sent to Runway.",
                provider="Claude",
                category="response",
            ) from None
        writer = settings.anthropic_model
        if written.problem.strip():
            raise ValueError("The idea conflicts with the product rules. " + written.problem.strip()[:600])
        if not written.system.strip() or not written.prompt.strip():
            raise ValueError(
                "This idea could not be matched to a Tudelu system found on tudelu.com, in the approved "
                "facts or in uploaded media. Nothing was sent to Runway. "
                + (written.problem.strip()[:400] or "Edit the idea to name a Tudelu system.")
            )
        _checked_system(written.system, context)
        if storyboard:
            if len(written.shots) != len(storyboard) or not all(
                s.system.strip() and s.prompt.strip() for s in written.shots
            ):
                raise ProviderError(
                    f"The Runway prompt writer did not return one prompt for each of the {len(storyboard)} "
                    "planned clips. Resume the job to try again; nothing was sent to Runway.",
                    provider="Claude",
                    category="response",
                )
            for shot in written.shots:
                _checked_system(shot.system, context)
    result = {
        "generation_prompt": constrain_prompt(written.prompt, profile_for(guidance, written.system), written.system),
        "depicted_system": written.system.strip(),
        "visual_direction": utf16_trim(written.visual_direction or DEFAULT_VISUAL_DIRECTION, 400),
        "prompt_writer": {
            "writer": writer,
            "written_at": now().isoformat(),
            "sources": provenance,
            "sources_used": written.sources_used,
            "visual_rules": VISUAL_RULES,
        },
    }
    if storyboard:
        clips = [
            segment
            | {
                "prompt": constrain_prompt(shot.prompt, profile_for(guidance, shot.system), shot.system),
                "system": " ".join(shot.system.split()),
                "seed": (job.brief["seed"] + segment["index"]) % (2**32),
            }
            for segment, shot in zip(storyboard, written.shots, strict=True)
        ]
        result |= {
            "video_segments": clips,
            "generation_prompt": clips[0]["prompt"],
            "depicted_system": ", ".join(dict.fromkeys(c["system"] for c in clips)),
        }
    if written.original_cuts and context.get("original_candidates"):
        from .video_segments import with_original_cuts

        result["video_segments"] = with_original_cuts(job.brief, written.original_cuts, context["original_candidates"])
    return result
