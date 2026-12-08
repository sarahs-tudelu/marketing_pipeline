"""Turn an admin's free-text idea into a reviewable media plan before anything is generated.

The plan sets the format (image, video or video edit), the finished length, the clips (a setting
and a Tudelu system for each) and the soundtrack direction. Every video has sound (calm ambient music
unless the idea asks for other music) and ends with a cut to the Tudelu logo. Explicit signals in the
idea, such as "30 second reel" or "music", always win over a model's reading, so an idea that asks
for video can no longer become a single image by default.
"""

import json
import math
import re
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from .db import now
from .facts import Facts, active, product_index
from .models import FactSheet
from .product_rules import SCOPE_REASONING, WEATHER_GUIDANCE, context_for, current_constraints, profile_for
from .provider_errors import ProviderError
from .rendering_guidelines import policy as rendering_policy
from .runway import video_clip_limit
from .usage import labelled
from .video_shape import requested_shapes, shape_note

END_CARD_SECONDS = 3
MAX_CLIPS = 9
# Finished clips can be trimmed from the model's supported generated lengths.
MIN_CLIP_SECONDS = 2

FORMATS = {
    "auto": "Let the idea decide",
    "image": "Image",
    "video": "Video",
    "video_edit": "Re-render an uploaded video with AI",
    "real": "Real project (your own media)",
}
STYLES = {
    "auto": "Let the idea decide",
    "promotional": "Promotional",
    "non_promotional": "Editorial / non-promotional",
}

_VIDEO = re.compile(
    r"\b(videos?|clips?|reels?|footage|films?|montage|animat\w*|time-?lapse|b-roll|slow[- ]?motion|"
    r"tiktoks?|cinematic series|fly-?through|walk-?through)\b",
    re.I,
)
_IMAGE = re.compile(r"\b(photos?|photographs?|images?|pictures?|stills?|posters?|graphics?)\b", re.I)
_SOURCE_MEDIA = re.compile(
    r"\b(?:photos?|images?|videos?|footage|clips?)\s*(?:/|and|or)\s*(?:photos?|images?|videos?|footage|clips?)\b"
    r"|\b(?:our|uploaded|library|reference|source|original|existing|real)\s+(?:videos?|footage|clips?)\b", re.I
)
_SOUND = re.compile(
    r"\b(music|musical|soundtrack|song|melody|instrumental|piano|guitar|strings|beats?|audio|"
    r"ambient (?:sound|track|audio)s?|sound ?bed)\b",
    re.I,
)
_NEGATED = re.compile(r"\b(no|without|silent|mute|muted)\b(\s+\w+){0,2}\s*$", re.I)
_VOCALS = re.compile(r"\b(vocals?|singing|sung|lyrics|voice-?over|narration|narrator|choir)\b", re.I)
_LOGO = re.compile(r"\b(logo|end ?card|end slate|brand(?:ing)? (?:card|slate|sting))\b", re.I)
_EDIT = re.compile(r"\b(edit|re-?edit|recut|re-?cut|trim|restyle|rework|transform)\b", re.I)
_ALL_PRODUCTS = re.compile(
    r"\b(all|every|each|whole|full|entire)\b[\w\s]{0,30}?\b(products?|systems?|offerings?|range|line-?up|"
    r"solutions?|catalog(?:ue)?)\b|\bline-?up\b",
    re.I,
)
# Ideas about the company's own work: these use real media from the library, not AI.
_REAL = re.compile(
    r"\b(our|own|real|actual|completed|finished|recent|past|existing|uploaded)\s+(?:\w+\s+){0,2}?"
    r"(projects?|installs?|installations?|footage|photos?|pictures?|videos?|clips?|work|jobs?|builds?)\b"
    r"|\binstall(?:ation|ing)?\s+(?:process|day|footage|steps?)\b|\bprocess of install\w*"
    r"|\b(behind the scenes|on[- ]site|job ?site|site visit|case stud(?:y|ies)|before and after|"
    r"progress (?:photos?|shots?|videos?))\b",
    re.I,
)
_REAL_NEGATED = re.compile(
    r"\b(?:not|never|without|avoid|instead of|rather than|do not|don['’]t)\s+"
    r"(?:(?:a|an|the|any|use|using|show|showing|include|including|have|of|from|"
    r"photos?|videos?|footage|images?|pictures?|our|my|these|those)\s+){0,6}$",
    re.I,
)
_EDITORIAL = re.compile(
    r"\b(editorial|inspiration|inspiring|behind the scenes|educational|how-to|tips?|non-?promotional)\b", re.I
)
# A length in seconds, or a range such as "3-5 seconds", "3 to 5 secs" or "between 3 and 5 seconds".
_SECONDS = re.compile(
    r"(?<![\d.])(?:\bbetween\s+)?(\d{1,3}(?:\.\d+)?)\s*(?:s|secs?|seconds?)?\s*(?:-|–|—|\bto\b|\band\b)\s*"
    r"(\d{1,3}(?:\.\d+)?)\s*-?\s*(?:s|secs?|seconds?)\b"
    r"|(?<![\d.])(\d{1,3}(?:\.\d+)?)\s*-?\s*(?:s|secs?|seconds?)\b",
    re.I,
)
# Lengths that are per clip rather than the finished length: "3-5 second clips", "5-second shots",
# "clips of about 4 seconds", "each clip 3 seconds", "4 seconds each" or "4 seconds per clip".
_CLIP_NOUN = r"(?:clips?|shots?|cuts?|segments?|snippets?|scenes?)"
_PER_CLIP_AFTER = re.compile(
    rf"^\s*(?:-?\s*long\s+)?(?:video\s+)?{_CLIP_NOUN}\b|^\s*(?:long\s+)?(?:each|apiece|per\s+{_CLIP_NOUN})\b", re.I
)
_PER_CLIP_BEFORE = re.compile(
    rf"\b{_CLIP_NOUN}\s+(?:(?:of|lasting|at|that\s+last|are|is|about|around|roughly|approximately|between|"
    rf"under|up\s+to)\s+){{0,3}}$",
    re.I,
)
MAX_CLIP_SECONDS = 30
_MINUTES = re.compile(r"(?<![\d.])(\d{1,2})\s*-?\s*(?:mins?|minutes?)\b", re.I)
_LEADING_VERB = re.compile(
    r"^(please\s+)?(create|make|generate|produce|build|design|show|film|shoot|render|give me|i want|we want|"
    r"we need|i need)\s+(a|an|the|some)?\s*",
    re.I,
)
_ARTICLE = re.compile(r"^(a|an|the|in|at|on|by|near|inside|outside)\s+", re.I)


def _text(value, limit):
    return " ".join(str(value or "").split())[:limit]


class Shot(BaseModel):
    setting: str = Field(default="", max_length=160)
    system: str = Field(default="", max_length=120)
    # The Tudelu configuration chosen for this setting, e.g. a panel roof for rain. Once approved on the
    # plan page it is the selection every later prompt writer and reviewer works from.
    configuration: str = Field(default="", max_length=240)

    @field_validator("setting", mode="before")
    @classmethod
    def clean_setting(cls, value):
        return _text(value, 160)

    @field_validator("configuration", mode="before")
    @classmethod
    def clean_configuration(cls, value):
        return _text(value, 240)

    @field_validator("system", mode="before")
    @classmethod
    def clean_system(cls, value):
        return _text(value, 120)


class IdeaPlan(BaseModel):
    title: str = Field(default="", max_length=200)
    operation: Literal["image", "video", "video_edit", "real"] = "image"
    duration: int = Field(default=10, ge=3, le=90)
    kind: Literal["promotional", "non_promotional"] = "promotional"
    shots: list[Shot] = Field(default_factory=list, max_length=30)
    soundtrack: str = Field(default="", max_length=1800)
    end_card: bool = False
    available_systems: list[str] = Field(default_factory=list, max_length=60)
    notes: list[str] = Field(default_factory=list, max_length=20)
    # Parts of the idea Tudelu doesn't make, each with what the plan shows instead.
    conflicts: list[str] = Field(default_factory=list, max_length=20)
    planner: str = ""
    # The admin's own photo or video is posted as it is; nothing is generated.
    as_uploaded: bool = False
    # Your own video: the app's ambient music replaces its sound. silent_video: it has no sound.
    ambient_music: bool = False
    silent_video: bool = False
    # Real project posts: photo or video, the edit the vision model planned, and what the search found.
    real_format: Literal["", "photo", "video"] = ""
    real_edit: dict = Field(default_factory=dict)
    real_matches: list[dict] = Field(default_factory=list, max_length=40)
    real_sounds: list[str] = Field(default_factory=list, max_length=3)

    @field_validator("title", mode="before")
    @classmethod
    def clean_title(cls, value):
        return _text(value, 200)

    @field_validator("duration", mode="before")
    @classmethod
    def clamp_duration(cls, value):
        return max(3, min(90, int(value))) if isinstance(value, int | float) else value

    @field_validator("notes", "available_systems", "conflicts", mode="before")
    @classmethod
    def clean_lists(cls, value):
        return [_text(v, 200) for v in value if _text(v, 200)][:20] if isinstance(value, list) else value


PLANNER_INSTRUCTIONS = (
    "You plan one Tudelu social media post from an admin's idea before any media is generated. "
    'Return only JSON {"title":"...","operation":"image|video|video_edit","duration":30,'
    '"kind":"promotional|non_promotional","shots":[{"setting":"...","system":"...","configuration":"..."}],'
    '"soundtrack":"...","end_card":false,"available_systems":["..."],"notes":["..."],"conflicts":["..."]}. '
    "operation: use requested_format unless it is auto. For auto, choose video when the idea asks for motion, "
    "clips, a reel, footage, music or a length in seconds; video_edit only when has_video_reference is true and "
    "the idea asks to edit that video; otherwise image. "
    "duration: the finished length in whole seconds (3-90) for video, including any end card. Use the length "
    "stated in the idea; otherwise about 6 seconds per clip, or 10 for a single shot. A length per clip "
    "(explicit_signals.clip_seconds, from wording such as '3-5 second clips') is how long each clip lasts, not "
    "the finished length: plan enough clips of that length. "
    "shots: for video, one entry per clip in viewing order, at most max_clips. Each clip lasts at least "
    "2 seconds. For an image, exactly one entry. setting is a short concrete place with time of day and mood, "
    "for example 'residential backyard in soft morning light'. system is a Tudelu system copied exactly as "
    "named in catalog (website, products or facts). Never invent a system and never pick one labeled "
    "'Coming soon' unless the idea names it. When the idea asks for all or several products, give each clip a "
    "different available system. Use an empty system to let the later prompt writer choose. "
    "soundtrack: a music direction (mood, instruments, tempo; no artist or song names) only when the idea asks "
    "for music or sound; otherwise empty, and the app picks calm ambient music. Every video has sound. "
    "end_card: true for every video; the app always ends videos with a cut to the official uploaded logo. "
    "The generator never draws logos. "
    "kind: use requested_style unless it is auto; introductions, launches and offers are promotional. "
    "When catalog.visual_guidance is present, use only its product profiles. Apply catalog.product_constraints, "
    "the owner's current instructions, to read them: " + SCOPE_REASONING + " " + WEATHER_GUIDANCE + " "
    "configuration: for each shot with a system, the Tudelu configuration that fits its setting and the "
    "idea, in one short phrase of visible choices, for example 'black pergola with an insulated solid panel "
    "roof for rain cover' or 'white canopy on above-roof hanger rods'. Choose supported options "
    "the situation needs instead of dropping part of the idea; leave details the idea doesn't need empty. "
    "Describe supports by type, such as 'on corner posts', not an exact post count, unless the idea asks "
    "for a number. "
    "Keep the configuration the same across shots of the same installation. "
    "conflicts: only parts of the idea past a hard limit (something Tudelu doesn't make, such as hanger "
    "rods below a canopy or opening pergola louvers), each as one plain sentence naming the request and "
    "what the plan shows instead. Customizations, weather and people are never conflicts. Fixed pergola "
    "louvers do not operate; use camera motion to show them. This guidance is for depiction, not "
    "engineering certification or new caption claims. "
    "Follow catalog.rendering_guidelines: company photos guide product construction while the user's idea "
    "controls new scenes. Plan a varied mix of requested locations, architecture and Builder-supported "
    "configurations, colors and finishes, with compatible lighting, palette, framing and camera pacing across "
    "cuts. The app generates new scene images before animation; do not limit settings to the reference photos. "
    "Preserve the configuration across views of the same installation and keep every structure Builder-correct. "
    "available_systems: every system the catalog shows as currently offered (not 'Coming soon'). "
    "title: a short internal post name, at most 60 characters. "
    "notes: 2-6 short plain-language notes on how you read the idea, for example "
    "\"'30 second reel' -> a 30-second video\". The app sets the video's shape (vertical 9:16 or landscape "
    "16:9) from the platforms and any shape the idea names; don't add notes about it."
)


def _clauses(text):
    return [c.strip() for c in re.split(r"[.;:!?\n]+", text) if c.strip()]


def _list_items(clause):
    items = [i.strip(" -'\"") for i in re.split(r",|\band\b|\bor\b|/", clause)]
    items = [
        _ARTICLE.sub("", i).strip()
        for i in items
        if i and not re.fullmatch(r"etc\.?|and so on|more", i, re.I)
    ]
    return [i for i in items if i]


def _name_pattern(key):
    """Whole-word match for a catalog name in singular or plural form."""
    stem = key[:-1] if key.endswith("s") and not key.endswith("ss") else key
    return re.compile(r"(?<!\w)" + re.escape(stem) + r"s?(?!\w)")


def campaign_video_signals(idea):
    """An idea can name source footage while leaving the campaign's output format open."""
    return read_signals(_SOURCE_MEDIA.sub("media", idea))


def read_signals(idea, catalog=()):
    """Deterministic readings of explicit requests in the idea."""
    text = " ".join(idea.split())
    seconds = clip_seconds = None
    for match in _SECONDS.finditer(text):
        low, high = (float(match.group(1)), float(match.group(2))) if match.group(2) else (float(match.group(3)),) * 2
        if _PER_CLIP_AFTER.search(text[match.end():]) or _PER_CLIP_BEFORE.search(text[: match.start()]):
            if clip_seconds is None:
                low, high = sorted((max(1.0, min(MAX_CLIP_SECONDS, low)), max(1.0, min(MAX_CLIP_SECONDS, high))))
                clip_seconds = [low, high]
        elif seconds is None:
            # A range for the whole video, such as "a 15-30 second reel", is read as its longest length.
            seconds = round(max(low, high))
    if seconds is None:
        if match := _MINUTES.search(text):
            seconds = int(match.group(1)) * 60
        elif re.search(r"\bhalf a minute\b", text, re.I):
            seconds = 30
        elif re.search(r"\b(a|one)[- ]minute\b", text, re.I):
            seconds = 60
    sound, silent = "", False
    for clause in _clauses(text):
        if not (found := _SOUND.search(clause)):
            continue
        if _NEGATED.search(clause[: found.start()]):
            silent = True
            continue
        # Keep the music direction itself, not the surrounding request.
        prefix = clause[: found.start()].split(",")[-1]
        prefix = re.split(r"\b(?:with|and|plus|over|under|to)\b", prefix, flags=re.I)[-1]
        sound = (prefix + clause[found.start() :]).strip(" ,")
        break
    names = {n.casefold(): n for n in catalog if n}
    patterns = {key: _name_pattern(key) for key in names}
    # Catalog systems named anywhere in the idea, in the order they appear.
    found = sorted((m.start(), names[k]) for k, p in patterns.items() if (m := p.search(text.casefold())))
    systems = [name for _, name in found]
    settings = []
    for clause in _clauses(text):
        items = _list_items(clause)
        if len(items) < 2 or any(len(i.split()) > 4 for i in items):
            continue
        settings += [i for i in items if not any(p.fullmatch(i.casefold()) for p in patterns.values())]
    return {
        "video": bool(_VIDEO.search(text)) or seconds is not None or clip_seconds is not None or bool(sound),
        "image": bool(_IMAGE.search(text)),
        "edit": bool(_EDIT.search(text)),
        "seconds": None if seconds is None else max(3, min(90, seconds)),
        "seconds_requested": seconds,
        # How long each clip lasts, [shortest, longest], when the idea says so; not the finished length.
        "clip_seconds": clip_seconds,
        "soundtrack": sound[:400],
        "silent": silent,
        "vocals": bool(_VOCALS.search(text)),
        "end_card": bool(_LOGO.search(text)),
        # The video shapes the idea asks for, for every platform ("") or named ones (social/video_shape.py).
        "shapes": requested_shapes(text),
        "all_products": bool(_ALL_PRODUCTS.search(text)),
        "editorial": bool(_EDITORIAL.search(text)),
        # A mention such as "design inspiration, not a finished project" isn't a request for originals.
        # Evaluate each mention separately so "use our photos, not our installation footage" stays real.
        "real": any(not _REAL_NEGATED.search(text[:match.start()]) for match in _REAL.finditer(text)),
        "settings": list(dict.fromkeys(settings))[:MAX_CLIPS],
        "systems": list(dict.fromkeys(systems))[:MAX_CLIPS],
    }


def default_title(idea):
    first = _clauses(idea)[0] if _clauses(idea) else idea
    first = _LEADING_VERB.sub("", " ".join(first.split()))
    first = first[:1].upper() + first[1:]
    if len(first) <= 60:
        return first or "Post idea"
    return first[:60].rsplit(" ", 1)[0].rstrip(",;") + "…"


def clip_limits(duration, end_card):
    clip_seconds = duration - (END_CARD_SECONDS if end_card else 0)
    return clip_seconds, max(1, min(MAX_CLIPS, clip_seconds // MIN_CLIP_SECONDS))


def catalog_for(db, facts_id, snapshot, product):
    sheet = db.get(FactSheet, facts_id)
    facts = Facts.model_validate(sheet.document) if sheet else None
    products = [
        p.get("name") for p in (facts.products if facts else []) if isinstance(p, dict) and p.get("name")
    ]
    at = now()
    if facts and facts.visual_guidance:
        products = [p.name for p in facts.visual_guidance.products]
    return {
        "website": {k: snapshot.get(k) for k in ("url", "text", "image_descriptions") if snapshot.get(k)},
        # Names and availability only: claim limits are caption rules, not drawing rules.
        "products": product_index(facts.products) if facts else [],
        "product_names": products,
        "visual_guidance": context_for(facts.visual_guidance) if facts else None,
        "product_constraints": current_constraints(),
        "rendering_guidelines": rendering_policy(),
        "facts": [f.text for f in facts.facts if active(f, at) and f.product in {product, "company"}][:20]
        if facts
        else [],
    }


def _grounding(catalog, product):
    parts = [
        catalog["website"].get("text", ""),
        " ".join(catalog["website"].get("image_descriptions", [])),
        json.dumps(catalog["products"]),
        " ".join(catalog["facts"]),
    ]
    if product != "company":
        parts.append(product)
    return " ".join(parts).casefold()


def _grounded(name, text):
    name = name.casefold()
    return len(name) >= 4 and bool(re.search(r"(?<!\w)" + re.escape(name) + r"s?(?!\w)", text))


def _rule_plan(idea, signals, catalog, product, has_video_reference):
    systems = signals["systems"]
    if not systems and signals["all_products"]:
        systems = catalog["product_names"]
    if not systems and product != "company":
        systems = [product]
    settings = signals["settings"]
    count = max(len(settings), len(systems))
    shots = [
        Shot(
            setting=settings[i % len(settings)] if settings else "",
            system=systems[i % len(systems)] if systems else "",
        )
        for i in range(min(count, MAX_CLIPS))
    ]
    operation = (
        "video_edit" if has_video_reference and signals["edit"] else "video" if signals["video"] else "image"
    )
    end = operation != "image"
    each = math.ceil(signals["clip_seconds"][1]) if signals.get("clip_seconds") else 6
    duration = signals["seconds"] or (
        min(90, max(5, len(shots) * each + (END_CARD_SECONDS if end else 0))) if len(shots) > 1 else 10
    )
    return IdeaPlan(
        title=default_title(idea),
        operation=operation,
        duration=duration,
        kind="non_promotional" if signals["editorial"] else "promotional",
        shots=shots,
        soundtrack=signals["soundtrack"],
        end_card=end,
        available_systems=catalog["product_names"],
        planner="rules",
    )


@labelled("idea_plan")
def plan_idea(
    db,
    settings,
    *,
    idea,
    requested_format="auto",
    requested_style="auto",
    product="company",
    facts_id="",
    snapshot=None,
    has_video_reference=False,
    has_logo=False,
    platforms=(),
):
    """Return a reviewable IdeaPlan. Live mode asks Claude; explicit signals in the idea always win."""
    if requested_format not in FORMATS:
        raise ValueError("Choose a format: let the idea decide, image, video or edit an uploaded video")
    if requested_style not in STYLES:
        raise ValueError("Choose a content style")
    catalog = catalog_for(db, facts_id, snapshot or {}, product)
    signals = read_signals(idea, catalog["product_names"])
    if settings.ai_mode == "live":
        from .providers import Claude

        context = {
            "idea": idea,
            "requested_format": requested_format,
            "requested_style": requested_style,
            "product_focus": product,
            "platforms": list(platforms),
            "has_video_reference": has_video_reference,
            "logo_available": has_logo,
            "end_card_seconds": END_CARD_SECONDS,
            "max_clips": MAX_CLIPS,
            "explicit_signals": signals,
            "catalog": {k: catalog[k] for k in ("website", "products", "facts", "visual_guidance", "product_constraints", "rendering_guidelines")},
        }
        try:
            plan = IdeaPlan.model_validate(Claude(settings).call(PLANNER_INSTRUCTIONS, context))
        except (ValidationError, json.JSONDecodeError, TypeError):
            raise ProviderError(
                "The idea planner returned an unusable response. Try again; nothing was generated.",
                provider="Claude",
                category="response",
            ) from None
        plan.planner = settings.anthropic_model
    else:
        plan = _rule_plan(idea, signals, catalog, product, has_video_reference)
    result = finalize(
        plan,
        signals,
        idea,
        requested_format,
        requested_style,
        has_video_reference,
        _grounding(catalog, product),
    )
    if catalog["visual_guidance"]:
        from .product_rules import VisualGuidance

        guidance = VisualGuidance.model_validate(catalog["visual_guidance"])
        for shot in result.shots:
            if shot.system:
                profile_for(guidance, shot.system)
        result.available_systems = [p.name for p in guidance.products]
    return result


def finalize(plan, signals, idea, requested_format, requested_style, has_video_reference, grounding):
    notes = [n.strip()[:200] for n in plan.notes if n.strip()][:6]
    operation = plan.operation
    if requested_format != "auto":
        operation = requested_format
    elif operation == "image" and signals["video"]:
        operation = "video"
        notes.append("Your idea asks for motion, clips, music or a length, so this is a video.")
    if operation == "video_edit" and not has_video_reference and requested_format == "auto":
        operation = "video"
    duration = plan.duration
    if signals["seconds"] and operation != "image":
        if duration != signals["seconds"]:
            notes.append(f"Length set to {signals['seconds']} seconds as written in your idea.")
        duration = signals["seconds"]
    if signals["seconds_requested"] and signals["seconds_requested"] > 90 and operation != "image":
        notes.append("Videos can be at most 90 seconds, so the length was shortened.")
    # Every video ends with a cut to the logo.
    end_card = operation != "image"
    if end_card and duration < END_CARD_SECONDS + MIN_CLIP_SECONDS:
        duration = END_CARD_SECONDS + MIN_CLIP_SECONDS
    soundtrack = (
        ""
        if operation == "image" or (signals["silent"] and not signals["soundtrack"])
        else (plan.soundtrack.strip() or signals["soundtrack"])
    )
    if operation != "image" and signals["silent"] and not soundtrack:
        notes.append("Every video has sound, so this one gets calm ambient music instead of silence.")
    if operation == "image" and (signals["soundtrack"] or signals["end_card"]):
        notes.append("Images can't carry music or a logo end card; choose Video to include them.")
    if operation != "image" and signals.get("shapes"):
        notes.append(shape_note(signals["shapes"]))
    shots, dropped = [], []
    for shot in plan.shots:
        if shot.system and not _grounded(shot.system, grounding):
            dropped.append(shot.system)
            # The configuration described the dropped system, so the writer chooses afresh.
            shot = Shot(setting=shot.setting)
        if shot.setting or shot.system:
            shots.append(shot)
    if dropped:
        notes.append(
            "Not found on tudelu.com or in the approved facts, so the prompt writer will choose instead: "
            + ", ".join(dict.fromkeys(dropped))[:200]
        )
    if operation == "image":
        shots = shots[:1]
    elif operation == "video_edit":
        shots = []
    else:
        clip_seconds, max_clips = clip_limits(duration, end_card)
        if len(shots) > max_clips:
            notes.append(
                f"{len(shots)} clips don't fit in {clip_seconds} seconds of footage (each clip needs at least "
                f"{MIN_CLIP_SECONDS} seconds), so the first {max_clips} are kept. Lengthen the video to keep more."
            )
            shots = shots[:max_clips]
    systems = [
        s
        for s in dict.fromkeys(" ".join(s.split()) for s in plan.available_systems)
        if _grounded(s, grounding)
    ]
    kind = requested_style if requested_style != "auto" else plan.kind
    return IdeaPlan(
        title=(" ".join(plan.title.split()) or default_title(idea))[:200],
        operation=operation,
        duration=duration,
        kind=kind,
        shots=shots,
        soundtrack=soundtrack[:1800],
        end_card=end_card,
        available_systems=systems[:40],
        notes=list(dict.fromkeys(notes))[:8],
        conflicts=list(dict.fromkeys(c.strip()[:300] for c in plan.conflicts if c.strip()))[:6],
        planner=plan.planner,
    )


def uploaded_plan(idea, uploads, *, requested_style="auto", silent=False):
    """A plan for posting the admin's own photo or video as it is. Only the caption is written by AI.

    A video ends on the logo and always has sound: an uploaded audio file, its own sound, or an ambient
    track from the asset library (when it's silent, or the idea asks for music).
    """
    visual = [a for a in uploads if not a.media["mime"].startswith("audio/")]
    audio = [a for a in uploads if a.media["mime"].startswith("audio/")]
    if len(visual) != 1:
        raise ValueError(
            "To post your media as it is, add one photo or one video, plus an audio file for its sound if "
            "you like. To use several photos, choose Use it as a starting point for new AI media."
        )
    if len(audio) > 1:
        raise ValueError("Add at most one audio file; it becomes the video's soundtrack")
    media = visual[0].media
    video = media["mime"].startswith("video/")
    if audio and not video:
        raise ValueError("A photo can't carry sound. Add a video, or untick the audio file.")
    signals = read_signals(idea)
    notes = []
    end_card = video
    ambient = False
    duration = 10
    if video:
        length = int(media.get("duration", 0))
        if length < 3:
            raise ValueError("Your video needs to be at least 3 seconds long")
        footage = min(length, 90 - (END_CARD_SECONDS if end_card else 0))
        if footage < length:
            notes.append(f"Your video is {length} seconds long, so the post uses its first {footage} seconds.")
        if signals["seconds"] and signals["seconds"] - (END_CARD_SECONDS if end_card else 0) < footage:
            footage = max(MIN_CLIP_SECONDS, signals["seconds"] - (END_CARD_SECONDS if end_card else 0))
            notes.append(f"Length set to {signals['seconds']} seconds as written in your idea.")
        duration = footage + (END_CARD_SECONDS if end_card else 0)
        if audio:
            notes.append(f"{audio[0].original_name} replaces the video's own sound.")
        elif silent:
            ambient = True
            notes.append("Your video has no sound, so it gets ambient music that isn't AI-made.")
        elif signals["soundtrack"]:
            ambient = True
            notes.append(
                "Your idea asks for music, so ambient music that isn't AI-made replaces the video's own sound. "
                "Choose Keep its own sound below to change that."
            )
        if signals["shapes"]:
            notes.append(shape_note(signals["shapes"]))
    elif signals["soundtrack"] or signals["end_card"] or signals["video"]:
        notes.append("Your photo is posted as a photo, so it can't carry music, motion or a logo end card.")
    kind = (
        requested_style
        if requested_style != "auto"
        else "non_promotional"
        if signals["editorial"]
        else "promotional"
    )
    return IdeaPlan(
        title=default_title(idea),
        operation="video" if video else "image",
        duration=max(3, min(90, duration)),
        kind=kind,
        end_card=end_card,
        notes=notes,
        as_uploaded=True,
        ambient_music=ambient,
        silent_video=video and silent and not audio,
    )


def logo_assets(assets, *, live=False):
    """Image assets that can serve as the logo end card, explicitly tagged logos first."""
    at = now()
    found = [
        a
        for a in assets
        if a.media.get("mime", "").startswith("image/")
        and a.source == "company"
        and (a.tags.get("brand_logo") or "logo" in a.original_name.casefold())
        and not (a.rights_expire_at and a.rights_expire_at <= at)
        and not (live and a.demo_only)
        and "rendition" not in a.tags
    ]
    return sorted(found, key=lambda a: (not a.tags.get("brand_logo"), -a.created_at.timestamp()))


def clip_seconds_preview(plan, video_model="veo3.1"):
    """Clip lengths shown on the review page; mirrors queue_jobs and plan_segments."""
    if plan.operation != "video":
        return []
    clip_seconds, _ = clip_limits(plan.duration, plan.end_card)
    count = max(len(plan.shots), math.ceil(clip_seconds / video_clip_limit(video_model)), 1)
    base, extra = divmod(clip_seconds, count)
    return [base + (i < extra) for i in range(count)]


def shot_seconds(plan, video_model="veo3.1"):
    """Seconds of footage each planned shot gets (queue_jobs maps extra clips to the nearest shot)."""
    clips = clip_seconds_preview(plan, video_model)
    if len(plan.shots) <= 1:
        return [sum(clips)] if clips else []
    totals = [0] * len(plan.shots)
    for index, seconds in enumerate(clips):
        totals[index * len(plan.shots) // len(clips)] += seconds
    return totals


def _platform_names(platforms):
    names = [{"linkedin": "LinkedIn", "x": "X", "tiktok": "TikTok"}.get(p, p.title()) for p in platforms]
    return (
        ", ".join(names[:-1]) + (" and " if len(names) > 1 else "") + names[-1] if names else "no platforms"
    )


def plan_summary(plan, platforms, video_model="veo3.1"):
    """One plain sentence describing what will be made."""
    where = _platform_names(platforms)
    if plan.operation == "real":
        count = len(plan.real_edit.get("items", []))
        if plan.real_format == "photo":
            return f"One of your photos, edited, for {where}." if count == 1 else (
                f"A collage of {count} of your photos, for {where}."
            )
        sound = "your audio" if plan.real_sounds else "its own sound (or ambient music from your library)"
        return (
            f"A {plan.duration}-second video of your own media: {count} clip{'s' if count != 1 else ''}, a "
            f"{END_CARD_SECONDS}-second logo end card and {sound}, for {where}."
        )
    if plan.as_uploaded:
        if plan.operation == "image":
            return f"Your photo, posted as it is, for {where}."
        tail = f" and a {END_CARD_SECONDS}-second logo end card" if plan.end_card else ""
        return f"Your video, posted as it is ({plan.duration} seconds{tail}), for {where}."
    if plan.operation == "image":
        return f"One image for {where}."
    music = "music" if plan.soundtrack else "ambient music"
    if plan.operation == "video_edit":
        extras = [music] + (["a logo end card"] if plan.end_card else [])
        return f"A {plan.duration}-second edit of your uploaded video with {' and '.join(extras)}, for {where}."
    clips = clip_seconds_preview(plan, video_model)
    parts = [f"{len(clips)} clip{'s' if len(clips) != 1 else ''}"]
    if plan.end_card:
        parts.append(f"a {END_CARD_SECONDS}-second logo end card")
    parts.append(music)
    return (
        f"A {plan.duration}-second video: "
        + ", ".join(parts[:-1])
        + (" and " if len(parts) > 1 else "")
        + parts[-1]
        + f", for {where}."
    )


def work_summary(plan, platforms, video_model="veo3.1"):
    """What Runway is asked to generate, so cost is visible before anything starts."""
    if plan.operation == "real":
        tools = "crops, straightening, colour and a collage" if plan.real_format == "photo" else (
            "crops, colour, trims and joins" + (", with your audio placed as recorded" if plan.real_sounds else "")
        )
        return (
            f"Nothing is sent to Runway and nothing is AI-generated, so the post has no AI label. The app edits "
            f"your media with standard tools ({tools}); a vision model chose the media and the edit settings. "
            "Clips you trim or leave out stay as you set them; added files, another format or another length are "
            "edited in when the job runs. "
            "Each selected platform gets its own caption and checks."
        )
    if plan.as_uploaded:
        ending = (
            " The video ends with a cut to the Tudelu logo, and any ambient music comes from your asset library, "
            "not AI."
            if plan.operation == "video"
            else ""
        )
        return (
            f"Nothing is sent to Runway. All selected platforms use the same uploaded media, fitted as needed.{ending} "
            "AI writes each platform's caption, and the usual checks run."
        )
    sharing = " One media job serves all selected platforms. Each platform gets its own caption." if len(platforms) > 1 else ""
    if plan.operation == "image":
        return f"1 Runway image in total.{sharing}"
    if plan.operation == "video_edit":
        work = "Runway edits your uploaded video in segments of up to 30 seconds"
    else:
        clips = clip_seconds_preview(plan, video_model)
        footage = sum(clips)
        work = (
            f"{len(clips)} Runway video clip{'s' if len(clips) != 1 else ''} ({footage} seconds of footage)"
        )
    # Every video has sound: the described music, or calm ambient music in a style not used recently.
    work += f" and 1 {'instrumental' if plan.soundtrack else 'ambient'} music track ({plan.duration} seconds)"
    summary = f"{work} in total."
    if plan.operation == "video" and video_model.startswith("veo"):
        generated = sum(next(d for d in (4, 6, 8) if d >= seconds) for seconds in clips)
        if generated > footage:
            summary += f" Veo generates {generated} seconds in total; extra footage is trimmed to your chosen length."
    summary += sharing
    if plan.end_card:
        summary += " The logo end card is made from your uploaded logo, with no Runway cost."
    return summary
