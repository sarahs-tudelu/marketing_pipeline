"""A video takes the shape its idea asks for (9:16 or 16:9) on every platform it's posted to, and footage of
another shape is shown whole over a blurred copy of itself instead of between black bars."""

import io

import av
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from social.app import create_app
from social.config import profiles
from social.models import Asset, MediaJob, Post
from social.storage import ingest, storage
from social.studio.editing.platform_media import fitted_copy
from social.studio.editing.renditions import fitted_frame
from social.studio.generation.runway import payload_for
from social.studio.media_studio import process_jobs, queue_jobs
from social.studio.planning.idea_plan import plan_idea
from social.studio.recovery import held_reason
from tests.studio.test_idea_plans import facts, logo  # noqa: F401
from tests.studio.test_real_edit import footage
from tests.studio.test_real_ideas import IDEA as REAL_IDEA
from tests.studio.test_real_ideas import library, plan, plan_form
from tests.studio.test_video_segments import brief

V, L = "vertical", "landscape"


@pytest.mark.parametrize("text,shapes", [
    # For every platform.
    ("30 second reel of partition walls in 9:16 format", {"": V}),
    ("Make the video 9:16", {"": V}),
    ("a vertical video of the wall closing", {"": V}),
    ("Please make it in portrait.", {"": V}),
    ("export as 1080x1920", {"": V}),
    ("landscape format please", {"": L}),
    ("a widescreen montage", {"": L}),
    ("9:16 for all platforms", {"": V}),
    # For the platforms named.
    ("Our partition wall closing, introductory post, 9:16 for Instagram", {"instagram": V}),
    ("Instagram needs a 9:16", {"instagram": V}),
    ("a vertical video for Instagram Reels", {"instagram": V}),
    ("shot vertically for TikTok", {"tiktok": V}),
    ("9:16 for Instagram and 16:9 for LinkedIn", {"instagram": V, "linkedin": L}),
    ("Instagram and Facebook in 9:16, LinkedIn in 16:9", {"instagram": V, "facebook": V, "linkedin": L}),
    ("for Instagram: 9:16, for X: 16:9", {"instagram": V, "x": L}),
    ("Make it 9:16 for Instagram and Facebook, and keep LinkedIn and X as they are", {"instagram": V, "facebook": V}),
    # What the footage already is, not a request.
    ("Instagram needs a 9:16, the original is 16:9", {"instagram": V}),
    ("our footage was shot in 16:9, make it 9:16", {"": V}),
    # Not a shape: garden lighting, the product's own parts, sizes, fractions and times.
    ("a pergola with landscape lighting in a garden", {}),
    ("vertical screens retracting vertically over the patio", {}),
    ("a 9x16 pergola on vertical posts", {}),
    ("the horizontal louvers", {}),
    ("9/16 inch bolts", {}),
    ("open at 19:16", {}),
    # Both shapes for the same platforms: each keeps its own.
    ("9:16 and 16:9", {}),
])
def test_an_idea_names_a_shape_only_in_so_many_words(text, shapes):
    from social.studio.generation.video_shape import requested_shapes

    assert requested_shapes(text) == shapes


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
    # A scene: a red-brown wall with a lighter band along its edges.
    wide = Image.new("RGB", (640, 360), (200, 60, 40))
    wide.paste((230, 200, 160), (0, 0, 640, 30))
    pixels = np.asarray(fitted_frame(wide, 360, 640)).astype(int)
    assert pixels.shape == (640, 360, 3)
    # The picture across the middle, and above and below it a darkened copy instead of black.
    assert pixels[320, 180].tolist() == pytest.approx([200, 60, 40], abs=3)
    top = pixels[20, 180]
    assert 40 < top.mean() < 160 and top.tolist() != pytest.approx([200, 60, 40], abs=10)
    # A frame on a plain background, such as the logo card, is extended with that background.
    card = Image.new("RGB", (640, 360), (23, 61, 53))
    card.paste((240, 240, 240), (270, 150, 370, 210))
    pixels = np.asarray(fitted_frame(card, 360, 640)).astype(int)
    assert pixels[20, 180].tolist() == [23, 61, 53] and pixels[320, 180].tolist() == pytest.approx([240] * 3, abs=3)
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
    idea = "A 20 second video of a pergola at dusk, 9:16 for Instagram"
    planned = plan_idea(db, settings, idea=idea, facts_id=facts.id, has_logo=True, platforms=["instagram", "x"])
    assert "A vertical 9:16 video for Instagram, as written in your idea." in planned.notes
    image = plan_idea(db, settings, idea="A 16:9 photo of a pergola", requested_format="image", facts_id=facts.id)
    assert not any("16:9 video" in note for note in image.notes)


FOUR = ["linkedin", "facebook", "instagram", "x"]


def post_as_it_is(db, settings, facts, idea):  # noqa: F811
    """The reported case: a 16:9 video of your own, posted as it is to LinkedIn, Facebook, Instagram and X."""
    with TestClient(create_app(settings)) as client:
        data = {"csrf": client.get("/api/session").json()["csrf"], "prompt": idea, "format": "auto", "kind": "auto",
                "platforms": FOUR, "rights": "public", "facts_id": facts.id, "upload_use": "as_is"}
        page = client.post("/forms/ideas/plan", data=data,
                           files=[("files", ("wall.mp4", footage(4, size=(1920, 1080)), "video/mp4"))]).text
        assert client.post("/forms/ideas/create", data=plan_form(page) | {"mode": ["once"]}).status_code == 200
    for _ in range(4):
        process_jobs(db, settings)
    sizes = {}
    for job in db.scalars(select(MediaJob)):
        assert job.state == "complete", job.error
        post = db.get(Post, job.post_id)
        assert post.status != "held", held_reason(db, post)
        media = db.get(Asset, post.asset_ids[0]).media
        sizes[job.platform] = (media["width"], media["height"])
    return page, sizes


def test_your_16_9_video_gets_a_9_16_copy_for_instagram_when_the_idea_asks(db, settings, facts, logo):  # noqa: F811
    page, sizes = post_as_it_is(db, settings, facts, "Our partition wall closing, introductory post, 9:16 for Instagram")
    assert "A vertical 9:16 video for Instagram, as written in your idea." in page
    # Instagram gets its own vertical copy; the others keep the video's own shape.
    assert sizes == {"instagram": (720, 1280), "linkedin": (1280, 720), "facebook": (1280, 720), "x": (1280, 720)}


def test_your_16_9_video_is_9_16_everywhere_when_the_idea_asks_for_9_16(db, settings, facts, logo):  # noqa: F811
    _, sizes = post_as_it_is(db, settings, facts, "Our partition wall closing, introductory post, in 9:16 format")
    assert set(sizes.values()) == {(720, 1280)}


@pytest.mark.usefixtures("house_logo")
def test_an_ai_video_gets_a_copy_in_the_shape_asked_for_one_platform(db, settings, monkeypatch):
    monkeypatch.setattr("social.seed.seed_media", lambda duration=4: (b"", footage(duration, size=(640, 360))))
    jobs = queue_jobs(db, settings, brief(db, settings, prompt="A calm sequence of a partition wall, 9:16 for Instagram",
                                          platforms=["linkedin", "instagram"], duration=8, audio_prompt="Ambient music"))
    db.commit()
    for _ in range(12):
        process_jobs(db, settings)
    assert all(job.state == "complete" for job in jobs), [job.error for job in jobs]
    sizes = {job.platform: (db.get(Asset, job.output_asset_id).media["width"],
                            db.get(Asset, job.output_asset_id).media["height"]) for job in jobs}
    # One Runway render in LinkedIn's shape, and a vertical copy of it for Instagram without another request.
    assert sizes == {"linkedin": (1280, 720), "instagram": (720, 1280)}
