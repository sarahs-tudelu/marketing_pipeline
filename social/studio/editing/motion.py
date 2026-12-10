"""How video moves, measured from the pixels.

Generated clips: whether each one actually moves. A clip whose middle never changes plays like a still photo, at
most with something moving near the edges. Veo returned clips like that when it was sent its scene as both the
first and the last frame. The visual check sees about one frame a second and can't judge that reliably.

Footage: when its picture moves, so a cut never stops a movement partway, such as a partition that is still
lowering or retracting. An editor names the movements it sees; the measured motion places where each starts and
stops, and a clip that reaches one is widened to show it whole (whole_movements, fit_clip)."""

import io
import math

import av
import numpy as np

from social.models import MediaJob
from social.storage import source_files, storage

from .renditions import MAX_SPEED, media_input

SAMPLES_PER_SECOND = 4
# Small grey frames: compression noise averages out, and a 90-second video stays quick to read.
WIDTH = 128
# A pixel has visibly changed when it differs from its clip's first frame by more than this, out of 255.
CHANGE_LEVEL = 12
# A clip is frozen when, at every sampled moment, less than 3% of the middle of the picture has visibly changed
# and the middle's average change stays under 4 of 255. Measured on the Runway clips of 17 Nov 2026: frozen Veo
# clips reached at most 1.4% and 1.7; clips that moved reached at least 46% and 27.
FROZEN_SHARE = 0.03
FROZEN_LEVEL = 4.0
# Too few samples to tell a frozen clip from a short one.
MIN_SAMPLES = 3
GENERATED = {"ai_generated", "ai_edited"}

# Footage is measured every STEP seconds. The picture moves when more than MOVING_SHARE of it has visibly changed
# since the last sample, or three times its quietest level for grainy footage, up to GRAIN: footage that moves
# from start to finish has no quiet level. Measured on two phone videos of motorized partitions (Nov 2026): a
# still shot changed 0.1-0.6% of the picture, a partition lowering or retracting 1.2-4%, and the camera moving
# 40-75%.
STEP = 0.2
MOVING_SHARE = 0.008
GRAIN = 0.05
# A pause shorter than this doesn't end a movement, and a change shorter than SHORT is a flicker.
PAUSE = 0.6
SHORT = 0.4
# A movement of the whole picture is usually the camera's, not the product's.
CAMERA_SHARE = 0.25
MOTION_VERSION = 1
# A clip keeps LEAD seconds before a movement starts and TAIL seconds after it comes to rest. An editor's times
# come from frames seconds apart, so they move by up to REFINE seconds to where the measured motion starts and stops.
LEAD = 0.4
TAIL = 1.0
REFINE = 2.0


def clip_motion(data, spans):
    """Measure each (start, end) span of a video, in seconds; one dict per span, in order."""
    found = [
        {"start": start, "end": end, "first": None, "next": start, "samples": 0,
         "centre_changed": 0.0, "centre_level": 0.0, "edges_changed": 0.0}
        for start, end in spans
    ]
    last_end = max((end for _, end in spans), default=0)
    with av.open(io.BytesIO(data)) as video:
        for frame in video.decode(video=0):
            at = float(frame.time or 0)
            if at >= last_end:
                break
            span = next((s for s in found if s["start"] <= at < s["end"]), None)
            if span is None or at + 1e-6 < span["next"]:
                continue
            span["next"] = max(span["next"], at) + 1 / SAMPLES_PER_SECOND
            height = max(2, round(frame.height * WIDTH / frame.width))
            grey = frame.reformat(width=WIDTH, height=height, format="gray").to_ndarray().astype(np.float32)
            span["samples"] += 1
            if span["first"] is None:
                span["first"] = grey
                continue
            change = np.abs(grey - span["first"])
            middle = np.zeros(change.shape, dtype=bool)
            middle[height // 4 : height - height // 4, WIDTH // 4 : WIDTH - WIDTH // 4] = True
            changed = change > CHANGE_LEVEL
            span["centre_changed"] = max(span["centre_changed"], float(changed[middle].mean()))
            span["centre_level"] = max(span["centre_level"], float(change[middle].mean()))
            span["edges_changed"] = max(span["edges_changed"], float(changed[~middle].mean()))
    return [
        {
            "start": s["start"],
            "end": s["end"],
            "centre_changed": round(s["centre_changed"], 4),
            "centre_level": round(s["centre_level"], 2),
            "edges_changed": round(s["edges_changed"], 4),
            "frozen": s["samples"] >= MIN_SAMPLES
            and s["centre_changed"] < FROZEN_SHARE
            and s["centre_level"] < FROZEN_LEVEL,
        }
        for s in found
    ]


def still_clips(db, settings, assets):
    """The generated clips in these assets whose picture doesn't move. Uploaded footage, video edits and
    offline placeholders aren't measured."""
    result = []
    for asset in assets:
        if not asset.media.get("mime", "").startswith("video/") or asset.source not in GENERATED or asset.demo_only:
            continue
        job = db.get(MediaJob, asset.tags.get("media_job_id") or "")
        if (
            not job
            or job.brief.get("operation") != "video"
            or job.brief.get("as_uploaded")
            or job.brief.get("execution_mode") == "fixture"
        ):
            continue
        # The logo ending is still by design.
        footage = float(asset.media.get("duration") or 0) - float((asset.tags.get("end_card") or {}).get("seconds", 0))
        sequence = asset.tags.get("video_sequence") or []
        segments = sequence or [{"index": 0, "start": 0, "duration": footage}]
        # Original shots have no generated motion to assess. Use the worker's saved timeline.
        original_indices = {s["index"] for s in job.brief.get("video_segments", []) if s.get("original_asset_id")}
        if job.output_asset_id == asset.id and original_indices:
            segments = [s for s in segments if s["index"] not in original_indices]
        spans = [(s["start"], min(s["start"] + s["duration"], footage)) for s in segments]
        try:
            measured = clip_motion(storage(settings).read(asset.storage_key), spans)
        except (av.FFmpegError, ValueError):
            continue  # Unreadable media fails the media checks; there is nothing to measure here.
        for segment, clip in zip(segments, measured):
            if clip["frozen"]:
                result.append(clip | {"asset_id": asset.id, "clip": segment["index"] + 1 if sequence else 0})
    return result


def still_reason(clip):
    """What the held post shows for a frozen clip. The seconds are written so they aren't read as a time range
    (see clip_replace.flagged), which could also mark the next clip; problem_seconds places it instead."""
    where = (
        f"Clip {clip['clip']} (seconds {round(clip['start'], 1):g}–{round(clip['end'], 1):g})"
        if clip["clip"]
        else "The video"
    )
    edges = ", with movement only near the edges" if clip["edges_changed"] >= FROZEN_SHARE else ""
    return (
        f"{where} is frozen: the middle of the picture barely changes for the whole clip{edges}, so it plays "
        "like a still photo. Make it again with the people or the setting doing something and one camera move."
    )


def middle_second(clip):
    return round((clip["start"] + clip["end"]) / 2, 2)


def _soften(grey):
    """A 3 × 3 average, so sensor grain and compression noise don't read as movement."""
    padded = np.pad(grey.astype(np.float32), 1, mode="edge")
    rows, cols = grey.shape
    return sum(padded[y : y + rows, x : x + cols] for y in range(3) for x in range(3)) / 9


def footage_motion(data):
    """When a video's picture moves: {"seconds": its length, "moving": [{"from", "to", "share"}]}, in seconds from
    its first frame, with share the typical part of the picture that changes during each run."""
    stamps, levels, previous, following, origin = [], [], None, 0.0, None
    with av.open(media_input(data)) as video:
        stream = video.streams.video[0]
        stream.thread_type = "AUTO"
        for frame in video.decode(stream):
            at = float(frame.time) if frame.time is not None else following + (origin or 0.0)
            origin = at if origin is None else origin
            at -= origin
            if at + 1e-6 < following:
                continue
            following = at + STEP
            height = max(3, round(frame.height * WIDTH / frame.width))
            grey = _soften(frame.reformat(width=WIDTH, height=height, format="gray").to_ndarray())
            if previous is not None:
                levels.append(float(np.mean(np.abs(grey - previous) > CHANGE_LEVEL)))
            stamps.append(at)
            previous = grey
    if not stamps:
        raise ValueError("The video has no frames to measure")
    seconds = round(stamps[-1] + STEP, 2)
    if not levels:
        return {"seconds": seconds, "moving": []}
    threshold = max(MOVING_SHARE, min(GRAIN, 3 * float(np.percentile(levels, 10))))
    runs = []
    for index, level in enumerate(levels):
        if level <= threshold:
            continue
        # levels[index] is the change between stamps[index] and stamps[index + 1].
        if runs and stamps[index] - runs[-1][1] < PAUSE:
            runs[-1][1:] = [stamps[index + 1], runs[-1][2] + [level]]
        else:
            runs.append([stamps[index], stamps[index + 1], [level]])
    moving = [
        {"from": round(a, 2), "to": round(b, 2), "share": round(float(np.median(shares)), 3)}
        for a, b, shares in runs
        if b - a >= SHORT
    ]
    return {"seconds": seconds, "moving": moving}


def asset_motion(asset, read):
    """The measured motion of a video asset, saved on it. `read()` gives its bytes or a verified file path when it
    hasn't been measured. None for other media and for footage that can't be decoded."""
    if not asset.media.get("mime", "").startswith("video/"):
        return None
    saved = asset.media.get("motion")
    checksum = getattr(asset, "checksum", None)
    if isinstance(saved, dict) and saved.get("version") == MOTION_VERSION and saved.get("checksum") == checksum:
        return saved
    try:
        measured = footage_motion(read())
    except (av.FFmpegError, ValueError, IndexError, OSError):
        return None
    saved = measured | {"version": MOTION_VERSION, "checksum": checksum}
    asset.media = asset.media | {"motion": saved}
    return saved


def measure_footage(settings, assets):
    """Measure and save the motion of the videos among `assets` that haven't been measured."""
    pending = [
        a for a in assets
        if a.media.get("mime", "").startswith("video/")
        and (a.media.get("motion") or {}).get("version") != MOTION_VERSION
    ]
    if pending:
        with source_files(settings, pending) as files:
            for asset in pending:
                asset_motion(asset, lambda a=asset: files[a.id])


def measured_movements(motion, *, camera=False):
    """(start, end) of each measured run of motion, leaving out moves of the whole picture unless `camera`."""
    return [
        (r["from"], r["to"]) for r in (motion or {}).get("moving", []) if camera or r["share"] < CAMERA_SHARE
    ]


def placed_movements(spans, length, motion=None):
    """Movements an editor saw, as (start, end) seconds, each widened by up to REFINE seconds to where the
    measured motion around it starts and stops, then merged where they overlap."""
    runs = measured_movements(motion, camera=True)
    placed = []
    for start, end in spans:
        start, end = max(0.0, float(start)), min(float(length), float(end))
        if end - start < STEP:
            continue
        for a, b in runs:
            if a < start < b:
                start = max(a, start - REFINE)
            if a < end < b:
                end = min(b, end + REFINE)
        placed.append((round(start, 2), round(end, 2)))
    merged = []
    for start, end in sorted(placed):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def whole_movements(start, end, length, movements):
    """[start, end] widened so it neither starts nor ends partway through a movement."""
    widened = True
    while widened:
        widened = False
        for a, b in movements:
            if a < start < b:
                start, widened = max(0.0, a - LEAD), True
            if a < end < b:
                end, widened = min(float(length), b + TAIL), True
    return round(start, 2), round(end, 2)


def faster(seconds, room):
    """The speed, to a hundredth and rounded up, at which `seconds` of footage fit in `room` seconds."""
    return math.ceil(round(seconds / room * 100, 6)) / 100


def fit_clip(start, end, length, movements, room, speed=1.0):
    """(start, end, speed) for a clip of footage that shows every movement it reaches from start to finish and
    stays on screen for at most `room` seconds, (end - start) / speed.

    A clip that reaches a movement is widened to the whole of it and plays faster, at most MAX_SPEED times, when
    it then runs too long. A clip that still doesn't fit ends at the latest moment that doesn't cut a movement:
    before one starts or after one stops. Footage without movements is shortened to fit, as before."""
    speed = min(MAX_SPEED, max(1.0, float(speed)))
    start, end = whole_movements(start, end, length, movements)
    if end - start <= room * speed + 1e-6:
        return start, end, speed

    def fits(stop):
        seconds = stop - start
        if seconds <= room * speed + 1e-6:
            return speed
        reaches = any(start < b and a < stop for a, b in movements)
        return faster(seconds, room) if reaches and seconds <= room * MAX_SPEED + 1e-6 else None

    reach = start + room * speed
    stops = [] if any(a < reach < b for a, b in movements) else [reach]
    for a, b in movements:
        stops += [s for s in (a, min(float(length), b + TAIL)) if start < s <= end]
    for stop in sorted(stops, reverse=True):
        if (pace := fits(stop)) is not None:
            return start, round(stop, 2), pace
    return start, round(reach, 2), speed


def fit_insert(start, seconds, length, movements):
    """(start, speed) for a cut of footage that lasts `seconds` on screen: one that would start or stop partway
    through a movement shows the whole movement instead, sped up as needed, or stays as it was when even
    MAX_SPEED can't fit it."""
    wide_start, wide_end = whole_movements(start, start + seconds, length, movements)
    span = wide_end - wide_start
    if span <= seconds + 1e-6 or span > seconds * MAX_SPEED + 1e-6:
        return start, 1.0
    speed = faster(span, seconds)
    return round(max(0.0, min(wide_start, float(length) - seconds * speed)), 2), speed
