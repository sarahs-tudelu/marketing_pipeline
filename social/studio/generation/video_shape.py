"""The shape of a finished video.

Each platform has its own video shape (config/platforms.yaml): vertical 9:16 for Instagram, Facebook,
TikTok and Pinterest, landscape 16:9 for LinkedIn and X. The destinations of a post share one render where
they can, and every platform accepts both shapes. An idea that asks for a shape in so many words, such as
"9:16", "a vertical video" or "landscape format", gets it: for the platforms it names ("9:16 for Instagram",
"Instagram needs 9:16"), or otherwise for every platform. Runway is asked for the render's shape, the prompt
writer frames for it, a destination that asked for the other shape gets its own copy, and footage of another
shape is fitted into it. Without such words a render follows its platform.
"""

import re

_FORMAT = r"(?:video|film|clip|reel|format|orientation|ratio|aspect|shape|mode|framing|crop|version)s?"
# A clause ends, or a format word follows: "in portrait." and "in portrait format", not "in landscape lighting".
_ALONE = rf"(?=\s*(?:[.,;:!?)]|$|\b(?:{_FORMAT}|for|on|please)\b))"
VERTICAL = re.compile(
    r"(?<![\d.])9\s*:\s*16(?![\d.])|\b(?:1080|720)\s*[x×]\s*(?:1920|1280)\b"
    rf"|\b(?:vertical|portrait)(?:[- ](?:{_FORMAT})|ly[- ](?:framed|shot|filmed|oriented|cropped))\b"
    rf"|\b(?:in|as|to|into)\s+(?:a\s+)?(?:vertical|portrait){_ALONE}"
    r"|\b(?:shot|filmed|framed|cropped|recorded)\s+vertically\b",
    re.I,
)
LANDSCAPE = re.compile(
    r"(?<![\d.])16\s*:\s*9(?![\d.])|\b(?:1920|1280)\s*[x×]\s*(?:1080|720)\b|\bwide-?screen\b"
    rf"|\b(?:landscape|horizontal)(?:[- ](?:{_FORMAT})|ly[- ](?:framed|shot|filmed|oriented|cropped))\b"
    rf"|\b(?:in|as|to|into)\s+(?:a\s+)?(?:landscape|horizontal){_ALONE}"
    r"|\b(?:shot|filmed|framed|cropped|recorded)\s+horizontally\b",
    re.I,
)
LABELS = {"vertical": "vertical 9:16", "landscape": "landscape 16:9"}
NAMES = {"linkedin": "LinkedIn", "instagram": "Instagram", "facebook": "Facebook", "x": "X", "tiktok": "TikTok",
         "pinterest": "Pinterest", "youtube": "YouTube"}
# How an idea names each platform; X, IG and FB only in capitals, so they aren't read in ordinary words.
_PLATFORMS = {
    "linkedin": r"linked\s?in",
    "instagram": r"instagram|insta|(?-i:IG)",
    "facebook": r"facebook|(?-i:FB)",
    "x": r"(?-i:X)|twitter|x\.com",
    "tiktok": r"tik\s?tok",
    "pinterest": r"pinterest",
    "youtube": r"you\s?tube|(?-i:YT)",
}
_ONE = rf"\b(?:{'|'.join(_PLATFORMS.values())})\b(?:'s)?(?:\s+(?:reels?|stories|story|feed|posts?|shorts))?"
_LIST = rf"{_ONE}(?:\s*(?:,\s*(?:and\s+|or\s+)?|&|/|\+|\band\b|\bor\b)\s*(?:the\s+)?{_ONE})*"
# "9:16 for Instagram and Facebook", "a vertical video for our Instagram": a few words may come between.
_AFTER = re.compile(rf"[\s,:–—-]*(?:[\w'’-]+[\s,]+){{0,6}}?(?:for|on|in)\s+(?:the\s+|our\s+)?({_LIST})", re.I)
# "Instagram needs a 9:16", "Instagram and Facebook in 9:16", "for Instagram: 9:16".
_BEFORE = re.compile(
    rf"({_LIST})\s*(?:[:(=–—-]|\b(?:in|as|at|gets?|needs?|wants?|requires?|should\s+be|must\s+be|is|are|uses?|"
    r"takes?)\b)[\s(]*(?:(?:a|an|the|be|in)\s+)*$",
    re.I,
)

# What the footage already is, not a request: "the original is 16:9", "our footage was shot in 16:9".
_DESCRIBED = re.compile(
    r"\b(?:original|source|footage|upload(?:ed)?)(?:\s+(?:video|clip|file|footage))?\s+(?:is|was|are|were)\s+"
    r"(?:(?:shot|filmed|recorded|already|currently)\s+)*(?:in\s+)?(?:a\s+)?$",
    re.I,
)


def _named(span):
    return [platform for platform, pattern in _PLATFORMS.items() if re.search(rf"\b(?:{pattern})\b", span, re.I)]


def requested_shapes(text):
    """The shapes the text asks for: {'': shape} for every platform, and {platform: shape} for one it names.

    A shape named for both shapes at once (9:16 and 16:9 for every platform, or for one platform) is left out."""
    text = " ".join(str(text or "").split())
    found = sorted([(m.start(), m.end(), "vertical") for m in VERTICAL.finditer(text)]
                   + [(m.start(), m.end(), "landscape") for m in LANDSCAPE.finditer(text)])
    every, named = set(), {}
    for start, end, shape in found:
        if _DESCRIBED.search(text[:start]):
            continue
        platforms = []
        after = _AFTER.match(text, end)
        # Not across another shape, nor "for X" in "9:16 for Instagram, for X: 16:9", which names the next one's.
        if (after and not any(end < s < after.start(1) for s, _, _ in found)
                and not re.match(r"\s*[:(=–—]", text[after.end(1):])):
            platforms += _named(after.group(1))
        if before := _BEFORE.search(text[:start]):
            platforms += _named(before.group(1))
        for platform in platforms:
            named.setdefault(platform, set()).add(shape)
        if not platforms:
            every.add(shape)
    shapes = {platform: shape.pop() for platform, shape in named.items() if len(shape) == 1}
    if len(every) == 1:
        shapes[""] = every.pop()
    return shapes


def requested_shape(text, platform=None):
    """'vertical' or 'landscape' when the text asks for that shape for this platform (or, without a platform,
    for every platform), otherwise ''."""
    shapes = requested_shapes(text)
    return (shapes.get(platform) or shapes.get("", "")) if platform else shapes.get("", "")


def brief_shape(brief, platform=None):
    """The shape a job's video is made in for a platform: a real edit's change request can ask for one;
    otherwise the idea."""
    brief = brief or {}
    request = (brief.get("revision") or {}).get("request", "") if brief.get("real_format") else ""
    return requested_shape(request, platform) or requested_shape(brief.get("prompt", ""), platform)


def video_size(profile, shape=""):
    """Width and height of a video for this platform: its own box, turned to the requested shape."""
    width, height = profile.video_width, profile.video_height
    if shape == "vertical":
        return min(width, height), max(width, height)
    if shape == "landscape":
        return max(width, height), min(width, height)
    return width, height


def fits_shape(media, shape):
    """Whether media has the shape asked for; any shape does when none was."""
    width, height = media.get("width", 0), media.get("height", 0)
    return not shape or (height > width if shape == "vertical" else width > height)


def shape_note(shapes, platforms=None):
    """What the plan page says about the shapes asked for in the idea, for the chosen platforms."""
    every = shapes.get("", "")
    parts = []
    for shape, label in LABELS.items():
        names = [name for p, name in NAMES.items()
                 if shapes.get(p) == shape != every and (platforms is None or p in platforms)]
        if names:
            listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
            parts.append(f"a {label} video for {listed}")
    if every:
        parts.append(f"a {LABELS[every]} video for {'every other' if parts else 'every'} platform")
    text = " and ".join(parts)
    return text[:1].upper() + text[1:] + ", as written in your idea." if text else ""
