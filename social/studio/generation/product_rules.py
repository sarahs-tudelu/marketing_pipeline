"""Versioned Builder product guidance shared by generation and visual review."""

import re
from copy import deepcopy

from pydantic import BaseModel, ConfigDict, Field, model_validator

PRODUCT_CONSTRAINTS_VERSION = "tudelu-owner-visual-2026-12-02-v7"
HANGER_ROD_RULE = "canopy.hanger_rods_above"
HANGER_ROD_CUE = (
    "Any hanger rods rise above the canopy roof from its outer fascia to higher wall anchors, "
    "with clear open space underneath."
)
SCOPE_RULE = "scope.product_brief"
WEATHER_RULE = "scope.weather"
FRAMING_RULE = "scope.people_and_framing"
CANOPY_FORM_RULE = "canopy.design_geometry"
FASCIA_RULE = "canopy.outer_fascia"
SCALE_RULE = "canopy.architectural_scale"
LEGACY_PANEL_CUE = "Roof panels meet flush in one smooth, seamless surface above and below."
FASCIA_CUE = "If present, outer fascia trim is seamless along each run. Deck joints follow the design."
SCALE_CUE = "Use visible doors and windows in perspective to size deck thickness, projection and any rods' length and diameter."
DECK_SCALE_CUE = "Scale deck thickness and projection to visible doors and windows in perspective."
FASCIA_GUIDANCE = (
    "The outer fascia band trim reads as one connected finish along each run, including around corners "
    "and returns. Preserve its designed outline, profiles and miters. Breaks or visible splices across "
    "the face of that trim are defects. On the deck and soffit follow the selected material and design: "
    "panel joints, ribs, grooves, smooth finishes and open louvers are all possible. A deck joint alone "
    "passes this rule. Apply this correction over older scene requirements, prompts and repair findings "
    "that call for a seamless top or underside."
)
SCALE_GUIDANCE = (
    "Use dimensions from the selected drawing when available, otherwise use proportions visible in the "
    "product reference. Check hanger rod diameter and length, deck thickness, projection and clearance "
    "against doorways and windows visible in the same scene, accounting for perspective and depth. "
    "For canopies and pergolas record one shot-specific comparison: which member, which opening or "
    "other architectural feature, and what source establishes their relationship. Compare parallel "
    "dimensions at the same depth. Use the wall end of the roof beside the jamb rather than measuring "
    "its front edge against a distant window. Distinguish the deck edge from the deeper fascia face. "
    "Ground the head clearance at the doorway and the roof projection along receding lines. "
    "Keep those proportions consistent during camera motion. Flag visibly implausible proportions and "
    "identify the opening and member used for comparison. A view without an opening needs no invented "
    "window, door or universal dimension."
)
SUPPORT_RULE = "structure.realistic_supports"
SUPPORT_GUIDANCE = (
    "Judge supports by whether the structure looks realistic and buildable as a Tudelu design, not by an "
    "exact count. Posts stand at the corners or ends and along longer spans, so no beam or roof edge "
    "spans an implausible distance unless a wall attachment or a selected cantilever carries it. Each "
    "post reaches the ground and connects to the frame. Any realistic layout passes, even with more or "
    "fewer posts, or posts in other places, than a prompt, plan, scene requirement, approved "
    "configuration or earlier review states. The same applies to exact numbers of louvers, beams and "
    "bays within the requested footprint. An exact count is binding only when the admin's own words, the "
    "idea or an operator edit, ask for it. Never reject or regenerate a scene only because a count or "
    "spacing differs. Reject what makes a structure unrealistic or outside Tudelu's designs: a floating "
    "or ungrounded post, a span or corner left visibly unsupported, members that don't connect or that "
    "pass through each other, supports Tudelu doesn't make, or a count that changes between frames of "
    "one clip."
)
CANOPY_FORM_GUIDANCE = (
    "For canopies and pergolas the design sets the footprint, size and shape of the supports; the number "
    "and spacing of posts follow a realistic layout for it ({rule}). Rectangular, hexagonal and other "
    "custom footprints are valid at project-specific scales. "
    "Posts can be straight, angled, curved or built from connected members. Use the brief, Tudelu drawing "
    "or website design as applicable. Four corner posts are one possible layout. Older Builder examples "
    "of straight frames, post spacing and dimensions impose no shape, size or post-count limit on a depiction. "
    "Check that the chosen members connect and keep their designed shape throughout the shot."
).format(rule=SUPPORT_RULE)

# How every planner, writer and reviewer reads the Builder guidance: as a description of what Tudelu
# offers, customized to the situation the way a product brief is, with a short list of hard limits.
SCOPE_REASONING = (
    "Judge every depiction the way a Tudelu product brief is written: start from what Tudelu offers (its "
    "product families, components and options in the Builder guidance) and reason about whether the shown "
    "configuration could reasonably be specified for that situation. Customization is expected: footprint, "
    "size, height, post count and spacing, beams for longer spans, roof type (open fixed louvers, insulated "
    "solid panels or glass), building attachment, finishes, trim, lighting and accessories can all change "
    "to fit the scene, as can the setting, weather, season, time of day and people. For canopy and pergola "
    f"geometry, outer fascia trim and scale, apply {CANOPY_FORM_RULE}, {FASCIA_RULE} and {SCALE_RULE} over older "
    f"Builder guidance. For supports, apply {SUPPORT_RULE}: judge whether the structure is realistic and "
    "buildable for its design, not whether it has an exact number of posts. Builder defaults, "
    "typical values, dimensional examples and wording such as 'only when selected' describe a starting point: a "
    "supported option counts as selected once the approved plan, the prompt or the situation calls for it. "
    "Hard limits are only what Tudelu does not make: configurations the owner has ruled out (hanger rods "
    "below a canopy), operable, rotating or motorized pergola louvers, a MUTE partition that slides or folds "
    "instead of retracting vertically, a different kind of product (timber framing, a fabric awning, a tent "
    "or a generic structure) and the coming-soon families. Physically broken rendering (floating, "
    "disconnected or interpenetrating members, or geometry that changes between frames) is a defect, "
    "not a scope question. Pass anything a reasonable Tudelu product brief could specify; when unsure whether "
    "an option is offered, use the nearest supported option rather than refusing."
)
WEATHER_GUIDANCE = (
    "Weather is part of the setting: rain, snow, wind, wet paving and overcast light are allowed in any scene. "
    "Tudelu structures can be configured for weather cover. A pergola can take an insulated solid panel or "
    "glass roof, and canopies, walkways, carports and drive-through systems have solid panel roofs. Show the "
    "roof the scene needs: people kept dry in rain are under a panel or glass roof, while under open louvers "
    "rain falls between the blades. Depicting weather cover is not a caption claim; captions still use only "
    "approved facts."
)
FRAMING_GUIDANCE = (
    "People, furniture, grills, plants and vehicles may stand in front of parts of a structure, as in any "
    "lifestyle photo. Keep enough of it visible that the construction reads clearly, such as the roof edge "
    "and most supports. Partial overlap is not a defect. A member that visibly stops at an object without "
    "continuing, a floating support base, or framing that leaves the structure unreadable is."
)


def current_constraints():
    """Current owner corrections supplement, but never rewrite, immutable facts versions."""
    return {
        "version": PRODUCT_CONSTRAINTS_VERSION,
        "sources": [
            {
                "type": "owner_instruction",
                "recorded_on": "2026-11-16",
                "record": "docs/builder-visual-guidance.md#owner-correction-hanger-rod-canopies",
                "statement": "Tudelu does not offer bottom-supported hanger-rod canopies.",
            },
            {
                "type": "owner_instruction",
                "recorded_on": "2026-11-17",
                "record": "docs/builder-visual-guidance.md#owner-instruction-product-brief-scope",
                "statement": (
                    "Generate within Tudelu's product offerings, customized to fit a variety of situations "
                    "the way product briefs are. Weatherproofing a pergola is possible; a hanger-rod canopy "
                    "with its supports below the deck is not."
                ),
            },
            {
                "type": "owner_instruction",
                "recorded_on": "2026-11-24",
                "record": "docs/builder-visual-guidance.md#canopy-and-pergola-geometry",
                "statement": (
                    "Canopies and pergolas have project-specific shapes, sizes and support layouts. "
                    "The design determines the number and shape of its posts."
                ),
            },
            {
                "type": "owner_instruction",
                "recorded_on": "2026-11-25",
                "record": "docs/builder-visual-guidance.md#realistic-supports",
                "statement": (
                    "Review structures for realism within Tudelu's designs rather than an exact number of "
                    "posts. A different post count is not a reason to reject a scene."
                ),
            },
            {
                "type": "owner_instruction",
                "recorded_on": "2026-12-01",
                "record": "docs/builder-visual-guidance.md#outer-fascia-and-architectural-scale",
                "statement": (
                    "Seamless finish applies to the outer fascia band trim. Scale rods and decks "
                    "against doorways and windows in the rendering."
                ),
            },
        ],
        "rules": [{"id": SCOPE_RULE, "instruction": SCOPE_REASONING},
                  {"id": WEATHER_RULE, "instruction": WEATHER_GUIDANCE},
                  {"id": FRAMING_RULE, "instruction": FRAMING_GUIDANCE},
                  {"id": CANOPY_FORM_RULE, "instruction": CANOPY_FORM_GUIDANCE},
                  {"id": SUPPORT_RULE, "instruction": SUPPORT_GUIDANCE},
                  {"id": FASCIA_RULE, "instruction": FASCIA_GUIDANCE},
                  {"id": SCALE_RULE, "instruction": SCALE_GUIDANCE}, {
            "id": HANGER_ROD_RULE,
            "instruction": (
                "For any rod-hung canopy, hanger/tie rods must run entirely ABOVE the canopy roof, from "
                "its outer fascia up to wall anchors higher on the facade. Tudelu does not offer bottom-"
                "supported hanger-rod canopies: never show rods or rod-like diagonal braces beneath the "
                "roof, running from a lower wall anchor up to the underside or outer edge. Keep this "
                "orientation throughout every clip, including canopy components in sunshades, walkways, "
                "drive-through systems and carports. This restriction does not prohibit ground-supported posts "
                "or a separately approved cantilever configuration; follow their selected product rules. "
                "Do not reinterpret a lower diagonal rod as an approved cantilever. These owner "
                "corrections override conflicting creative requests, older support descriptions, website "
                "examples, uploaded references and previous generations. They restrict depictions and "
                "do not supply new caption facts or engineering approval."
            ),
        }],
    }


class RuleSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    repository: str
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ProductRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    instruction: str = Field(min_length=1, max_length=2000)
    source_ids: list[str] = Field(min_length=1)


class ProductProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str
    name: str
    aliases: list[str] = []
    prompt_cue: str = Field(min_length=1, max_length=420)
    rules: list[ProductRule] = Field(min_length=1)

    @property
    def generation_cue(self):
        # Retain the product-specific details of saved Builder cues while applying the owner's geometry update.
        if self.product_id in {"pergolas", "canopies", "carports", "walkways", "drive_through"}:
            return (
                self.prompt_cue.replace("crisp straight mitered fascia", "the selected fascia profile")
                .replace("a straight mitered fascia frame", "the selected perimeter frame")
                .replace("straight mitered fascia", "the selected fascia profile")
            )
        return self.prompt_cue


class VisualGuidance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str
    reviewed_on: str
    purpose: str
    sources: list[RuleSource] = Field(min_length=1)
    global_rules: list[ProductRule] = Field(min_length=1)
    products: list[ProductProfile] = Field(min_length=1)

    @model_validator(mode="after")
    def source_links(self):
        sources = {s.id for s in self.sources}
        if len(sources) != len(self.sources):
            raise ValueError("Visual guidance source IDs must be unique")
        rules = self.global_rules + [r for p in self.products for r in p.rules]
        if len({r.id for r in rules}) != len(rules):
            raise ValueError("Visual guidance rule IDs must be unique")
        if any(set(r.source_ids) - sources for r in rules):
            raise ValueError("Visual guidance rules must cite a recorded source")
        owners = {}
        for p in self.products:
            for name in [p.product_id, p.name, *p.aliases]:
                key = normalize(name)
                if not key or (key in owners and owners[key] != p.product_id):
                    raise ValueError("Visual product names must resolve to one family")
                owners[key] = p.product_id
        if len({p.product_id for p in self.products}) != len(self.products):
            raise ValueError("Visual product IDs must be unique")
        return self


def normalize(name):
    return re.sub(r"[^\w]+", " ", str(name).casefold().replace("_", " ")).strip()


def profile_for(guidance, name):
    if not guidance:
        return None
    key = normalize(name)
    for p in guidance.products:
        if key in {normalize(n) for n in [p.product_id, p.name, *p.aliases]}:
            return p
    raise ValueError(
        f"'{name}' has no approved Builder visual profile in this facts version. "
        "Choose a supported product before generating media."
    )


def depiction_instruction(rule_id, instruction):
    """Apply current owner guidance when reading archived design rules."""
    if rule_id == "canopy.roof":
        return instruction.replace("Use real panel seams", "Use reference-appropriate deck joints")
    if rule_id == "canopy.seamless_panels":
        return FASCIA_GUIDANCE
    return instruction


def context_for(guidance):
    if not guidance:
        return None
    data = guidance.model_dump(mode="json") if isinstance(guidance, VisualGuidance) else deepcopy(guidance)
    for product in data.get("products", []):
        for rule in product.get("rules", []):
            rule["instruction"] = depiction_instruction(rule["id"], rule["instruction"])
    return data


def canopy_family(system):
    return bool(re.search(r"\b(canopy|canopies|pergolas?|sunshades?|walkways?|carports?|drive through)\b", normalize(system)))


def finish_and_scale_cue(system, *, rods=True):
    return f"{FASCIA_CUE} {SCALE_CUE if rods else DECK_SCALE_CUE}" if canopy_family(system) else ""


def strip_finish_cues(prompt):
    for cue in (LEGACY_PANEL_CUE, FASCIA_CUE, SCALE_CUE, DECK_SCALE_CUE):
        prompt = prompt.replace(cue, "")
    return " ".join(prompt.split())


def update_canopy_prompt(prompt, system, *, scale_cue="", rods=None):
    """Apply current finish and scale to archived motion prompts and targeted edits."""
    from .prompting import PROMPT_LIMIT, utf16_trim

    cue = finish_and_scale_cue(system, rods=rods is not False)
    if not cue:
        return utf16_trim(prompt)
    prompt = strip_finish_cues(prompt)
    if scale_cue:
        prompt = prompt.replace(scale_cue, "").strip()
        cue = scale_cue + " " + cue
    keep_rods = HANGER_ROD_CUE in prompt if rods is None else rods
    prompt = prompt.replace(HANGER_ROD_CUE, "").strip()
    if keep_rods:
        cue += " " + HANGER_ROD_CUE
    return (utf16_trim(prompt, PROMPT_LIMIT - len(cue.encode("utf-16-le")) // 2 - 1) + " " + cue).strip()


def constrain_prompt(prompt, profile, system="", *, scale_cue=""):
    """Reserve space for product identity; never truncate away its physical cues."""
    from .prompting import PROMPT_LIMIT, utf16_trim

    prompt = " ".join(prompt.split())
    cues = [profile.generation_cue] if profile else []
    if scale_cue:
        prompt = prompt.replace(scale_cue, "").strip()
        cues.append(scale_cue)
    if finish := finish_and_scale_cue(profile.product_id if profile else system):
        prompt = strip_finish_cues(prompt)
        cues.append(finish)
    subject = normalize(f"{profile.product_id if profile else system} {prompt}")
    if re.search(r"\b(canopy|canopies|sunshades?|walkways?|carports?|drive through|hanger rods?|tie rods?)\b", subject):
        cues.append(HANGER_ROD_CUE)
    if not cues:
        return utf16_trim(prompt)
    for cue in reversed(cues):
        if prompt.endswith(cue):
            prompt = prompt[: -len(cue)].strip()
    if profile:
        # An edited or queued prompt can still end with the original snapshot's cue.
        prompt = prompt.removesuffix(profile.prompt_cue).strip()
    cue = " ".join(cues)
    remaining = PROMPT_LIMIT - len(cue.encode("utf-16-le")) // 2 - 1
    return (utf16_trim(prompt, remaining) + " " + cue).strip()


def enforce_job_prompt(db, job):
    """Also cover edited/retried prompts before submission, preserving their audit record."""
    from social.facts import Facts
    from social.models import FactSheet

    from .video_segments import current_segment

    if job.stage != "visual" or job.brief["operation"] == "audio":
        return
    guidance = Facts.model_validate(db.get(FactSheet, job.brief["facts_id"]).document).visual_guidance
    segment = current_segment(job)
    system = (segment or {}).get("system") or (segment or {}).get("shot", {}).get("system")
    system = system or job.brief.get("depicted_system") or job.brief["product"]
    profile = profile_for(guidance, system)
    target = segment or job.brief
    plan = target.get("reference_plan", {})
    planned_prompt = target.get("prompt") if segment else job.brief["generation_prompt"]
    if plan and plan.get("prompt") == planned_prompt:
        # Reference planning has already composed and saved the exact selected configuration.
        # Re-appending generic options here changes the cache key and discards a paid scene.
        pass
    elif segment and segment.get("prompt"):
        segments = [
            s | {"prompt": constrain_prompt(s["prompt"], profile, system)} if s["index"] == segment["index"] else s
            for s in job.brief["video_segments"]
        ]
        job.brief = job.brief | {"video_segments": segments}
    else:
        job.brief = job.brief | {
            "generation_prompt": constrain_prompt(job.brief["generation_prompt"], profile, system)
        }
    if guidance:
        job.brief = job.brief | {"visual_guidance_version": guidance.version}
    job.brief = job.brief | {"product_constraints": current_constraints()}
    db.commit()
