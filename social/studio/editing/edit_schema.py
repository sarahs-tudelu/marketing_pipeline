"""Models, tool limits and settings for editing company footage."""

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from .renditions import MAX_SPEED

VERSION = "real-edit-2026-12-08-v1"
MAX_SEARCH_BATCHES = 4
FRAMES_PER_VIDEO = 6  # At least; longer videos get a frame about every 3 seconds, up to MAX_FRAMES.
MAX_FRAMES = 20
MAX_ITEMS = 8
MIN_SECONDS = 1.5  # The shortest clip.
MAX_STILL_SECONDS = 6  # The longest a photo stays on screen in a video.
PUSH_IN = 0.06  # A photo in a video slowly enlarges by 6%.
LAYOUTS = {"single": 1, "pair_stacked": 2, "pair_side": 2, "feature_three": 3, "grid_four": 4}
GUTTER = 12
BACKGROUND = (244, 242, 237)  # The warm off-white the app pads photos with.
DUCK = 0.3  # The clips' own sound under an uploaded audio bite.
RATE = 48000
FADE = 0.02
# Corrections only: narrow ranges keep the real finishes' colours true.
RANGES = {
    "brightness": (0.85, 1.2),
    "contrast": (0.85, 1.2),
    "saturation": (0.85, 1.2),
    "warmth": (-0.08, 0.08),
    "zoom": (1.0, 2.0),
    "straighten": (-8.0, 8.0),
    "focus_x": (0.0, 1.0),
    "focus_y": (0.0, 1.0),
    "speed": (1.0, MAX_SPEED),
}
TOOLS = (
    "Standard edits of real company media: selection, crop and reframe, straighten, brightness, contrast, "
    "saturation and warmth, collage, trim and join, speed-up of slow movements, push-in on photos, placed audio. "
    "No generative editing."
)


class EditItem(BaseModel):
    asset_id: str
    start: float = 0.0
    end: float = 0.0
    focus_x: float = 0.5
    focus_y: float = 0.5
    zoom: float = 1.0
    straighten: float = 0.0
    quarter_turns: int = 0
    brightness: float = 1.0
    contrast: float = 1.0
    saturation: float = 1.0
    warmth: float = 0.0
    framing: Literal["fill", "fit"] = "fill"
    # A clip plays this many times as fast, so a slow movement fits whole; its own sound is left out.
    speed: float = 1.0
    note: str = ""  # What the item shows, for the plan page.

    @model_validator(mode="after")
    def bounded(self):
        for name, (low, high) in RANGES.items():
            setattr(self, name, min(high, max(low, float(getattr(self, name)))))
        self.quarter_turns %= 4
        self.start, self.end = max(0.0, self.start), max(0.0, self.end)
        self.note = " ".join(self.note.split())[:200]
        return self


class NoMatchingMedia(ValueError):
    """No eligible original fitted the requested edit."""

    def __init__(self, reason, reviewed=()):
        super().__init__(reason)
        self.reviewed = list(reviewed)


class Movement(BaseModel):
    """Something the editor saw move in a video, such as a partition lowering, from just before it starts to
    once it has come to rest."""

    asset_id: str
    start: float = 0.0
    end: float = 0.0
    what: str = ""

    @model_validator(mode="after")
    def bounded(self):
        self.start, self.end = max(0.0, float(self.start)), max(0.0, float(self.end))
        self.what = " ".join(self.what.split())[:200]
        return self


class AudioCue(BaseModel):
    asset_id: str
    start: float = 0.0  # Seconds into the audio file.
    at: float = 0.0  # Seconds into the finished footage.
    duration: float = 0.0


class RealEditPlan(BaseModel):
    layout: Literal["single", "pair_stacked", "pair_side", "feature_three", "grid_four", "sequence"]
    items: list[EditItem]
    audio: list[AudioCue] = Field(default_factory=list)
    movements: list[Movement] = Field(default_factory=list)
    keep_clip_sound: bool = True
    story: str = ""
    problem: str = ""
    # For a revision: one sentence on what was changed, or why part of the request couldn't be done.
    changes: str = ""


def on_screen(item):
    """How long a clip or still is on screen, in seconds."""
    return (item.end - item.start) / max(1.0, item.speed)
