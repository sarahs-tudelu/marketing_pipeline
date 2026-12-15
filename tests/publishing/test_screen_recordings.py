import io
from unittest.mock import Mock

import av
import numpy as np
import pytest
from fastapi.testclient import TestClient

from social.app import create_app
from social.assets.asset_edit import form_values
from social.assets.provenance import media_kind, requires_ai_review
from social.assets.video_provenance import declared_video
from social.facts import save_facts
from social.models import Asset
from social.prompts.publishing.review import AUDIO_REVIEW, CAPTION_REVIEW
from social.prompts.publishing.visual_review import visual_review
from social.providers import Providers, vision_context
from social.publishing.gate import evaluate, run_gate
from social.publishing.pipeline import draft, generate
from social.publishing.testimonials import possible_testimonial
from social.seed import seed_media
from social.storage import ingest, storage
from social.studio.editing.platform_media import prepare_for_review
from social.studio.editing.renditions import video_sequence
from social.studio.series import episode_tags
from social.studio.tulia_facts import with_tulia_facts
from tests.publishing.test_audio_review import observation
from tests.studio.test_idea_plans import logo  # noqa: F401
from tests.studio.test_video_rules import ORANGE, near, tone


@pytest.fixture
def sheet(db):
    base = save_facts(db, {"version": "studio", "brand_voice": "Clear", "hashtags": {}, "facts": []})
    return with_tulia_facts(db, base)


@pytest.mark.parametrize("caption", [
    '“Tulia, make my canopy a star.”',
    'Ask Tulia: "Give me another foot on each side."',
    'Try “Give me a sawtooth edge.” and open “Whiteboard”.',
    'Click "My Work" and select “Orders” to see a preview.',
    'Type “A canopy over this entrance”.',
    'Use the “Download” button, then click “Review” for engineering review.',
])
def test_interface_quotes_are_local_to_software(caption):
    assert not possible_testimonial(caption, software=True)
    assert possible_testimonial(caption, software=False)


@pytest.mark.parametrize("caption", [
    '“Tulia, make my canopy a star.” Our customer says “I love it!”',
    '“I loved the new canopy.”', '“We saved a fortune.”', 'A 5-star review',
    'Our client said “Give me a sawtooth edge.”', 'Click “Orders”. Customer testimonial follows.',
    '“My Work” followed by "We recommend it."',
])
def test_software_posts_still_require_permission_for_endorsements(caption):
    assert possible_testimonial(caption, software=True)


def test_upload_classification_and_provenance_are_independent(db, settings):
    video = seed_media(duration=1)[1]
    with TestClient(create_app(settings)) as client:
        assert 'name="screen_recording"' in client.get("/admin/assets").text
        form = {"csrf": client.get("/api/session").json()["csrf"], "rights": "public",
                "screen_recording": "on", "source": "company"}
        for source, expected in [("company", 201), ("ai_edited", 201), ("ai_generated", 400)]:
            form["source"] = source
            if source != "company":
                form.update(generator="fixture", prompt="Example")
            response = client.post("/forms/assets", data=form, headers={"Accept": "application/json"},
                                   files={"file": ("example.mp4", video, "video/mp4")})
            assert response.status_code == expected, response.text
            if expected == 201:
                asset = db.get(Asset, response.json()["id"])
                assert media_kind([asset], requires_ai_review(asset)) == "screen_recording"
                assert requires_ai_review(asset) == (source == "ai_edited")
    asset = ingest(db, settings, video, "render.mp4", source="ai_generated", rights="public",
                   generator="fixture", prompt="A construction sequence", tags={"capture_type": "screen_recording"})
    assert media_kind([asset], requires_ai_review(asset)) == "ai_inspiration"


def test_add_and_remove_capture_label_on_existing_video(db, settings):
    source = ingest(db, settings, seed_media(duration=1)[1], "demo.mp4", rights="public")
    db.commit()
    with TestClient(create_app(settings)) as client:
        token = client.get("/api/session").json()["csrf"]
        url = f"/forms/assets/{source.id}/save-media"
        for enabled in [True, False]:
            form = form_values(source) | {"csrf": token, "screen_recording": "on" if enabled else ""}
            assert client.post(url, data=form).status_code == 200
            db.refresh(source)
            assert ("Screen recording</small>" in client.get("/admin/assets").text) == enabled
            assert media_kind([source], False) == ("screen_recording" if enabled else "real_media")


def test_normalizing_a_recording_cannot_erase_conflicting_ai_evidence(db, settings, sheet, logo):  # noqa: F811
    video = declared_video(seed_media()[1], "ai_generated", "example", "a" * 64)
    asset = ingest(db, settings, video, "capture.mp4", source="ai_edited", generator="editor", prompt="Edit",
                   rights="public", tags={"capture_type": "screen_recording"})
    post = draft(db, "linkedin", "Demo", [asset.id], sheet.id, product="design_studio")
    generate(db, settings, post)
    checks = run_gate(db, settings, post)
    assert post.asset_ids == [asset.id] and post.status == "held"
    assert not next(c for c in checks if c.name == "disclosure").passed


def test_recording_is_reviewed_with_software_facts_and_original_audio(db, settings, sheet, logo):  # noqa: F811
    tags = episode_tags("01 - Make it a star.mp4", "Posts")
    tags.pop("capture_type")  # An existing episode uploaded before the explicit classification.
    raw = video_sequence([(seed_media(duration=2)[1], 0, 2)], 540, 960, tone(2))
    source = ingest(db, settings, raw, "episode.mp4", rights="public", tags=tags)
    post = draft(db, "instagram", "Demo", [source.id], sheet.id, product="canopies")
    provider = Mock(wraps=Providers(settings))
    claim = next(f for f in sheet.document["facts"] if f["id"] == "TM03")
    provider.caption.return_value = [{"kind": "claim", "text": claim["text"], "fact_ids": ["TM03"]}]
    provider.listen.return_value = observation(has_speech=True, segments=[{"kind": "speech", "text": claim["text"]}])
    generate(db, settings, post, provider)
    results = run_gate(db, settings, post, providers=provider, human_actor="admin")
    assert all(c.passed for c in results), [(c.name, c.details) for c in results if not c.passed]
    assert not post.ai_disclosure and post.status == "awaiting_review" and not post.human_approved_digest
    final = db.get(Asset, post.asset_ids[0])
    assert final.tags["end_card"]["asset_id"] == logo.id and final.tags["video_sound"] == "own"
    assert final.media["duration"] == pytest.approx(5, abs=0.1)
    assert storage(settings).read(source.storage_key) == raw
    assert prepare_for_review(db, settings, post) == (False, "")
    writing = provider.caption.call_args.args[0]
    audio = provider.review_audio.call_args.args[0]
    vision = vision_context(provider.vision.call_args.args[1])
    assert vision["assets"][0]["asset_id"] == final.id and vision["assets"][0]["tags"]["end_card"]
    assert all(c["media_kind"] == "screen_recording" for c in [writing, vision, audio, provider.review.call_args.args[0]])
    assert any(f["id"] == "TM03" and f["limits"] for f in writing["facts"])
    assert claim in audio["approved_audio_facts"]
    assert "Authentic interface branding" in visual_review(has_scale=False, has_video=True)
    assert all("software prompts" in instructions for instructions in [CAPTION_REVIEW, AUDIO_REVIEW])
    # Actual on-screen advertising, fake logos and unsupported copy are still held.
    provider.vision.return_value = Providers(settings).vision([], {}).model_copy(
        update={"visible_claims": ["Guaranteed permit approval"]})
    checks, _ = evaluate(db, settings, post, providers=provider)
    assert not next(c for c in checks if c.name == "vision_review").passed
    provider.vision.return_value = Providers(settings).vision([], {}).model_copy(update={"misused_logos": True})
    approved_caption = post.caption
    post.caption = 'Click “My Work”. Guaranteed permit approval.'
    checks, _ = evaluate(db, settings, post, providers=provider)
    assert {"vision_review", "grounding"} <= {c.name for c in checks if not c.passed}
    assert next(c for c in checks if c.name == "testimonials").passed
    final.tags = {}
    post.caption = approved_caption
    checks, _ = evaluate(db, settings, post, providers=provider)
    grounding = next(c for c in checks if c.name == "grounding")
    assert grounding.details["render_matches"] and not grounding.passed


def noisy_video():
    rng = np.random.default_rng(55)
    stream = io.BytesIO()
    with av.open(stream, "w", format="mp4") as container:
        video = container.add_stream("libx264", rate=30)
        video.width, video.height, video.pix_fmt = 2048, 1152, "yuv420p"
        video.options = {"preset": "ultrafast"}
        for _ in range(15):
            frame = av.VideoFrame.from_ndarray(rng.integers(0, 256, (1152, 2048, 3), dtype=np.uint8), format="rgb24")
            for packet in video.encode(frame):
                container.mux(packet)
        for packet in video.encode():
            container.mux(packet)
    return stream.getvalue()


def test_large_high_bitrate_input_normalized_before_gate(db, settings, sheet, logo):  # noqa: F811
    original = ingest(db, settings, noisy_video(), "capture.mp4", rights="public",
                      tags={"capture_type": "screen_recording"})
    assert original.media["bit_rate"] > 25_000_000 and original.media["width"] > 1920
    post = draft(db, "linkedin", "Demo", [original.id], sheet.id, product="canopies")
    generate(db, settings, post)
    checks = run_gate(db, settings, post)
    assert all(c.passed for c in checks), [(c.name, c.details) for c in checks if not c.passed]
    final = db.get(Asset, post.asset_ids[0])
    assert final.tags["source_asset_ids"] == [original.id, logo.id]
    assert (final.media["width"], final.media["height"]) == (1280, 720)
    assert final.media["bit_rate"] < 25_000_000
    assert final.media["duration"] == pytest.approx(3.5, abs=0.1)
    with av.open(io.BytesIO(storage(settings).read(final.storage_key))) as container:
        frames = [frame.to_image().getpixel((640, 360)) for frame in container.decode(video=0)]
    assert all(near(color, ORANGE) for color in frames[-90:])
