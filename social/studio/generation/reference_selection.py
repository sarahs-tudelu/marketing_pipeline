"""Select a grounded product reference from the planner's candidates."""

import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace

import av
import httpx
from pydantic import BaseModel, Field, ValidationError

from social.ai.structured import response_json
from social.assets.visual_context import visual_inputs
from social.models import Asset
from social.prompts.studio.references import choose_reference
from social.storage import ingest, source_files, storage

from .architectural_scale import PLANNING, SCALE_SYSTEMS, ScaleAnchor
from .product_rules import (
    finish_and_scale_cue,
)


class Selection(BaseModel):
    reference_id: str
    physical_description: str = Field(max_length=1600)
    prompt: str = Field(max_length=2000)
    reason: str = Field(max_length=1600)
    problem: str = Field(max_length=1600)
    scene_prompt: str = Field(default="", max_length=2000)
    creative_changes: str = Field(default="", max_length=1600)
    scene_requirements: list[str] = Field(default_factory=list, max_length=12)
    design_rule_ids: list[str] = Field(default_factory=list, max_length=16)
    # The planner's own report that a selected photo's footprint differs from the approved shot's.
    footprint_differs: bool = False
    scale_anchor: ScaleAnchor | None = None


def read_reference(settings, record):
    store = storage(settings)
    try:
        data = store.read(record["storage_key"])
    finally:
        if hasattr(store, "client"):
            store.client.close()
    if hashlib.sha256(data).hexdigest() != record["checksum"]:
        raise ValueError("The selected product reference changed; select it again before generation.")
    return data


def video_reference_frame(db, settings, job, original):
    """Keep one traceable still so Runway's image endpoints never receive an MP4 as a photo."""
    saved = job.brief.get("video_reference_frames", {})
    if original.id in saved:
        frame = db.get(Asset, saved[original.id])
        if frame and not frame.removed_at and frame.tags["video_reference_frame"]["checksum"] == original.checksum:
            return frame
    with source_files(settings, [original]) as files, av.open(str(files[original.id])) as video:
        stream = video.streams.video[0]
        midpoint = original.media["duration"] / 2
        video.seek(int(midpoint * av.time_base), backward=True)
        picture = None
        for picture in video.decode(stream):
            if picture.time is None or picture.time >= midpoint:
                break
        if picture is None:
            raise ValueError(f"Could not read a reference frame from {original.original_name}. Choose another file.")
        image = picture.to_image()
        image.thumbnail((1920, 1920))
        output = io.BytesIO()
        image.convert("RGB").save(output, "JPEG", quality=92)
        seconds = float(picture.time or 0)
    frame = ingest(
        db, settings, output.getvalue(), f"{Path(original.original_name).stem[:190]}-frame.jpg",
        source=original.source, generator=original.generator, prompt=original.prompt, rights=original.rights,
        owner=original.owner, rights_expire_at=original.rights_expire_at, demo_only=original.demo_only,
        customer_permission=original.customer_permission, permission_reference=original.permission_reference,
        tags=original.tags | {"source_asset_ids": [original.id], "rendition": {"original_asset_id": original.id},
                              "video_reference_frame": {"seconds": seconds, "checksum": original.checksum}},
    )
    job.brief = job.brief | {"video_reference_frames": saved | {original.id: frame.id}}
    db.commit()
    return frame


def select_reference(settings, records, context):
    from social.providers import OpenAI

    # Leave room for the mandatory product cues in the final 1,000-unit prompt.
    scene_budget = 310 if finish_and_scale_cue(context.get("system", "")) else 350
    scale_planning = "Return null for scale_anchor."
    if context.get("system") in SCALE_SYSTEMS:
        scene_budget = 220
        scale_planning = PLANNING
    content = [
        {
            "type": "input_text",
            "text": (
                choose_reference(scale_planning, scene_budget) + json.dumps(context, default=str)
            ),
        }
    ]
    for record in records:
        data = read_reference(settings, record)
        images, _, _, _ = visual_inputs(SimpleNamespace(media=record["media"]), data)
        content.extend(
            [
                {
                    "type": "input_text",
                    "text": json.dumps(
                        {k: record.get(k) for k in ("id", "origin", "original_name", "source", "source_url")}
                    ),
                },
                *images,
            ]
        )
    if clip := context.get("failed_clip"):
        from social.studio.editing.footage_render import _picture, video_frames

        from ..editing.video_repair import evidence_times

        times = evidence_times(context["scene_retry"]["failed_second"], clip["media"]["duration"])
        frames = video_frames(read_reference(settings, clip), times)
        for t, frame in zip(times, frames, strict=True):
            content.extend([{"type": "input_text", "text": f"Failed clip at {t}s. Use a real reference clearly "
                             "showing the affected connections; with none, correct them from the Builder rules."},
                            _picture(frame)])
    rejected = context.get("scene_retry", {}).get("scene")
    if rejected and context["scene_retry"].get("review", {}).get("passed") is False:
        images, _, _, _ = visual_inputs(SimpleNamespace(media=rejected["media"]), read_reference(settings, rejected))
        content.extend([
            {"type": "input_text", "text": "REJECTED OUTPUT: diagnose defects only; not a selectable product or style reference."},
            *images,
        ])
    schema = Selection.model_json_schema()
    schema["additionalProperties"] = False
    schema["required"] = list(schema["properties"])
    for field in schema["properties"].values():
        field.pop("default", None)
    # A design plan can only cite rules that apply to this product.
    choices = context.get("design_rule_choices") or {}
    if rule_ids := [*choices.get("product", []), *choices.get("general", [])]:
        schema["properties"]["design_rule_ids"]["items"] = {"type": "string", "enum": rule_ids}
    with httpx.Client(timeout=settings.ai_timeout_seconds) as client:
        result = OpenAI(settings, client).call(
            "responses",
            {
                "model": settings.openai_vision_model,
                "store": False,
                "input": [{"role": "user", "content": content}],
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "product_reference",
                        "strict": True,
                        "schema": schema,
                    }
                },
                "max_output_tokens": 2500,
            },
        )
    if result.get("status") != "completed":
        raise ValueError("Product reference review did not finish. Resume before generating the scene.")
    result = response_json(result)
    try:
        choice = Selection.model_validate(result)
    except ValidationError as exc:
        if not all(error["loc"][:1] == ("scale_anchor",) for error in exc.errors()):
            raise
        return correct_scale_selection(settings, records, context, "The scale anchor fields were inconsistent.")
    if (context.get("system") in SCALE_SYSTEMS and not choice.problem.strip()
            and not (choice.reference_id and choice.footprint_differs)):
        try:
            if not choice.scale_anchor:
                raise ValueError("Scene planning returned no scale comparison for the selected design.")
            choice.scale_anchor.verify_sources(context, choice.reference_id)
        except ValueError as exc:
            return correct_scale_selection(settings, records, context, str(exc))
    return choice


def correct_scale_selection(settings, records, context, reason):
    if context.get("scale_correction"):
        raise ValueError(reason)
    return select_reference(settings, records, context | {
        "scale_correction": reason + " Correct the evidence or use a relative comparison between visible features."
    })
