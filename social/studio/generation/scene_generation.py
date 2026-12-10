"""Durable prompt-led scene images between product references and video animation."""

import json
from types import SimpleNamespace
from typing import Literal

import httpx
from pydantic import BaseModel, StrictBool

from social.ai.structured import response_json
from social.assets.rights import combined_rights
from social.assets.visual_context import visual_inputs
from social.db import now
from social.models import Asset
from social.prompts.studio.scenes import review_scene as scene_review_prompt
from social.storage import ingest
from social.studio.generation.reference_selection import read_reference

from .architectural_scale import SCALE_SYSTEMS
from .product_rules import (
    PRODUCT_CONSTRAINTS_VERSION,
    SCALE_RULE,
    canopy_family,
    context_for,
    current_constraints,
    depiction_instruction,
    update_canopy_prompt,
)
from .reference_grounding import (
    asset_record,
    builder_guidance,
    current_plan,
    save_plan,
    source_cleared,
    validate_record,
)
from .rendering_guidelines import SELECTION_VERSION, policy
from .video_segments import current_segment, segment_brief


class SceneCheck(BaseModel):
    passed: StrictBool
    reasons: list[str]
    # Set when the approved shot itself asks for something past a hard limit, so making the scene
    # again can't pass; the automatic retries stop and wait for a person to change the shot.
    request_conflict: str = ""
    defect_components: list[str] = []
    scale_verdict: Literal["consistent", "mismatch", "not_comparable"] = "not_comparable"
    scale_observation: str = ""


def validate_scene(db, settings, record):
    # Intermediate scenes inherit their source permissions and can be private.
    asset = db.get(Asset, record["asset_id"])
    if (
        asset is None or asset.removed_at is not None
        or not asset.tags.get("generated_scene")
        or asset.demo_only
        or asset.checksum != record["checksum"]
        or asset.storage_key != record["storage_key"]
        or not asset.media["mime"].startswith("image/")
        or (asset.rights_expire_at and asset.rights_expire_at <= now())
        or asset_record(asset)["metadata_digest"] != record["metadata_digest"]
    ):
        raise ValueError("The generated scene or its permissions changed. Generate this scene again.")
    read_reference(settings, record)
    # A style image carries the permissions of its original company references as well.
    from social.assets.asset_edit import ancestry

    sources, missing = ancestry(db, [asset])
    if missing or any(
        not source_cleared(a, private=asset.rights == "not_public", scene_rights=asset.rights)
        for a in sources
    ):
        raise ValueError("The generated scene's source permissions changed. Choose cleared references again.")


def earlier_defects(plan):
    """Defects found in the earlier attempt this scene corrects: its scene review, and the visual check
    of the finished video when a held post's clip is made again."""
    retry = plan.get("scene_retry") or {}
    review = retry.get("review") or {}
    found = [*(retry.get("video_check") or {}).get("reasons", [])]
    found += review.get("reasons", []) if review.get("passed") is False else []
    return list(dict.fromkeys(found))


def review_scene(settings, plan, guidance, scene):
    from social.providers import OpenAI

    context = {
        "design_rules": {rid: depiction_instruction(rid, text) for rid, text in plan.get("design_rules", {}).items()},
        "earlier_defects": earlier_defects(plan),
        "request_intent": plan.get("request_intent"),
        "reference_description": plan.get("physical_description", ""),
        "builder": context_for(guidance),
        "owner": current_constraints(),
        "policy": policy(),
        "requested_scene": plan["scene_prompt"],
        "creative_changes": plan.get("creative_changes", ""),
        "scene_requirements": plan.get("scene_requirements", []),
        "scale_anchor": plan.get("scale_anchor"),
        "scale_cue": plan.get("scale_cue"),
        "visual_direction": plan["visual_direction"],
    }
    content = [
        {
            "type": "input_text",
            "text": (
                scene_review_prompt(check_scale=plan.get("system") in SCALE_SYSTEMS)
                + json.dumps(context, default=str)
            ),
        }
    ]
    labeled = [("NEW GENERATED SCENE", scene)]
    labeled += [("ORIGINAL PRODUCT CONSTRUCTION REFERENCE", r) for r in plan["references"]]
    if plan.get("style_reference"):
        labeled.append(("STYLE ONLY; NOT PRODUCT EVIDENCE", plan["style_reference"]))
    for label, record in labeled:
        images, _, _, _ = visual_inputs(
            SimpleNamespace(media=record["media"]), read_reference(settings, record)
        )
        content.extend([{"type": "input_text", "text": label}, *images])
    if source := plan.get("keyframe_source"):
        from social.studio.editing.footage_render import _picture, video_frames

        clip = source["clip"]
        frames = video_frames(read_reference(settings, clip), [source["second"]])
        if not frames:
            raise ValueError("The original flagged frame could not be read for keyframe review.")
        content.extend([{"type": "input_text", "text": "Original frame at the edit timestamp. Compare it with "
                         "the new keyframe. Require the requested detail fixed and the camera, subject positions "
                         "and surrounding geometry preserved before applying this frame to the video."}, _picture(frames[0])])
    schema = SceneCheck.model_json_schema()
    schema["additionalProperties"] = False
    schema["required"] = list(schema["properties"])
    for field in schema["properties"].values():
        field.pop("default", None)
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
                        "name": "scene_review",
                        "strict": True,
                        "schema": schema,
                    }
                },
                "max_output_tokens": 2000,
            },
        )
    if result.get("status") != "completed":
        raise ValueError(
            "Scene review did not finish. Resume to review the saved scene without regenerating it."
        )
    check = SceneCheck.model_validate(response_json(result))
    if plan.get("system") in SCALE_SYSTEMS and check.scale_verdict == "mismatch":
        detail = check.scale_observation.strip() or plan.get("scale_cue") or "Check the member against its visible landmark."
        reason = f"{SCALE_RULE}: visible scale mismatch. {detail}"
        check.passed = False
        check.reasons = [reason, *[r for r in check.reasons if r not in {reason, detail}]]
    return check


def outdated_canopy_check(plan):
    check = plan.get("scene_check") or {}
    return bool(
        check and plan.get("scene_reference") and canopy_family(plan.get("system", ""))
        and not check.get("admin_approval")
        and check.get("product_constraints_version", plan.get("owner_constraints_version")) != PRODUCT_CONSTRAINTS_VERSION
    )


def generation_inputs(db, settings, job, product_references):
    """Return the next task's brief/inputs and a persisted phase for crash-safe recovery."""
    brief = segment_brief(job)
    if job.stage != "visual" or brief["operation"] != "video" or product_references is None:
        return brief, product_references, job.stage
    plan = current_plan(job)
    style = plan.get("style_reference")
    if style:
        validate_scene(db, settings, style)
    scene = plan.get("scene_reference")
    if not scene:
        # payload_for selects the image model's supported resolution in the video's orientation.
        return (
            brief | {"operation": "image", "generation_prompt": plan["scene_prompt"], "video_scene": True},
            # The style scene goes to Runway untagged: lighting and color only, never product content.
            product_references + ([style | {"role": "style"}] if style else []),
            "scene",
        )
    validate_scene(db, settings, scene)
    if outdated_canopy_check(plan):
        # Keep the paid still and its original verdict. Review the same pixels under the corrected rules.
        plan = dict(plan)
        plan["scene_check_history"] = [*plan.get("scene_check_history", []), plan.pop("scene_check")]
    if plan.get("scene_check", {}).get("passed") is False:
        raise ValueError(
            "Scene needs changes before animation. Generate a corrected scene; the saved rejection still applies: "
            + "; ".join(plan["scene_check"].get("reasons", []))[:700]
        )
    if not plan.get("scene_check", {}).get("passed"):
        checked = review_scene(settings, plan, builder_guidance(db, job), scene)
        plan = plan | {
            "scene_check": checked.model_dump()
            | {"checked_at": now().isoformat(), "model": settings.openai_vision_model,
               "selection_version": SELECTION_VERSION, "product_constraints_version": PRODUCT_CONSTRAINTS_VERSION}
        }
        save_plan(job, plan)
        db.commit()
        if not checked.passed:
            raise ValueError("Scene needs changes before animation: " + "; ".join(checked.reasons)[:700])
    if canopy_family(plan.get("system", "")) and plan.get("owner_constraints_version") != PRODUCT_CONSTRAINTS_VERSION:
        brief = brief | {"generation_prompt": update_canopy_prompt(
            brief["generation_prompt"], plan["system"], scale_cue=plan.get("scale_cue", "")
        )}
    return brief, [scene], "visual"


def approvable(plan):
    """A saved scene the review rejected, which an admin may accept as it is."""
    return bool((plan or {}).get("scene_reference")) and ((plan or {}).get("scene_check") or {}).get("passed") is False


def approve_scene(job, actor, note=""):
    """An admin accepts a rejected scene for animation when its findings are acceptable for the post.
    The findings stay on record with the approval, and the finished video's check is told about them."""
    from ..recovery import retry_option

    plan = current_plan(job)
    step = retry_option(job)
    if job.task_id or not step or step["kind"] != "scene" or not approvable(plan):
        raise ValueError("This scene can't be approved now. Refresh the page to see its current state.")
    approval = {"by": actor, "at": now().isoformat(), "note": " ".join(str(note or "").split())[:500]}
    save_plan(job, plan | {"scene_check": plan["scene_check"] | {"passed": True, "admin_approval": approval}})
    job.state, job.error = "queued", ""


def save_scene(db, settings, job, data):
    """Save a paid still once; it is not a completed video clip or publishable output."""
    plan = current_plan(job)
    segment = current_segment(job)
    records = [*plan["references"], *([plan["style_reference"]] if plan.get("style_reference") else [])]
    for record in plan["references"]:
        validate_record(db, settings, record, private=job.brief.get("rights") == "not_public")
    if plan.get("style_reference"):
        validate_scene(db, settings, plan["style_reference"])
    sources = [db.get(Asset, r["asset_id"]) for r in records if r.get("asset_id")]
    expiries = [a.rights_expire_at for a in sources if a.rights_expire_at]
    asset = ingest(
        db,
        settings,
        data,
        f"scene-{job.id}-{segment['index'] if segment else 0}.png",
        source="ai_edited" if sources else "ai_generated",
        generator="runway/" + settings.runway_image_model,
        prompt=plan["scene_prompt"],
        rights=combined_rights(job.brief["rights"], sources),
        owner=job.brief.get("owner", ""),
        rights_expire_at=min(expiries) if expiries else None,
        tags={
            "generated_scene": True,
            "media_job_id": job.id,
            "runway_task_id": job.task_id,
            "source_asset_ids": [a.id for a in sources],
            "reference_plan": plan,
            "product": plan["system"],
            "visual_direction": plan["visual_direction"],
        },
    )
    if not asset.media["mime"].startswith("image/"):
        raise ValueError("The scene task returned a non-image. Recover the original Runway scene task.")
    record = asset_record(asset) | {"origin": "generated_scene"}
    save_plan(job, plan | {"scene_reference": record})
    job.brief = job.brief | {
        "grounded_reference_ids": list(
            dict.fromkeys([*job.brief.get("grounded_reference_ids", []), asset.id])
        )
    }
    job.task_history = [
        *job.task_history,
        {
            "stage": "scene",
            "task_id": job.task_id,
            "model": settings.runway_image_model,
            "output_asset_id": asset.id,
            "saved_at": now().isoformat(),
            "prompt": plan["scene_prompt"],
            **({"segment_index": segment["index"]} if segment else {}),
        },
    ]
    job.task_id, job.submitted_at, job.state = "", None, "queued"
    db.commit()
