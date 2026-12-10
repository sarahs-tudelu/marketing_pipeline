"""Render-only scale comparisons for a single canopy or pergola shot."""

import math
import re
from fractions import Fraction
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SCALE_SYSTEMS = {"canopies", "pergolas"}
PLANNING = (
    "For a canopy or pergola, return one scale_anchor tied to the selected construction and this setting. "
    "Prefer a fascia face, deck edge, post section or rod against a visible doorway or window. Choose spans "
    "on parallel axes at the same depth (e.g. the wall end of a fascia beside the jamb). For specified "
    "dimensions give both spans in inches and copy exact phrases naming each component or opening AND its dimension "
    "from the approved brief or applicable Builder rule into member_source and landmark_source. For a "
    "selected dimensioned drawing showing both measurements, use basis drawing and transcribe the "
    "actual annotation for each span; a photograph without labels cannot supply measured inches. Use a "
    "nominal section only if this design uses it. In a Builder concept with no product photo or stated "
    "opening dimensions, for a doorway already in the intended setting, "
    "you may set the clear opening height to 80 inches in this fictional set (basis staged_door); never "
    "apply this to an existing door, window, or a conflicting brief. For photo, estimate each parallel "
    "span in the same image units from the selected construction photo only; describe the two visible "
    "endpoints for each span. Transfer that ratio only if the same opening and member are retained. "
    "Prefer a measured or photo comparison whenever supported. Carry scale across shots of the same "
    "installation, verifying the comparison against the current brief or construction reference. An earlier "
    "render cannot establish a measurement. A new setting with no stated or staged dimensions, oblique comparison, hidden opening "
    "or uncertain evidence calls for a relative anchor: leave spans null, identify visible features and "
    "write a short physical relationship without invented dimensions (e.g. slim rods relative to the fascia they meet). "
    "Never infer an absolute window size or rod diameter. Keep scale exclusively in the anchor rather "
    "than duplicating the cue in the prompts. Measurements are construction guidance only; never draw "
    "dimension lines or print the values in the image or caption. Return null for other systems or an "
    "unrenderable request."
)
REVIEW = (
    "Check the shot's scale_anchor against visible geometry. Compare parallel spans at the same depth or "
    "account for perspective using the jamb, head, sill, wall plane and receding roof edges. Never compare "
    "foreground trim directly to a distant opening. Check deck and fascia thickness separately, projection, "
    "head clearance and any rod diameter and endpoints or post sections. Allow perspective to change as "
    "the camera moves; the structure and its connections keep the same physical proportions. Where both "
    "spans are legible, name them and describe the visible discrepancy. For a drawing or photo anchor, "
    "verify its stated labels or proportions against the original construction reference. Hidden or foreshortened spans "
    "alone do not establish a defect. Never introduce openings, rods or posts to perform the check."
)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


_NUMBER = r"(?:\d+(?:[ -]\d+/\d+)|\d+/\d+|\d+(?:\.\d+)?)"
_FEET = r"(?:ft\b|feet\b|foot\b|')"
_INCHES = r'(?:inches\b|inch\b|in\b|")'
_DIMENSION = re.compile(
    rf"(?<![\w./])(?P<size>{_NUMBER})\s*-?\s*(?:(?P<feet>{_FEET})"
    rf"(?:\s*-?\s*(?P<rest>{_NUMBER})\s*{_INCHES})?|(?P<unit>{_INCHES}|mm\b|cm\b))"
)


def _clean(text):
    return " ".join(text.casefold().replace("″", '"').replace("′", "'").split())


def _inches(match):
    def number(raw):
        return sum(Fraction(n) for n in re.split("[ -]", raw))

    value = number(match["size"])
    if match["feet"]:
        return 12 * value + number(match["rest"] or "0")
    return value * {"mm": 1 / 25.4, "cm": 1 / 2.54}.get(match["unit"], 1)


def _documented(inches, quote, sources, *, nominal=False):
    # Check ranges in the complete source: a quote of 8" inside 6'-8" cannot support an 8-inch part.
    quote = _clean(quote)
    for raw in sources:
        source = _clean(raw)
        if quote not in source:
            continue
        ranges = [m.span() for m in re.finditer(re.escape(quote), source)]
        for match in _DIMENSION.finditer(source):
            if not any(start <= match.start() and match.end() <= end for start, end in ranges):
                continue
            try:
                if math.isclose(_inches(match), inches, rel_tol=1e-5, abs_tol=0.005):
                    return True
            except ZeroDivisionError:
                continue
        if nominal:
            for match in re.finditer(r"\b(\d+)\s*[x×]\s*(\d+)\b", source):
                if inches in map(int, match.groups()) and any(
                    start <= match.start() and match.end() <= end for start, end in ranges
                ):
                    return True
    return False


_FEATURE_TERMS = [re.compile(rf"\b(?:{names})s?\b", re.I) for names in (
    "fascia|band trim", "deck|soffit|panel", "rod|tieback", "post|column|upright",
    "louver|louvre|slat|blade", "door|doorway|entryway", "window|fenestration",
)]


def _names_feature(label, quote):
    terms = [term for term in _FEATURE_TERMS if term.search(label)]
    return not terms or any(term.search(quote) for term in terms)


class ScaleAnchor(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    basis: Literal["specified", "drawing", "staged_door", "photo", "relative"]
    member: str = Field(min_length=1, max_length=38)
    landmark: str = Field(min_length=1, max_length=38)
    member_span: float | None
    landmark_span: float | None
    member_source: str = Field(min_length=1, max_length=240)
    landmark_source: str = Field(min_length=1, max_length=240)
    relationship: str = Field(max_length=80)

    @model_validator(mode="after")
    def check_spans(self):
        if self.basis == "relative":
            if self.member_span is not None or self.landmark_span is not None or not self.relationship:
                raise ValueError("A relative comparison needs a visible relationship and no measured spans.")
            if _DIMENSION.search(self.relationship.lower()) or "%" in self.relationship:
                raise ValueError("A qualitative relationship cannot supply an unverified measurement.")
        elif not (self.member_span and self.member_span > 0 and self.landmark_span and self.landmark_span > 0
                  and math.isfinite(100 * self.member_span / self.landmark_span)):
            raise ValueError("A measured comparison needs two positive, finite spans.")
        return self

    def verify_sources(self, context, reference_id):
        if self.basis in {"drawing", "photo"} and not reference_id:
            raise ValueError("A visual scale comparison needs a selected construction reference.")
        if self.basis == "drawing":
            for inches, label in ((self.member_span, self.member_source), (self.landmark_span, self.landmark_source)):
                if not _documented(inches, label, [label]):
                    raise ValueError("Copy the dimensioned drawing labels and convert each to inches.")
        if self.basis not in {"specified", "staged_door"}:
            return
        builder = context.get("builder") or {}
        profiles = [p for p in builder.get("products", []) if p["product_id"] == context["system"]]
        intent = context.get("request_intent", {})
        brief = list(_strings([
            intent.get("admin_idea"), intent.get("approved_shot"), intent.get("legacy_operator_prompt"),
            *[edit.get("after") for edit in intent.get("operator_edits", [])],
        ]))
        rules = list(_strings([*profiles, *builder.get("global_rules", [])]))
        if not _names_feature(self.member, self.member_source) or not (
            _documented(self.member_span, self.member_source, brief)
            or _documented(self.member_span, self.member_source, rules, nominal=True)
        ):
            raise ValueError("The selected member dimension needs a matching brief or Builder citation.")
        if self.basis == "staged_door":
            if reference_id:
                raise ValueError("Use the retained photo proportions or a qualitative comparison for a photo scene.")
            # A supplied opening dimension takes precedence over a fictional datum. If ambiguous, use relative.
            if any(_DIMENSION.search(_clean(s)) and re.search(r"\b(?:door(?:way)?|window|opening)\b", s, re.I)
                   for s in brief):
                raise ValueError("Use the supplied dimensions or a relative comparison for this opening.")
            door_height = re.search(r"\bdoor(?:way)?\b", self.landmark, re.I) and "height" in self.landmark.lower()
            if self.landmark_span != 80 or not door_height:
                raise ValueError("The staged datum must be the clear height of a fictional 80-inch doorway.")
        elif (not _names_feature(self.landmark, self.landmark_source)
              or not _documented(self.landmark_span, self.landmark_source, brief)):
            raise ValueError("The selected landmark dimension needs a matching brief citation.")

    def cue(self):
        if self.basis == "relative":
            return f"{self.member} / {self.landmark}: {self.relationship.rstrip('.')}."
        percent = 100 * self.member_span / self.landmark_span
        member, landmark = self.member, self.landmark
        if self.basis in {"specified", "drawing", "staged_door"}:
            member += f" ({self.member_span:g} in)"
            landmark += f" ({self.landmark_span:g} in)"
        return f"At equal depth, {member} is about {percent:.3g}% of {landmark}."
