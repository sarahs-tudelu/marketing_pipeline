"""Clips never stop a movement partway: a partition lowering or retracting is shown from start to finish."""

import io
import json
from types import SimpleNamespace

import av
import numpy as np
import pytest
from PIL import Image

from social.providers import OpenAI
from social.publishing.pipeline import media_record
from social.storage import ingest
from social.studio.editing.edit_schema import EditItem, Movement, RealEditPlan
from social.studio.editing.footage_render import video_post
from social.studio.editing.motion import (
    fit_clip,
    fit_insert,
    footage_motion,
    measured_movements,
    whole_movements,
)
from social.studio.editing.real_edit import fit_plan, movement_notes, plan_edit
from social.studio.generation.prompting import OriginalCut
from social.studio.generation.video_segments import playback_rates, with_original_cuts
from social.studio.media_studio import queue_jobs
from tests.studio.test_real_edit import footage
from tests.studio.test_runway_media import brief_for

FPS = 24
SIZE = (320, 180)
GREY = (150, 150, 150)


def room():
    """A fixed shot of a textured room: flat 16-pixel blocks of colour, which compress without flicker."""
    blocks = np.random.default_rng(3).integers(40, 215, size=(SIZE[1] // 16 + 1, SIZE[0] // 16, 3), dtype=np.uint8)
    return np.kron(blocks, np.ones((16, 16, 1), dtype=np.uint8))[: SIZE[1]]


def encode(frames):
    stream = io.BytesIO()
    with av.open(stream, mode="w", format="mp4") as container:
        video = container.add_stream("libx264", rate=FPS)
        video.width, video.height, video.pix_fmt = *SIZE, "yuv420p"
        for image in frames:
            for packet in video.encode(av.VideoFrame.from_ndarray(image, format="rgb24")):
                container.mux(packet)
        for packet in video.encode():
            container.mux(packet)
    return stream.getvalue()


def lowering(seconds=8, start=2.0, stop=5.0):
    """A grey partition lowers from the ceiling between `start` and `stop` seconds, then stays down."""
    still, frames = room(), []
    for index in range(seconds * FPS):
        progress = min(1.0, max(0.0, (index / FPS - start) / (stop - start)))
        image = still.copy()
        image[: round(SIZE[1] * progress), 60:260] = GREY
        frames.append(image)
    return encode(frames)


def panning(seconds=4):
    still = room()
    return encode([np.roll(still, 3 * i, axis=1) for i in range(seconds * FPS)])


def test_the_partition_lowering_is_measured_and_a_camera_pan_is_told_apart():
    [run] = footage_motion(lowering())["moving"]
    assert run["from"] == pytest.approx(2.0, abs=0.3) and run["to"] == pytest.approx(5.0, abs=0.3)
    assert run["share"] < 0.25
    pan = footage_motion(panning())
    assert pan["moving"] and all(r["share"] >= 0.25 for r in pan["moving"])
    # A camera move isn't a movement to keep whole in an original cut.
    assert measured_movements(pan) == [] and measured_movements(pan, camera=True)


def test_a_clip_is_widened_to_the_whole_movement_and_sped_up_only_when_it_must_be():
    wall = [(1.2, 17.0)]
    # Cut in mid-movement: it starts before the partition moves and ends once it has stopped.
    assert whole_movements(3, 8, 59, wall) == (0.8, 18.0)
    assert fit_clip(3, 8, 59, wall, 20) == (0.8, 18.0, 1.0)
    # With 8 seconds left, the whole movement plays faster instead of being cut off.
    assert fit_clip(3, 8, 59, wall, 8) == (0.8, 18.0, 2.15)
    # A movement too long even at three times the speed: the clip ends before it starts.
    assert fit_clip(0, 8, 59, [(5, 40)], 4) == (0.0, 4.0, 1.0)
    assert fit_clip(0, 8, 59, [(5, 40)], 6) == (0.0, 5.0, 1.0)
    # Footage without movements is shortened as before, never sped up.
    assert fit_clip(3, 20, 59, [], 5) == (3, 8.0, 1.0)


def wall_video(motion=None):
    moving = [{"from": 1.2, "to": 17.0, "share": 0.02}, {"from": 20, "to": 37, "share": 0.6},
              {"from": 52, "to": 57.0, "share": 0.04}]
    return SimpleNamespace(id="wall", checksum="c", media={
        "mime": "video/mp4", "duration": 59.0, "motion": motion or {"seconds": 59.0, "moving": moving},
    })


def test_the_opening_and_closing_share_the_footage_instead_of_one_being_cut_off():
    plan = RealEditPlan(
        layout="sequence",
        items=[EditItem(asset_id="wall", start=3, end=8), EditItem(asset_id="wall", start=44, end=50)],
        movements=[
            Movement(asset_id="wall", start=3, end=16.5, what="the partition lowers"),
            Movement(asset_id="wall", start=42.5, end=55, what="the partition retracts"),
        ],
    )
    fitted = fit_plan(plan, [wall_video()], [], True, 12, clip_seconds=[3, 5])
    # Each starts just before its movement and ends once it has stopped (the measured motion runs on to 57);
    # both play equally faster to fit, past the 3-5 second clips the idea asked for.
    assert [(i.start, i.end, i.speed) for i in fitted.items] == [(0.8, 18.0, 2.76), (42.1, 58.0, 2.76)]
    assert sum((i.end - i.start) / i.speed for i in fitted.items) <= 12
    assert [m.what for m in fitted.movements] == ["the partition lowers", "the partition retracts"]
    assert movement_notes(fitted, [3, 5]) == [
        "Sped up so each movement shows from start to finish: clip 1 at 2.76×, clip 2 at 2.76×.",
        "Clips that show a movement keep all of it, so some run longer than 3–5 seconds.",
    ]
    # Two cuts into the same movement don't show it twice.
    twice = plan.model_copy(update={"items": [EditItem(asset_id="wall", start=3, end=8),
                                              EditItem(asset_id="wall", start=10, end=14)]})
    assert [(i.start, i.end, i.speed) for i in fit_plan(twice, [wall_video()], [], True, 30).items] == [
        (0.8, 18.0, 1.0)
    ]
    # Without movements, or with the admin's own trims, the clips stay as they were.
    for unchanged in (fit_plan(plan.model_copy(update={"movements": []}), [wall_video()], [], True, 12),
                      fit_plan(plan, [wall_video()], [], True, 12, whole=False)):
        assert [(i.start, i.end, i.speed) for i in unchanged.items] == [(3.0, 8.0, 1.0), (44.0, 50.0, 1.0)]


def test_a_sped_up_clip_ends_on_the_lowered_partition_and_leaves_out_its_own_sound(settings):
    clip, logo = lowering(), io.BytesIO()
    Image.new("RGBA", (200, 80), (20, 40, 80, 255)).save(logo, "PNG")
    asset = SimpleNamespace(id="wall", media={"mime": "video/mp4", "duration": 8.0, "audio_codecs": ["aac"]})
    plan = RealEditPlan(layout="sequence", items=[EditItem(asset_id="wall", start=1.0, end=6.0, speed=2.5)])
    data, tags = video_post(settings, plan, {"wall": (asset, clip)}, {}, *SIZE, logo.getvalue(), 1,
                            {"track": None, "style": "warm_pads"}, 0)
    assert tags["video_sound"] == "ambient"
    with av.open(io.BytesIO(data)) as video:
        frames = [f.to_ndarray(format="rgb24") for f in video.decode(video=0)]
    assert len(frames) == pytest.approx(3 * 30, abs=2)  # 2 seconds of footage, then the 1-second logo.
    first, last = frames[0], frames[2 * 30 - 2]
    assert not np.allclose(first[SIZE[1] // 2, SIZE[0] // 2], GREY, atol=12)
    assert np.allclose(last[SIZE[1] - 8, SIZE[0] // 2], GREY, atol=12)


def test_the_editor_sees_when_footage_moves_and_its_cut_is_widened(db, settings, house_logo, monkeypatch):
    clip = ingest(db, settings, lowering(), "partition.mp4", rights="public")
    db.commit()
    settings.ai_mode = "live"
    [job] = queue_jobs(db, settings, brief_for(db, settings, operation="real", duration=10, reference_ids=[clip.id]))
    db.commit()
    item = {"asset_id": clip.id, "start": 3, "end": 4, "focus_x": 0.5, "focus_y": 0.5, "zoom": 1, "straighten": 0,
            "quarter_turns": 0, "brightness": 1, "contrast": 1, "saturation": 1, "warmth": 0, "framing": "fill",
            "speed": 1, "note": "the partition lowering"}
    answer = {"layout": "sequence", "items": [item], "audio": [], "keep_clip_sound": True, "story": "", "problem": "",
              "changes": "", "movements": [{"asset_id": clip.id, "start": 2.4, "end": 4.6, "what": "partition lowers"}]}
    sent = {}

    def call(self, endpoint, payload):
        sent.update(payload)
        text = json.dumps(answer)
        return {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}

    monkeypatch.setattr(OpenAI, "call", call)
    plan_edit(db, settings, job)
    content = sent["input"][0]["content"]
    assert "Show each movement whole" in content[0]["text"]
    record = json.loads(content[1]["text"])
    [run] = record["moving"]
    assert run["from"] == pytest.approx(2.0, abs=0.3) and run["to"] == pytest.approx(5.0, abs=0.3)
    schema = sent["text"]["format"]["schema"]
    assert "movements" in schema["required"] and "speed" in json.dumps(schema)
    # The editor cut 3-4 s, inside the lowering; the saved clip runs from before it starts until after it stops.
    [saved] = job.brief["real_edit"]["items"]
    assert saved["start"] <= 1.8 and saved["end"] >= 5.5 and saved["speed"] == 1
    assert clip.media["motion"]["moving"] == record["moving"]


def test_an_original_cut_shows_a_whole_movement_and_fits_its_seconds():
    brief = {"video_segments": [{"duration": 8}], "runway_video_model": "veo3.1"}
    source = {"asset_id": "wall", "kind": "video", "seconds": 20,
              "moving": [{"from": 6, "to": 12, "share": 0.05}, {"from": 14, "to": 19, "share": 0.7}]}
    cut = OriginalCut(asset_id="wall", placement="middle", seconds=4, start=7)
    [_, insert, _] = with_original_cuts(brief, [cut], [source])
    assert (insert["source_start"], insert["speed"], insert["duration"]) == (5.6, 1.85, 4)
    # A camera move isn't widened, and a cut clear of movements stays as the writer chose.
    for start in (14.5, 1):
        [_, insert, _] = with_original_cuts(brief, [cut.model_copy(update={"start": start})], [source])
        assert (insert["source_start"], insert.get("speed")) == (start, None)
    assert fit_insert(8, 2, 20, [(6, 12)]) == (8, 1.0)  # 7.4 seconds can't fit in 2, even three times as fast.


def test_a_generated_take_longer_than_its_slot_plays_whole_instead_of_losing_its_end(db, settings):
    take = ingest(db, settings, footage(seconds=6, sound=False), "take.mp4", source="ai_generated",
                  generator="runway/veo3.1", prompt="A partition lowers", rights="public")
    segments = [
        {"index": 0, "duration": 5, "output_asset_id": take.id},
        {"index": 1, "duration": 4, "output_asset_id": take.id, "original_asset_id": take.id, "speed": 1.8},
        {"index": 2, "duration": 5, "output_asset_id": take.id, "source_start": 0.5, "playback_rate": 0.9},
        {"index": 3, "duration": 2, "output_asset_id": take.id},
    ]
    # Six seconds in a five-second slot play 1.2 times as fast; a 2-second slot would be too fast, so it's cut.
    assert playback_rates(db, segments, b"music") == [1.2, 1.8, 0.9, 1]
    # A clip's own sound can't be retimed, so without a soundtrack only a repair's saved rate changes.
    assert playback_rates(db, segments, None) == [1, 1, 0.9, 1]


def test_captions_dont_describe_speed_of_a_sped_up_video():
    edit = {"items": [{"asset_id": "wall", "start": 0, "end": 9, "speed": 2}]}
    asset = SimpleNamespace(id="out", source="company", media={"mime": "video/mp4", "duration": 7.5},
                            tags={"standard_edit": edit})
    assert "never describe how fast" in media_record(asset)["timing"]
    edit["items"][0]["speed"] = 1
    assert "timing" not in media_record(asset)
