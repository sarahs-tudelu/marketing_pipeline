"""The shape of a finished video.

Each platform has its own video shape (config/platforms.yaml): vertical 9:16 for Instagram, Facebook,
TikTok and Pinterest, landscape 16:9 for LinkedIn and X. One video is rendered for all the destinations
of a post and reused wherever it fits, and every platform accepts both shapes. An idea that asks for a
shape in so many words, such as "9:16", "a vertical video" or "landscape format", gets that shape for every
platform: Runway is asked for it, the prompt writer frames for it, and footage of another shape is fitted
into it. Otherwise the render follows its platform.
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


def requested_shape(text):
    """'vertical' or 'landscape' when the text asks for that shape, otherwise '' (also when it asks for both,
    such as 9:16 for one platform and 16:9 for another)."""
    text = " ".join(str(text or "").split())
    vertical, landscape = bool(VERTICAL.search(text)), bool(LANDSCAPE.search(text))
    return "vertical" if vertical and not landscape else "landscape" if landscape and not vertical else ""


def brief_shape(brief):
    """The shape a job's video is made in: a real edit's change request can ask for one; otherwise the idea."""
    brief = brief or {}
    request = (brief.get("revision") or {}).get("request", "") if brief.get("real_format") else ""
    return requested_shape(request) or requested_shape(brief.get("prompt", ""))


def video_size(profile, shape=""):
    """Width and height of a video for this platform: its own box, turned to the requested shape."""
    width, height = profile.video_width, profile.video_height
    if shape == "vertical":
        return min(width, height), max(width, height)
    if shape == "landscape":
        return max(width, height), min(width, height)
    return width, height


def shape_note(shape):
    """What the plan page says about a shape asked for in the idea."""
    return f"A {LABELS[shape]} video for every platform, as written in your idea." if shape else ""
