"""Website references and reference images used in visual review."""

import hashlib
import io
import json

import httpx
import pytest
from PIL import Image

from social.providers import OpenAI
from social.storage import ingest, storage
from social.studio.generation import reference_grounding as refs
from social.studio.generation.product_rules import SUPPORT_GUIDANCE
from tests.studio.test_product_rules import job_for
from tests.studio.test_product_rules import sheet as sheet
from tests.studio.test_reference_grounding import choice
from tests.studio.test_reference_grounding import photo as photo
from tests.studio.test_reference_grounding import reference_job as reference_job


def test_website_bytes_are_bounded_cached_and_not_claimed_to_be_real(db, settings, sheet):
    job = job_for(db, settings, sheet)
    stream = io.BytesIO()
    Image.new("RGB", (720, 720), "silver").save(stream, format="PNG")
    data = stream.getvalue()
    urls = []

    def respond(request):
        urls.append(str(request.url))
        return httpx.Response(200, content=data)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        records = refs.website_references(db, settings, job, "pergolas", client)
        assert refs.website_references(db, settings, job, "pergolas", client) == records
    expected_urls = refs.reference_config("website-product-references.yaml")["pergolas"]["images"]
    assert urls == expected_urls and len(set(urls)) == 2
    assert [record["source_url"] for record in records] == urls
    for record in records:
        assert record["source"] == "website_image_creation_method_unverified"
        assert record["checksum"] == hashlib.sha256(data).hexdigest()
        assert refs.read_reference(settings, record) == data
        assert not record.get("asset_id")


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "http://127.0.0.1/"}),
        httpx.Response(200, content=b"not an image"),
        httpx.Response(503),
    ],
)
def test_website_errors_do_not_follow_redirects_or_block_library_references(db, settings, sheet, response):
    job = job_for(db, settings, sheet)
    calls = []
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: calls.append(request) or response)
    ) as client:
        assert refs.website_references(db, settings, job, "pergolas", client) == []
    expected_urls = refs.reference_config("website-product-references.yaml")["pergolas"]["images"]
    assert [str(request.url) for request in calls] == expected_urls


def test_final_visual_review_gets_reference_images_separately(
    db, settings, reference_job, photo, monkeypatch
):
    from social.providers import VisionReview

    monkeypatch.setattr(refs, "select_reference", lambda s, r, c: choice(r[0]))
    refs.prepare(db, settings, reference_job)
    output = ingest(
        db,
        settings,
        storage(settings).read(photo.storage_key),
        "output.png",
        source="ai_edited",
        generator="test",
        prompt="test",
        rights="public",
        tags={"reference_plan": reference_job.brief["reference_plan"], "video_sequence": [
            {"reference_plan": reference_job.brief["reference_plan"] | {"creative_changes": "Wood Look at a cafe"}},
            {"index": 2, "reference_plan": reference_job.brief["reference_plan"] | {
                "references": [], "design_rules": {"pergola.fixed_louvers": "Fixed louvers stay stationary."}}},
            {"index": 3, "reference_plan": reference_job.brief["reference_plan"] | {"scene_check": {
                "passed": True, "reasons": ["A beam closes the open corner of the L."],
                "admin_approval": {"by": "admin", "at": "2026-11-25T10:00:00+00:00", "note": "Fine for this post."}}}},
        ]},
    )
    seen = []

    def respond(self, endpoint, payload):
        seen.append(payload)
        return {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": VisionReview(
                                passed=True,
                                reasons=[],
                                garbled_text=False,
                                misused_logos=False,
                                unexpected_people=False,
                                visible_claims=[],
                            ).model_dump_json(),
                        }
                    ],
                }
            ],
        }

    monkeypatch.setattr(OpenAI, "call", respond)
    OpenAI(settings).vision([output], {})
    content = seen[0]["input"][0]["content"]
    context = json.loads(content[0]["text"].split("Context: ")[1])
    assert context["media_inputs"][0]["image_numbers"] == [1]
    assert context["scale_anchors"][0]["cue"] == reference_job.brief["reference_plan"]["scale_cue"]
    assert context["scale_anchors"][2]["shot"] == {"index": 2}
    assert context["reference_inputs"][0]["image_number"] == 2
    assert context["reference_inputs"][0]["creative_changes"] == "New courtyard and white finish."
    assert context["reference_inputs"][1]["image_number"] == 2
    assert context["reference_inputs"][1]["creative_changes"] == "Wood Look at a cafe"
    assert context["reference_inputs"][0]["role"] == "product_construction"
    assert context["design_plans"][0]["rules"] == {"pergola.fixed_louvers": "Fixed louvers stay stationary."}
    assert context["design_plans"][0]["shot"] == {"index": 2}
    assert context["reference_inputs"][0]["request_intent"]["admin_idea"] == reference_job.brief["prompt"]
    assert len([p for p in content if p["type"] == "input_image"]) == 2
    # A scene an admin approved despite its review isn't failed again for the same findings.
    assert context["accepted_scene_findings"] == [{"output_asset_id": output.id, "shot": {"index": 3},
                                                   "findings": ["A beam closes the open corner of the L."],
                                                   "note": "Fine for this post."}]
    assert "Do not fail that shot for the same accepted characteristics" in content[0]["text"]
    assert SUPPORT_GUIDANCE in content[0]["text"]  # The finished-video check judges realistic supports too.
