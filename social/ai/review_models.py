"""Structured caption, audio and visual reviews and the evidence supplied for a visual review."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from social.studio.generation.product_rules import context_for, current_constraints
from social.studio.generation.rendering_guidelines import policy as rendering_policy

from ..facts import product_index


class PartCheck(BaseModel):
    part_index: int = Field(ge=0)
    fact_ids: list[str]
    supported: StrictBool
    reasons: list[str]


class Review(BaseModel):
    score: float = Field(ge=0, le=1)
    reasons: list[str]
    unsupported_claims: list[str] = []
    part_checks: list[PartCheck] = []


class VideoDefect(BaseModel):
    second: float = Field(ge=0, allow_inf_nan=False)
    kind: Literal["opening", "motion", "detail", "uncertain"]
    component: Literal["support", "roof", "trim", "partition", "finish", "lighting", "text",
                       "logo", "person", "camera", "other"]
    correction: str = Field(min_length=1, max_length=650)
    needs_operation: bool
    library_asset_id: str = ""
    library_start: float = Field(default=0, ge=0, allow_inf_nan=False)
    # Absolute bounds of a clean continuous take that preserves the approved shot, or both zero.
    clean_start: float = Field(ge=0, allow_inf_nan=False)
    clean_end: float = Field(ge=0, allow_inf_nan=False)


class VisionReview(BaseModel):
    passed: bool
    reasons: list[str]
    garbled_text: bool
    misused_logos: bool
    unexpected_people: bool
    visible_claims: list[str] = []
    # Video only: frame_seconds values of the sampled frames that show a problem.
    problem_seconds: list[float] = []
    video_defects: list[VideoDefect] = []
    product_rules_version: str = ""
    product_constraints_version: str = ""
    product_mismatches: list[str] = []
    # The approved shot itself asks for something Tudelu doesn't make: regenerating can't pass.
    request_conflict: str = ""


def vision_context(context):
    """Only pixels, product evidence and scene intent belong in the visual review.

    Caption copy, its citations, brand-copy instructions and other check verdicts
    are deliberately absent. Claude independently reviews the caption afterwards.
    """
    facts = context.get("facts") or {}
    assets = []
    for asset in context.get("assets", []):
        tags = asset.get("tags") or {}
        brief = tags.get("creative_brief") or {}
        record = {key: asset[key] for key in ("asset_id", "source", "product_family") if key in asset}
        record["tags"] = {key: tags[key] for key in ("end_card",) if key in tags}
        record["scene_intent"] = {
            "generation_prompt": (asset.get("source_or_creation_record") or {}).get("prompt", ""),
            "creative_brief": {key: brief[key] for key in ("prompt", "concept", "system") if key in brief},
        }
        inserts = [{"start": s["start"], "duration": s["duration"], "kind": s.get("original_kind")}
                   for s in tags.get("video_sequence", []) if isinstance(s, dict) and s.get("original_asset_id")
                   and "start" in s and "duration" in s]
        record["scene_intent"]["shots"] = [
            {k: s[k] for k in ("index", "start", "duration", "shot", "required_action") if k in s}
            for s in tags.get("video_sequence", []) if isinstance(s, dict)
        ]
        if inserts:
            record["scene_intent"]["original_shots"] = inserts
        assets.append(record)
    return {
        "review_scope": "media_only",
        **({"repair_library": context["repair_library"]} if context.get("repair_library") else {}),
        "product_constraints": current_constraints(),
        "rendering_guidelines": rendering_policy(),
        **{key: context[key] for key in ("platform", "product", "media_kind", "at", "execution_mode", "public_publication")
           if key in context},
        # Product names and availability only. Claim limits ("do not imply rainproof seating") are caption
        # rules that the caption review applies; read as picture rules they forbid ordinary scenes.
        "facts": {key: facts[key] for key in ("version", "facts") if key in facts}
        | ({"visual_guidance": context_for(facts["visual_guidance"])} if "visual_guidance" in facts else {})
        | ({"products": product_index(facts["products"])} if "products" in facts else {}),
        "assets": assets,
    }


class AudioSegment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["speech", "lyrics"]
    text: str = Field(min_length=1, max_length=6000)


class AudioObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    summary: str = Field(min_length=1, max_length=2400)
    has_speech: StrictBool
    has_lyrics: StrictBool
    has_music: StrictBool
    uncertain: StrictBool
    segments: list[AudioSegment] = Field(max_length=150)
    limitations: list[str] = Field(max_length=20)

    @model_validator(mode="after")
    def coverage(self):
        for kind, present in (("speech", self.has_speech), ("lyrics", self.has_lyrics)):
            transcribed = any(s.kind == kind for s in self.segments)
            if (transcribed and not present) or (present and not transcribed and not self.uncertain):
                raise ValueError("Audio classification and transcription disagree")
        return self


class AudioReview(Review):
    reasons: list[str] = Field(min_length=1)
    unsupported_claims: list[str]
    part_checks: list[PartCheck]
