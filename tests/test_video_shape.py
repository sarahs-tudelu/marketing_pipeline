"""A video takes the shape its idea asks for (9:16 or 16:9) on every platform it's posted to, and footage of
another shape is shown whole over a blurred copy of itself instead of between black bars."""

import io

import av
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from test_idea_plans import facts, logo  # noqa: F401
from test_real_edit import footage
from test_real_ideas import IDEA as REAL_IDEA
from test_real_ideas import library, plan, plan_form
from test_video_segments import brief

from social.app import create_app
from social.config import profiles
from social.idea_plan import plan_idea
from social.media_studio import process_jobs, queue_jobs
from social.models import Asset, MediaJob
from social.platform_media import fitted_copy
from social.renditions import fitted_frame
from social.runway import payload_for
from social.storage import ingest, storage


@pytest.mark.parametrize("text,shape", [
    ("30 second reel of partition walls in 9:16 format", "vertical"),
    ("Make the video 9:16", "vertical"),
    ("a vertical video of the wall closing", "vertical"),
    ("Please make it in portrait.", "vertical"),
    ("export as 1080x1920", "vertical"),
    ("shot vertically for TikTok", "vertical"),
    ("16:9 landscape video for LinkedIn", "landscape"),
    ("landscape format please", "landscape"),
    ("a widescreen montage", "landscape"),
    # Not a shape: garden lighting, the product's own parts, sizes, fractions and times.
    ("a pergola with landscape lighting in a garden", ""),
    ("vertical screens retracting vertically over the patio", ""),
    ("a 9x16 pergola on vertical posts", ""),
    ("the horizontal louvers", ""),
    ("9/16 inch bolts", ""),
    ("open at 19:16", ""),
    # Both shapes: each platform keeps its own.
    ("9:16 for Instagram and 16:9 for LinkedIn", ""),
])
def test_an_idea_names_a_shape_only_in_so_many_words(text, shape):
    from social.video_shape import requested_shape

    assert requested_shape(text) == shape


def test_runway_is_asked_for_the_shape_the_idea_names(settings):
    video = {"operation": "video", "generation_prompt": "A partition wall closing", "seed": 1, "duration": 5}
    # Without one, each platform's own: LinkedIn is landscape, Instagram vertical.
    assert payload_for(settings, video, "linkedin", [])[1]["ratio"] == "1280:720"
    assert payload_for(settings, video, "instagram", [])[1]["ratio"] == "720:1280"
    assert payload_for(settings, video | {"prompt": "A 9:16 reel of the wall"}, "linkedin", [])[1]["ratio"] == "720:1280"
    assert payload_for(settings, video | {"prompt": "landscape video"}, "instagram", [])[1]["ratio"] == "1280:720"
    # The scene image a clip is animated from has the clip's shape.
    scene = video | {"operation": "image", "video_scene": True, "prompt": "a vertical video"}
    assert payload_for(settings, scene, "x", [])[1]["ratio"] == "768:1376"
    edit = video | {"operation": "video_edit", "prompt": "make it 9:16"}
    assert payload_for(settings, edit, "linkedin", ["https://example.com/v.mp4"])[1]["targetAspectRatio"] == "9:16"


def test_footage_of_another_shape_is_fitted_whole_over_a_blurred_copy():
    wide = Image.new("RGB", (640, 360), (200, 60, 40))
    pixels = np.asarray(fitted_frame(wide, 360, 640)).astype(int)
    assert pixels.shape == (640, 360, 3)
    # The picture across the middle, and above and below it a darkened copy instead of black.
    assert pixels[320, 180].tolist() == pytest.approx([200, 60, 40], abs=3)
    assert pixels[20, 180].tolist() == pytest.approx([110, 33, 22], abs=3)
    # The output's own shape is only scaled.
    assert np.asarray(fitted_frame(Image.new("RGB", (64, 36), "white"), 640, 360)).min() == 255


def size_of(data):
    with av.open(io.BytesIO(data)) as source:
        stream = source.streams.video[0]
        return stream.width, stream.height


def middle_frame(data, at=1.0):
    with av.open(io.BytesIO(data)) as source:
        for frame in source.decode(video=0):
            if frame.time >= at:
                return frame.to_ndarray(format="rgb24").astype(int)


@pytest.mark.usefixtures("house_logo")
def test_an_ai_video_for_linkedin_and_instagram_is_vertical_when_the_idea_says_9_16(db, settings, monkeypatch):
    # Generated takes come back landscape, as the old shared render made them.
    monkeypatch.setattr("social.seed.seed_media", lambda duration=4: (b"", footage(duration, size=(640, 360))))
    jobs = queue_jobs(db, settings, brief(db, settings, prompt="A calm 9:16 sequence of a partition wall closing",
                                          platforms=["linkedin", "instagram"], duration=8, audio_prompt="Ambient music"))
    db.commit()
    for _ in range(12):
        process_jobs(db, settings)
    assert all(job.state == "complete" for job in jobs), [job.error for job in jobs]
    outputs = {db.get(Asset, job.output_asset_id).id for job in jobs}
    assert len(outputs) == 1, "Both platforms post the one vertical video"
    asset = db.get(Asset, outputs.pop())
    assert (asset.media["width"], asset.media["height"]) == (720, 1280)
    frame = middle_frame(storage(settings).read(asset.storage_key))
    # The landscape take fills the width; above it is its blurred copy, not black bars.
    assert frame[:200].mean() > 20


def test_a_real_project_video_for_linkedin_takes_the_shape_in_the_idea(db, settings, facts, logo):  # noqa: F811
    library(db, settings)
    with TestClient(create_app(settings)) as client:
        page = plan(client, facts, prompt=REAL_IDEA + " as a vertical video", platforms=["linkedin"]).text
        assert "A vertical 9:16 video for every platform, as written in your idea." in page
        assert client.post("/forms/ideas/create", data=plan_form(page) | {"mode": ["once"]}).status_code == 200
    job = db.scalar(select(MediaJob))
    for _ in range(3):
        process_jobs(db, settings)
    assert job.state == "complete", job.error
    media = db.get(Asset, job.output_asset_id).media
    assert (media["width"], media["height"]) == (720, 1280)


def test_your_own_video_posted_as_it_is_takes_the_shape_in_the_idea(db, settings):
    clip = ingest(db, settings, footage(3), "wall.mp4", rights="public")
    linkedin = profiles(settings)["linkedin"]
    data, _, _ = fitted_copy(settings, clip, linkedin, "linkedin")
    assert size_of(data) == (640, 360), "Without a shape it keeps its own"
    data, _, _ = fitted_copy(settings, clip, linkedin, "linkedin", shape="vertical")
    assert size_of(data) == (720, 1280)


def test_the_plan_page_says_the_video_takes_the_shape_in_the_idea(db, settings, facts):  # noqa: F811
    idea = "A 20 second 16:9 video of a pergola at dusk"
    planned = plan_idea(db, settings, idea=idea, facts_id=facts.id, has_logo=True, platforms=["instagram"])
    assert "A landscape 16:9 video for every platform, as written in your idea." in planned.notes
    image = plan_idea(db, settings, idea="A 16:9 photo of a pergola", requested_format="image", facts_id=facts.id)
    assert not any("16:9 video" in note for note in image.notes)
