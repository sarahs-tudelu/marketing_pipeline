"""Scene review, corrections and compatibility with saved scenes."""

import json

import pytest

from social.providers import OpenAI
from social.studio.generation import reference_grounding as refs
from social.studio.generation import scene_generation as scenes
from social.studio.generation.product_rules import FRAMING_GUIDANCE, SUPPORT_GUIDANCE, WEATHER_GUIDANCE
from social.studio.media_studio import process_jobs, resume_job
from social.studio.recovery import retry_option, retry_step
from tests.studio.test_reference_grounding import choice
from tests.studio.test_reference_grounding import photo as photo
from tests.studio.test_reference_grounding import reference_job as reference_job
from tests.studio.test_reference_grounding import sheet as sheet
from tests.studio.test_scene_generation import REAL_REVIEW, Provider
from tests.studio.test_scene_generation import video_job as video_job


@pytest.mark.parametrize("verdict", ["consistent", "mismatch", "not_comparable"])
def test_scene_review_receives_actual_pixels_and_creative_intent(db, settings, video_job, monkeypatch, verdict):
    # Capture the real reviewer before replacing only its network call.
    monkeypatch.setattr(scenes, "review_scene", REAL_REVIEW)
    seen = []
    provider = Provider(db, video_job, settings)
    monkeypatch.setattr(refs, "website_references", lambda *args: [])
    monkeypatch.setattr(refs, "select_reference", lambda s, r, c: choice(r[0]))
    process_jobs(db, settings, provider)
    process_jobs(db, settings, provider)

    def response(self, endpoint, payload):
        seen.append(payload)
        return {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": json.dumps({
                        "passed": True, "reasons": [], "scale_verdict": verdict,
                        "scale_observation": "At the same joint the louver is twice the fascia depth. Reduce it.",
                    })}],
                }
            ],
        }

    monkeypatch.setattr(OpenAI, "call", response)
    process_jobs(db, settings, provider)
    plan = refs.current_plan(video_job)
    if verdict == "mismatch":
        assert video_job.state == "failed" and len(provider.submitted) == 1
        assert "canopy.architectural_scale" in plan["scene_check"]["reasons"][0]
        assert "Reduce it" in video_job.error
        retry_step(db, video_job, retry_option(video_job)["prompt"])
        assert video_job.brief["scene_retry"]["scale_anchor"] == plan["scale_anchor"]
        assert video_job.brief["scene_retry"]["review"]["scale_verdict"] == "mismatch"
    else:
        assert video_job.state == "running", video_job.error
        assert plan["scale_cue"] in provider.submitted[-1][1]["promptText"]
    content = seen[0]["input"][0]["content"]
    assert len([p for p in content if p["type"] == "input_image"]) == 2
    context = json.loads(content[0]["text"].split("Context: ")[1])
    assert "courtyard" in context["creative_changes"]
    assert context["visual_direction"] == video_job.brief["visual_direction"]
    assert context["builder"]["products"]
    assert context["scale_anchor"] == plan["scale_anchor"]


def test_edit_scope_and_original_request_survive_a_failed_correction(
    db, settings, video_job, monkeypatch
):
    original_idea = "Friends eat at a backyard pergola."
    video_job.brief = video_job.brief | {"prompt": original_idea}
    before = "Six posts and perimeter-only framing. A dining table beside the left post."
    after = before.replace("beside the left post", "in the middle")
    monkeypatch.setattr(refs, "select_reference", lambda s, r, c: choice(r[0]).model_copy(update={
        "scene_prompt": before,
        "scene_requirements": ["Connected fixed louvers"],
    }))
    monkeypatch.setattr(scenes, "review_scene", lambda *args: scenes.SceneCheck(
        passed=False, reasons=["An intermediate beam is present."]))
    provider = Provider(db, video_job, settings)
    for _ in range(3):
        process_jobs(db, settings, provider)
    submitted = retry_option(video_job)["prompt"]
    edited = submitted.replace(before, after)
    retry_step(db, video_job, edited)
    observed = []

    def choose(s, r, context):
        observed.append(context)
        return choice(r[0]).model_copy(update={"scene_requirements": ["Connected fixed louvers"]})

    monkeypatch.setattr(refs, "select_reference", choose)
    process_jobs(db, settings, provider)
    intent = refs.current_plan(video_job)["request_intent"]
    assert intent == observed[0]["request_intent"]
    assert intent["admin_idea"] == original_idea
    assert intent["operator_edits"] == [{"before": submitted, "after": edited}]
    assert intent["legacy_operator_prompt"] == ""
    assert observed[0]["scene_retry"]["review"]["reasons"] == ["An intermediate beam is present."]
    assert observed[0]["scene_retry"]["operator_prompt"] == edited
    monkeypatch.setattr(provider, "task", lambda _: {"status": "FAILED", "failureCode": "INTERNAL.ERROR"})
    process_jobs(db, settings, provider)
    retry_step(db, video_job, retry_option(video_job)["prompt"])
    assert refs.request_intent(video_job) == intent
    process_jobs(db, settings, provider)
    process_jobs(db, settings, provider)
    next_before = retry_option(video_job)["prompt"]
    retry_step(db, video_job, "Use a white finish and a central dining table.")
    assert refs.request_intent(video_job)["operator_edits"] == [
        *intent["operator_edits"],
        {"before": next_before, "after": "Use a white finish and a central dining table."},
    ]


def test_new_edit_does_not_erase_legacy_operator_instructions(db, settings, video_job, monkeypatch):
    monkeypatch.setattr(scenes, "review_scene", lambda *args: scenes.SceneCheck(
        passed=False, reasons=["The roof is floating."]))
    provider = Provider(db, video_job, settings)
    for _ in range(3):
        process_jobs(db, settings, provider)
    legacy = "Keep the requested six posts and white finish."
    video_job.brief = video_job.brief | {"scene_retry": {"operator_prompt": legacy}}
    db.commit()
    assert refs.request_intent(video_job)["legacy_operator_prompt"] == legacy
    before = retry_option(video_job)["prompt"]
    retry_step(db, video_job, before + " Center the table.")
    assert refs.request_intent(video_job)["operator_edits"] == [
        {"before": "", "after": legacy},
        {"before": before, "after": before + " Center the table."},
    ]


def test_selection_instruction_update_does_not_discard_or_reapprove_paid_scene(
    db, settings, video_job, monkeypatch
):
    monkeypatch.setattr(scenes, "review_scene", lambda *args: scenes.SceneCheck(
        passed=False, reasons=["The roof is floating."]))
    provider = Provider(db, video_job, settings)
    for _ in range(3):
        process_jobs(db, settings, provider)
    saved = refs.current_plan(video_job)
    monkeypatch.setattr(refs, "SELECTION_VERSION", "future-selection-rules")
    monkeypatch.setattr(refs, "select_reference", lambda *args: pytest.fail("Replanned a paid scene"))
    monkeypatch.setattr(scenes, "review_scene", lambda *args: pytest.fail("Re-reviewed a saved rejection"))
    video_job.state = "queued"
    db.commit()
    process_jobs(db, settings, provider)
    assert video_job.state == "failed"
    assert refs.current_plan(video_job) == saved
    assert len(provider.submitted) == 1


def test_scene_review_receives_authored_intent_and_keeps_real_defects(db, settings, video_job, monkeypatch):
    provider = Provider(db, video_job, settings)
    for _ in range(2):
        process_jobs(db, settings, provider)
    plan = refs.current_plan(video_job)
    seen = []

    def respond(self, endpoint, payload):
        seen.append(payload)
        return {"status": "completed", "output": [{"type": "message", "content": [{
            "type": "output_text", "text": json.dumps({"passed": False, "reasons": ["A post floats above paving."]})
        }]}]}

    monkeypatch.setattr(OpenAI, "call", respond)
    monkeypatch.setattr(scenes, "review_scene", REAL_REVIEW)
    process_jobs(db, settings, provider)
    context = json.loads(seen[0]["input"][0]["content"][0]["text"].split("Context: ")[1])
    assert context["request_intent"] == plan["request_intent"]
    assert context["request_intent"]["admin_idea"] == video_job.brief["prompt"]
    assert "approved_shot" in context["request_intent"]
    instructions = seen[0]["input"][0]["content"][0]["text"]
    assert FRAMING_GUIDANCE in instructions and WEATHER_GUIDANCE in instructions
    # The scene review judges realistic supports, not an exact post count.
    assert SUPPORT_GUIDANCE in instructions and "not for an earlier post-count finding" in instructions
    assert "structure.realistic_supports" in {rule["id"] for rule in context["owner"]["rules"]}
    assert "every post plumb" not in instructions and "Posts stand plumb" not in instructions
    assert "canopy.design_geometry" in {rule["id"] for rule in context["owner"]["rules"]}
    assert {"canopy.outer_fascia", "canopy.architectural_scale"} <= {rule["id"] for rule in context["owner"]["rules"]}
    assert "Use real panel seams" not in instructions
    assert "partial overlap by people, furniture or plants is not a defect" in instructions
    assert seen[0]["text"]["format"]["schema"]["required"] == [
        "passed", "reasons", "request_conflict", "defect_components", "scale_verdict", "scale_observation",
    ]
    assert context["reference_description"] == plan["physical_description"]
    assert video_job.state == "failed" and len(provider.submitted) == 1
    assert refs.current_plan(video_job)["scene_check"]["passed"] is False


def test_rule_wording_release_keeps_a_saved_paid_scene(db, settings, video_job, monkeypatch):
    provider = Provider(db, video_job, settings)
    for _ in range(2):
        process_jobs(db, settings, provider)
    saved = refs.current_plan(video_job)
    assert saved["scene_reference"] and saved["request_digest"]
    # A release changes the rule text in the planning basis, but not the request.
    monkeypatch.setattr(refs, "policy", lambda: {"version": "next", "rules": ["Reworded rule."]})
    monkeypatch.setattr(refs, "select_reference", lambda *args: pytest.fail("Replanned a paid scene"))
    reviewed = []
    monkeypatch.setattr(scenes, "review_scene", lambda *args: reviewed.append(1) or scenes.SceneCheck(
        passed=True, reasons=[]))
    process_jobs(db, settings, provider)
    assert reviewed == [1]
    assert refs.current_plan(video_job)["scene_reference"] == saved["scene_reference"]
    assert [e for e, _ in provider.submitted] == ["text_to_image", "image_to_video"]


def test_single_shot_jobs_carry_the_approved_configuration(db, settings, video_job):
    shot = {"setting": "backyard dinner in steady rain", "system": "Pergolas",
            "configuration": "black pergola with an insulated solid panel roof for rain cover"}
    video_job.brief = video_job.brief | {"shots": [shot]}
    db.commit()
    assert refs.request_intent(video_job)["approved_shot"] == shot
    assert refs.approved_shot(video_job) == shot


@pytest.mark.parametrize("passes", [True, False])
def test_old_underside_hold_can_recheck_saved_pixels_before_animation(db, settings, video_job, monkeypatch, passes):
    from social.studio.generation.product_rules import (
        LEGACY_PANEL_CUE,
        PRODUCT_CONSTRAINTS_VERSION,
        SCALE_CUE,
    )

    provider = Provider(db, video_job, settings)
    for _ in range(2):
        process_jobs(db, settings, provider)
    plan = refs.current_plan(video_job)
    old = {"passed": False, "reasons": ["Visible joints on the underside"], "defect_components": ["roof"]}
    plan = plan | {"owner_constraints_version": "previous", "scene_check": old}
    # Old plans saved the obsolete wording in both the selected plan and the job's motion prompt.
    plan["prompt"] += " " + LEGACY_PANEL_CUE
    video_job.brief = video_job.brief | {"generation_prompt": plan["prompt"]}
    refs.save_plan(video_job, plan)
    video_job.state, video_job.error = "failed", "Scene needs changes before animation"
    db.commit()
    assert retry_option(video_job)["recheck_saved"]
    resume_job(video_job)
    db.commit()
    monkeypatch.setattr(refs, "select_reference", lambda *args: pytest.fail("Regenerated a paid still"))
    seen = []
    def review(settings, plan, guidance, scene):
        seen.append(scene["asset_id"])
        return scenes.SceneCheck(passed=passes, reasons=[] if passes else ["Rod diameter is implausible beside the doorway"])

    monkeypatch.setattr(scenes, "review_scene", review)
    process_jobs(db, settings, provider)
    current = refs.current_plan(video_job)
    assert seen == [plan["scene_reference"]["asset_id"]] and current["scene_check_history"] == [old]
    assert current["scene_check"]["product_constraints_version"] == PRODUCT_CONSTRAINTS_VERSION
    if passes:
        assert [endpoint for endpoint, _ in provider.submitted] == ["text_to_image", "image_to_video"]
        assert SCALE_CUE in provider.submitted[-1][1]["promptText"]
        assert LEGACY_PANEL_CUE not in provider.submitted[-1][1]["promptText"]
    else:
        assert len(provider.submitted) == 1 and video_job.state == "failed"
        assert "Rod diameter" in video_job.error and not retry_option(video_job)["recheck_saved"]
