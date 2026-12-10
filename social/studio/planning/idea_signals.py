"""Read format, length and source-media cues in a written idea."""

import re

from ..generation.video_shape import requested_shapes

END_CARD_SECONDS = 3
MAX_CLIPS = 9
# Finished clips can be trimmed from the model's supported generated lengths.
MIN_CLIP_SECONDS = 2


_VIDEO = re.compile(
    r"\b(videos?|clips?|reels?|footage|films?|montage|animat\w*|time-?lapse|b-roll|slow[- ]?motion|"
    r"tiktoks?|cinematic series|fly-?through|walk-?through)\b",
    re.I,
)
_IMAGE = re.compile(r"\b(photos?|photographs?|images?|pictures?|stills?|posters?|graphics?)\b", re.I)
_SOURCE_MEDIA = re.compile(
    r"\b(?:photos?|images?|videos?|footage|clips?)\s*(?:/|and|or)\s*(?:photos?|images?|videos?|footage|clips?)\b"
    r"|\b(?:our|uploaded|library|reference|source|original|existing|real)\s+(?:videos?|footage|clips?)\b",
    re.I,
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
    rf"^\s*(?:-?\s*long\s+)?(?:video\s+)?{_CLIP_NOUN}\b|^\s*(?:long\s+)?(?:each|apiece|per\s+{_CLIP_NOUN})\b",
    re.I,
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
        low, high = (
            (float(match.group(1)), float(match.group(2))) if match.group(2) else (float(match.group(3)),) * 2
        )
        if _PER_CLIP_AFTER.search(text[match.end() :]) or _PER_CLIP_BEFORE.search(text[: match.start()]):
            if clip_seconds is None:
                low, high = sorted(
                    (max(1.0, min(MAX_CLIP_SECONDS, low)), max(1.0, min(MAX_CLIP_SECONDS, high)))
                )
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
        # The video shapes the idea asks for, for every platform ("") or named ones (social/studio/generation/video_shape.py).
        "shapes": requested_shapes(text),
        "all_products": bool(_ALL_PRODUCTS.search(text)),
        "editorial": bool(_EDITORIAL.search(text)),
        # A mention such as "design inspiration, not a finished project" isn't a request for originals.
        # Evaluate each mention separately so "use our photos, not our installation footage" stays real.
        "real": any(not _REAL_NEGATED.search(text[: match.start()]) for match in _REAL.finditer(text)),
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
