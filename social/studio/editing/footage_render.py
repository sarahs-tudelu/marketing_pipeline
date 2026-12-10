"""Read, transform and assemble company photos, video and sound."""

import base64
import hashlib
import io
import math
import wave
from fractions import Fraction

import av
import numpy as np
from botocore.exceptions import ClientError
from PIL import Image, ImageOps

from social.assets.rights import combined_rights
from social.models import Asset
from social.storage import ingest, source_files, storage
from social.studio.planning.idea_signals import END_CARD_SECONDS

from ..generation.video_rules import NO_LOGO, SILENCE_RMS, default_logo, seed_for
from ..generation.video_shape import brief_shape, video_size
from ..shared_media import has_live_destination, media_platform
from .edit_schema import (
    BACKGROUND,
    DUCK,
    FADE,
    FRAMES_PER_VIDEO,
    GUTTER,
    MAX_FRAMES,
    PUSH_IN,
    RATE,
    TOOLS,
    NoMatchingMedia,
    RealEditPlan,
    on_screen,
)
from .renditions import audio_samples, logo_card, media_input, video_sequence
from .renditions import blurred_fit as fit


def sample_times(duration):
    """When to sample a video for the editor: at least 6 frames, about one every 3 seconds, at most 20, so it
    sees where a movement such as a wall lowering starts and stops."""
    if duration <= 0:
        return [0.0]
    count = min(MAX_FRAMES, max(FRAMES_PER_VIDEO, math.ceil(duration / 3)))
    return [round(duration * (index + 0.5) / count, 2) for index in range(count)]


def video_frames(data, times):
    """Planner previews at the given seconds; never retain a list of full-resolution frames."""
    frames = []
    with av.open(io.BytesIO(data)) as container:
        stream = container.streams.video[0]
        for at in times:
            # Seek to the keyframe before each time instead of decoding a long video from the start.
            container.seek(int(at * 1_000_000), backward=True, any_frame=False)
            for picture in container.decode(stream):
                if picture.time is None or picture.time + 0.02 >= at:
                    preview = picture.to_image()
                    preview.thumbnail((768, 768))
                    frames.append(preview)
                    break
    return frames


def _picture(image):
    preview = image.copy()
    preview.thumbnail((768, 768))
    output = io.BytesIO()
    preview.convert("RGB").save(output, "JPEG", quality=85)
    return {
        "type": "input_image",
        "image_url": "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode(),
        "detail": "low",
    }


def _read(settings, asset):
    try:
        data = storage(settings).read(asset.storage_key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            raise FileNotFoundError(asset.original_name) from exc
        raise
    if hashlib.sha256(data).hexdigest() != asset.checksum:
        raise NoMatchingMedia(f"{asset.original_name} changed in storage; upload it again")
    return data


def _open(data):
    with Image.open(media_input(data)) as image:
        return ImageOps.exif_transpose(image).convert("RGB")


def _reduce(image, limit):
    if max(image.size) <= limit:
        return image
    smaller = image.copy()
    smaller.thumbnail((limit, limit), Image.Resampling.LANCZOS)
    return smaller


def orient(image, item):
    """Quarter turns, then a small straightening rotation cropped so no corners show."""
    if item.quarter_turns:
        turns = {1: Image.Transpose.ROTATE_270, 2: Image.Transpose.ROTATE_180, 3: Image.Transpose.ROTATE_90}
        image = image.transpose(turns[item.quarter_turns])
    if abs(item.straighten) >= 0.1:
        width, height = image.size
        angle = math.radians(abs(item.straighten))
        scale = math.cos(angle) + math.sin(angle) * max(width / height, height / width)
        image = image.rotate(-item.straighten, resample=Image.Resampling.BICUBIC)
        keep_w, keep_h = width / scale, height / scale
        image = image.crop((
            round((width - keep_w) / 2), round((height - keep_h) / 2),
            round((width + keep_w) / 2), round((height + keep_h) / 2),
        ))
    return image


def fill(image, width, height, focus_x=0.5, focus_y=0.5, zoom=1.0):
    """The picture cropped to width × height around the focus point and enlarged by zoom."""
    w, h = image.size
    if w / h > width / height:
        box_h, box_w = h, h * width / height
    else:
        box_w, box_h = w, w * height / width
    box_w, box_h = box_w / zoom, box_h / zoom
    x = min(max(focus_x * w, box_w / 2), w - box_w / 2)
    y = min(max(focus_y * h, box_h / 2), h - box_h / 2)
    box = (x - box_w / 2, y - box_h / 2, x + box_w / 2, y + box_h / 2)
    return image.resize((width, height), Image.Resampling.LANCZOS, box=box)


def adjust(image, item):
    """Brightness, contrast (around mid grey, so video doesn't flicker), saturation and warmth."""
    if (item.brightness, item.contrast, item.saturation, item.warmth) == (1.0, 1.0, 1.0, 0.0):
        return image
    pixels = np.asarray(image, dtype=np.float32) * item.brightness
    pixels = (pixels - 128) * item.contrast + 128
    grey = (pixels @ np.array([0.299, 0.587, 0.114], dtype=np.float32))[..., None]
    pixels = grey + (pixels - grey) * item.saturation
    pixels[..., 0] *= 1 + item.warmth
    pixels[..., 2] *= 1 - item.warmth
    return Image.fromarray(np.clip(pixels, 0, 255).round().astype(np.uint8), "RGB")


def frame(image, item, width, height, zoom=None):
    """One edited picture at the output size."""
    if item.framing == "fit":
        return adjust(fit(orient(image, item), width, height), item)
    return adjust(fill(orient(image, item), width, height, item.focus_x, item.focus_y, zoom or item.zoom), item)


def cells(layout, width, height, gap=GUTTER):
    """(x, y, width, height) of each collage cell, with an even gutter between and around them."""
    if layout == "single":
        return [(0, 0, width, height)]
    inner_w, inner_h = width - 2 * gap, height - 2 * gap
    half_w, half_h = (inner_w - gap) // 2, (inner_h - gap) // 2
    rest_w, rest_h = inner_w - half_w - gap, inner_h - half_h - gap
    if layout == "pair_stacked":
        return [(gap, gap, inner_w, half_h), (gap, gap + half_h + gap, inner_w, rest_h)]
    if layout == "pair_side":
        return [(gap, gap, half_w, inner_h), (gap + half_w + gap, gap, rest_w, inner_h)]
    if layout == "feature_three":
        upper = round((inner_h - gap) * 0.6)
        lower = inner_h - upper - gap
        below = gap + upper + gap
        return [(gap, gap, inner_w, upper), (gap, below, half_w, lower), (gap + half_w + gap, below, rest_w, lower)]
    return [
        (gap + col * (half_w + gap), gap + row * (half_h + gap), rest_w if col else half_w, rest_h if row else half_h)
        for row in (0, 1)
        for col in (0, 1)
    ]


def photo_post(pictures, plan, width, height):
    """JPEG bytes of one edited photo or a collage. `pictures` maps asset IDs to opened images."""
    if plan.layout == "single":
        item = plan.items[0]
        canvas = frame(_reduce(pictures[item.asset_id], 2 * max(width, height)), item, width, height)
    else:
        canvas = Image.new("RGB", (width, height), BACKGROUND)
        for (x, y, w, h), item in zip(cells(plan.layout, width, height), plan.items, strict=False):
            canvas.paste(frame(_reduce(pictures[item.asset_id], 2 * max(w, h)), item, w, h), (x, y))
    output = io.BytesIO()
    canvas.save(output, "JPEG", quality=92, optimize=True)
    return output.getvalue()


def still_clip(image, item, width, height, seconds):
    """An H.264 clip of a photo with a slow push-in, at the output size."""
    image = orient(_reduce(image, 2 * max(width, height)), item)
    composed = fit(image, width, height) if item.framing == "fit" else None
    count = max(1, round(seconds * 30))
    output = io.BytesIO()
    with av.open(output, "w", format="mp4") as target:
        stream = target.add_stream("libx264", rate=30)
        stream.width, stream.height, stream.pix_fmt = width, height, "yuv420p"
        stream.options = {"crf": "18", "preset": "veryfast"}
        for index in range(count):
            grow = 1 + PUSH_IN * index / max(1, count - 1)
            picture = (
                fill(composed, width, height, zoom=grow)
                if composed is not None
                else fill(image, width, height, item.focus_x, item.focus_y, item.zoom * grow)
            )
            still = av.VideoFrame.from_image(adjust(picture, item))
            still.pts, still.time_base = index, Fraction(1, 30)
            for packet in stream.encode(still):
                target.mux(packet)
        for packet in stream.encode():
            target.mux(packet)
    return output.getvalue()


def _place(track, samples, at, seconds):
    """Add samples to a (2, n) track at `at` seconds, with short fades so cuts don't click."""
    if samples is None or not samples.size:
        return
    length = min(samples.shape[1], round(seconds * RATE))
    chunk = samples[:, :length].copy()
    ramp = min(round(FADE * RATE), length // 2)
    if ramp:
        chunk[:, :ramp] *= np.linspace(0, 1, ramp, dtype=np.float32)
        chunk[:, -ramp:] *= np.linspace(1, 0, ramp, dtype=np.float32)
    start = round(at * RATE)
    end = min(start + length, track.shape[1])
    if end > start:
        track[:, start:end] += chunk[:, : end - start]


def _smooth(values, seconds=0.1):
    """A moving average, so the clips' sound fades under a bite instead of dropping."""
    width = max(1, round(seconds * RATE))
    padded = np.pad(values, (width // 2, width - width // 2 - 1), mode="edge")
    total = np.concatenate([[0.0], np.cumsum(padded, dtype=np.float64)])
    return ((total[width:] - total[:-width]) / width).astype(np.float32)


def wav(samples):
    pcm = (np.clip(samples, -1, 1).T * 32767).astype("<i2")
    output = io.BytesIO()
    with wave.open(output, "wb") as file:
        file.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
        file.writeframes(pcm.tobytes())
    return output.getvalue()


def soundtrack(plan, clips, has_sound, bites, footage, card):
    """The clips' own sound (when kept) with uploaded audio bites laid over it, or None when silent."""
    track = np.zeros((2, round((footage + card) * RATE)), dtype=np.float32)
    level = np.ones(track.shape[1], dtype=np.float32)
    position = 0.0
    for sounding, (data, start, seconds) in zip(has_sound, clips, strict=True):
        if plan.keep_clip_sound and sounding:
            _place(track, audio_samples(data, start, seconds), position, seconds)
        position += seconds
    laid = np.zeros_like(track)
    for cue in plan.audio:
        _place(laid, audio_samples(bites[cue.asset_id], cue.start, cue.duration), cue.at, cue.duration)
        level[round(cue.at * RATE) : round((cue.at + cue.duration) * RATE)] = DUCK
    mixed = track * _smooth(level) + laid
    if not mixed.size or float(np.sqrt(np.mean(np.square(mixed)))) < SILENCE_RMS:
        return None
    return wav(mixed)


def video_post(settings, plan, media, bites, width, height, logo, card, ambient, seed):
    """MP4 bytes and sound tags: the clips in order with their edits, the sound, then the logo."""
    from .platform_media import ambient_sound

    clips, transforms, sounding, rates = [], [], [], []
    for item in plan.items:
        asset, data = media[item.asset_id]
        seconds = round(on_screen(item), 2)
        if asset.media["mime"].startswith("image/"):
            clips.append((still_clip(_open(data), item, width, height, seconds), 0, seconds))
            transforms.append(None)
            sounding.append(False)
            rates.append(1)
        else:
            clips.append((data, item.start, seconds))
            transforms.append(_transform(item, width, height))
            # A sped-up clip's own sound would play too fast, so the music or audio bites carry it.
            sounding.append(bool(asset.media.get("audio_codecs")) and item.speed == 1)
            rates.append(item.speed)
    footage = sum(c[2] for c in clips)
    sound = soundtrack(plan, clips, sounding, bites, footage, card)
    if sound is None:
        # Every video has sound: silent footage gets the library's ambient music (company audio, not AI).
        sound, tags = ambient_sound(settings, ambient, footage + card, seed)
    else:
        tags = {"video_sound": "upload" if plan.audio else "own"}
    clips.append((logo_card(logo, width, height, card), 0, card))
    transforms.append(None)
    return video_sequence(clips, width, height, sound, transforms=transforms, playback_rates=rates + [1]), tags


def _transform(item, width, height):
    def apply(image):
        return frame(_reduce(image, 2 * max(width, height)), item, width, height)

    return apply


def real_copy(db, settings, job):
    from social.config import platform_name
    """Render the saved edit into a platform-ready company asset linked to everything it was made from."""
    from social.config import profiles
    from social.publishing.gate import media_errors

    from .platform_media import music_asset, real_ambient

    brief = job.brief
    saved = brief["real_edit"]
    plan = RealEditPlan.model_validate({k: v for k, v in saved.items() if k in RealEditPlan.model_fields})
    platform = media_platform(job)
    profile = profiles(settings)[platform]
    video = brief["real_format"] == "video"
    originals = [db.get(Asset, i) for i in dict.fromkeys(i.asset_id for i in plan.items)]
    sounds = [db.get(Asset, i) for i in dict.fromkeys(c.asset_id for c in plan.audio)]
    if any(a is None for a in originals + sounds):
        raise ValueError("Media chosen for this post is missing from the asset library. Remove the job and create the post again.")
    logo = music = None
    sound_tags = {}
    with source_files(settings, originals + sounds) as files:
        media = {a.id: (a, files[a.id]) for a in originals}
        if video:
            live = has_live_destination(db, settings, job)
            planned = brief.get("end_card") or {}
            logo = db.get(Asset, planned.get("asset_id", "")) or default_logo(db, live=live)
            if not logo:
                raise ValueError(NO_LOGO)
            card = planned.get("seconds", END_CARD_SECONDS)
            ambient = real_ambient(
                db,
                live=live,
                public=brief["rights"] != "not_public",
                track_id=brief.get("ambient_track_id", ""),
                style=brief.get("fallback_ambient_style", ""),
            )
            data, sound_tags = video_post(
                settings, plan, media, {a.id: files[a.id] for a in sounds},
                *video_size(profile, brief_shape(brief, platform)), _read(settings, logo), card, ambient,
                seed_for(job.batch_key.rsplit(":", 1)[0]),
            )
            music = music_asset(db, sound_tags)
            name = f"{job.platform}-{job.id}.mp4"
        else:
            pictures = {
                i: _reduce(_open(path), 2 * max(profile.image_width, profile.image_height))
                for i, (_, path) in media.items()
            }
            data = photo_post(pictures, plan, profile.image_width, profile.image_height)
            name = f"{job.platform}-{job.id}.jpg"
    used = originals + sounds + [a for a in (logo, music) if a]
    customer = [a for a in used if (a.tags or {}).get("real_customer_content")]
    edit = {k: v for k, v in saved.items() if k not in {"problem"}} | {"tools": TOOLS}
    result = ingest(
        db,
        settings,
        data,
        name,
        source="company",
        rights=combined_rights(brief["rights"], used),
        owner=brief.get("owner") or originals[0].owner,
        rights_expire_at=min([a.rights_expire_at for a in used if a.rights_expire_at], default=None),
        customer_permission=bool(customer),
        permission_reference="; ".join(dict.fromkeys(a.permission_reference for a in customer)),
        demo_only=any(a.demo_only for a in used),
        tags={
            "product": brief["product"],
            "campaign": brief["campaign"],
            **({"real_customer_content": True} if customer else {}),
            "source_asset_ids": [a.id for a in used],
            "rendition": {"platform": job.platform, "original_asset_id": originals[0].id},
            "media_job_id": job.id,
            "real_project": True,
            "standard_edit": edit,
            **({"replaces": brief["replaces"]} if brief.get("replaces") else {}),
            **({"change_request": brief["revision"].get("request", "")} if brief.get("revision") else {}),
            "creative_brief": {"prompt": brief["prompt"], "kind": brief["kind"], "concept": ""},
            "generated_audio": False,
            **(
                {"end_card": {
                    "asset_id": logo.id,
                    "checksum": logo.checksum,
                    "seconds": card,
                    "note": "The final seconds show Tudelu's official logo, supplied as company media and added by the app.",
                }}
                if logo
                else {}
            ),
            **sound_tags,
        },
    )
    errors = media_errors([result], profile, platform)
    if errors:
        raise ValueError(f"The edited post doesn't fit {platform_name(job.platform)}: " + ", ".join(errors))
    return result
