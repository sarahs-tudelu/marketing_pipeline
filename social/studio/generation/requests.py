"""Build one Runway submission from the saved shot, references and repair decision."""

from types import SimpleNamespace

from social.models import Asset
from social.studio.editing import video_repair
from social.studio.shared_media import media_platform

from . import reference_grounding, scene_generation
from .runway import payload_for
from .video_segments import current_segment, edit_reference


def generation_request(db, settings, job, brief, runway):
    targeted = video_repair.repair_payload(db, settings, job, runway)
    if targeted:
        return targeted

    grounded_references = reference_grounding.prepare(db, settings, job)
    generation_brief, grounded_references, phase = scene_generation.generation_inputs(
        db, settings, job, grounded_references
    )
    reference_ids = brief.audio_reference_ids if job.stage == "audio" else brief.reference_ids
    if job.stage == "audio" and job.brief.get("soundtrack_model") == "music":
        reference_ids = []
    if brief.operation == "audio":
        reference_ids = list(dict.fromkeys(reference_ids + brief.audio_reference_ids))[:3]
    style_uri = None
    if grounded_references is not None:
        references = [
            runway.reference(SimpleNamespace(**record))
            for record in grounded_references
            if record.get("role") != "style"
        ]
        style_uri = next(
            (
                runway.reference(SimpleNamespace(**record))
                for record in grounded_references
                if record.get("role") == "style"
            ),
            None,
        )
    elif job.stage == "visual" and brief.operation == "video_edit" and current_segment(job):
        # Never send the unsplit original to Runway for a segmented edit.
        references = [runway.reference(edit_reference(db, settings, job))]
    else:
        references = [runway.reference(db.get(Asset, asset_id)) for asset_id in reference_ids]
    endpoint, payload = payload_for(
        settings,
        generation_brief,
        media_platform(job),
        references,
        audio=job.stage == "audio",
        style=style_uri,
    )
    return endpoint, payload, phase
