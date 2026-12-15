"""Create separately tracked publishing renditions; never replace source media."""

import hashlib
import io
from fractions import Fraction

import av
import numpy as np
from PIL import Image, ImageFilter, ImageOps

from social.assets.image_provenance import TYPES, declaration_xmp, inspect_xmp, read_image_provenance

# The fastest a clip plays: a slow movement sped up so it shows whole, like a time-lapse.
MAX_SPEED = 3.0


def fitted_size(width, height, box_width, box_height, low, high):
    """Output size for real media: its own shape, scaled down to fit the platform's box.

    Landscape media uses the box turned sideways. A shape the platform doesn't accept is padded
    to the platform's box instead. Sizes are never scaled up, and are always even.
    """
    ratio = width / max(height, 1)
    if not low <= ratio <= high:
        return box_width, box_height
    if ratio > 1:
        box_width, box_height = max(box_width, box_height), min(box_width, box_height)
    scale = min(1, box_width / width, box_height / height)
    return max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)


def blurred_fit(image, width, height):
    """The whole picture over a blurred, darkened copy of itself that fills the shape."""
    back = ImageOps.fit(image, (max(1, width // 4), max(1, height // 4)))
    back = back.filter(ImageFilter.GaussianBlur(8)).resize((width, height), Image.Resampling.BICUBIC)
    back = Image.eval(back, lambda value: int(value * 0.55))
    front = ImageOps.contain(image, (width, height), Image.Resampling.LANCZOS)
    back.paste(front, ((width - front.width) // 2, (height - front.height) // 2))
    return back


def fitted_frame(picture, width, height):
    """A video frame at the output size: scaled when it has the output's shape, otherwise shown whole over a
    blurred copy of itself, so landscape footage in a vertical video (or the reverse) has no black bars. A
    frame on a plain background, such as the logo card, is extended with that background instead."""
    if abs(picture.width / max(picture.height, 1) - width / height) <= 0.02:
        return ImageOps.pad(picture, (width, height), color="black")
    pixels = np.asarray(picture.convert("RGB"))
    edges = np.concatenate([pixels[0], pixels[-1], pixels[:, 0], pixels[:, -1]])
    if edges.std(axis=0).max() < 3:
        return ImageOps.pad(picture, (width, height), color=tuple(int(c) for c in np.median(edges, axis=0)))
    return blurred_fit(picture, width, height)


def image_rendition(data, width, height, *, source=None, generator=None):
    with Image.open(io.BytesIO(data)) as image:
        inherited = inspect_xmp(image.info)
        if source == "company" and inherited["ai_declared"]:
            raise ValueError("An embedded AI declaration cannot be removed by choosing company media")
        if source is None and inherited["ai_declared"]:
            source = next(k for k, v in TYPES.items() if v == inherited["digital_source_type"])
            generator = inherited.get("ai_system") or "Unspecified AI system (source IPTC declaration)"
        xmp = declaration_xmp(source, generator, hashlib.sha256(data).hexdigest()) if source in TYPES else None
        image = ImageOps.exif_transpose(image).convert("RGB")
        image = ImageOps.pad(image, (width, height), color="#f4f2ed")
        output = io.BytesIO()
        image.save(output, "JPEG", quality=92, optimize=True, **({"xmp": xmp} if xmp else {}))
        result = output.getvalue()
        if xmp and read_image_provenance(result)["digital_source_type"] != TYPES[source]:
            raise ValueError("The image encoder did not retain the required IPTC AI declaration")
        return result


def media_input(data):
    """PyAV/Pillow input: original bytes for small media, verified file paths for large sequences."""
    return io.BytesIO(data) if isinstance(data, (bytes, bytearray, memoryview)) else str(data)


def audio_samples(data, start=0, duration=None):
    with av.open(media_input(data)) as source:
        if not source.streams.audio:
            return None
        stream = source.streams.audio[0]
        resampler = av.AudioResampler(format="fltp", layout="stereo", rate=48000)
        parts = []
        count = 0
        begin = round(start * 48000)
        end = None if duration is None else round((start + duration) * 48000)

        def keep(frames):
            nonlocal count
            for frame in frames:
                samples = frame.to_ndarray()
                stop = count + samples.shape[1]
                left = max(begin - count, 0)
                right = min(samples.shape[1], end - count) if end is not None else samples.shape[1]
                if right > left:
                    parts.append(samples[:, left:right].copy())
                count = stop

        for frame in source.decode(stream):
            keep(resampler.resample(frame))
            if end is not None and count >= end:
                break
        keep(resampler.resample(None))
        if not parts:
            return None
        return np.concatenate(parts, axis=1)


def video_rendition(data, width, height, duration, soundtrack=None, *, start=0):
    """Fit a source interval without altering the original."""
    return video_sequence([(data, start, duration)], width, height, soundtrack)


def video_sequence(clips, width, height, soundtrack=None, *, require_full_duration=False, transforms=None,
                   playback_rates=None, max_bytes=100_000_000):
    """Join ordered source intervals, retaining their audio timing or replacing the soundtrack.

    `transforms` optionally gives each clip a function that turns a decoded frame into the output-sized
    picture (see social/studio/editing/real_edit.py); without one the frame is fitted (see fitted_frame).
    """
    transforms = list(transforms or [None] * len(clips))
    output = io.BytesIO()
    audio_parts = []
    with av.open(output, "w", format="mp4") as target:
        video = target.add_stream("libx264", rate=30)
        video.width, video.height, video.pix_fmt = width, height, "yuv420p"
        video.gop_size = 60  # Two-second keyframe spacing also fits Facebook Reels' 2-5 second GOP limit.
        # Cap bursts well below the 25 Mbps delivery limit. Reserve room for stereo AAC,
        # MP4 headers and the encoder buffer even when the finished video runs 90 seconds.
        seconds = sum(clip[2] for clip in clips)
        kbps = min(16_000, max(128, int(max_bytes * 8 * 0.9 / 1000 / max(seconds, 1)) - 256))
        video.options = {"crf": "21", "preset": "veryfast", "maxrate": f"{kbps}k",
                         "bufsize": f"{kbps // 2}k"}
        next_index = 0
        # Add the audio stream before writing the MP4 header; absent clips get timed silence.
        has_audio = soundtrack is not None
        if not has_audio:
            for data, _, _ in clips:
                with av.open(media_input(data)) as source:
                    has_audio = has_audio or bool(source.streams.audio)
        audio = target.add_stream("aac", rate=48000) if has_audio else None
        if audio:
            audio.layout = "stereo"
        rates = playback_rates or [1] * len(clips)
        for (data, start, duration), transform, speed in zip(clips, transforms, rates, strict=True):
            if speed != 1 and (soundtrack is None or not .75 <= speed <= MAX_SPEED):
                raise ValueError("A trimmed shot needs a separate soundtrack and a supported playback rate.")
            if start < 0 or not 0 < duration <= 90 or next_index + round(duration * 30) > 2700:
                raise ValueError("Video intervals must fit the 90-second finished-video limit")
            clip_start = next_index
            max_frames = round(duration * 30)
            with av.open(media_input(data)) as source:
                original = source.streams.video[0]
                fps = float(original.average_rate or 30)
                origin = None
                for index, frame in enumerate(source.decode(original)):
                    stamp = float(frame.time) if frame.time is not None else index / fps
                    if origin is None:
                        origin = stamp
                    end = clip_start + min(max_frames, round((stamp - origin + 1 / fps - start) * 30 / speed))
                    if end <= next_index:
                        continue
                    picture = frame.to_image()
                    fitted = transform(picture) if transform else fitted_frame(picture, width, height)
                    while next_index < end:
                        encoded_frame = av.VideoFrame.from_image(fitted)
                        encoded_frame.pts, encoded_frame.time_base = next_index, Fraction(1, 30)
                        for packet in video.encode(encoded_frame):
                            target.mux(packet)
                        next_index += 1
                    if next_index - clip_start >= max_frames:
                        break
            length = next_index - clip_start
            if not length or (require_full_duration and length < max_frames - 1):
                raise ValueError("A video segment is shorter than its planned duration; inspect the saved output")
            if audio and soundtrack is None:
                samples = audio_samples(data, start, length / 30)
                chunk = np.zeros((2, length * 1600), dtype=np.float32)
                if samples is not None:
                    available = min(chunk.shape[1], samples.shape[1])
                    chunk[:, :available] = samples[:, :available]
                audio_parts.append(chunk)
        if not next_index:
            raise ValueError("Generated video contains no frames")
        for packet in video.encode():
            target.mux(packet)
        if audio:
            samples = audio_samples(soundtrack, duration=next_index / 30) if soundtrack is not None else np.concatenate(audio_parts, axis=1)
            if samples is None:
                raise ValueError("The replacement soundtrack contains no decodable audio")
            total = next_index * 1600
            for start in range(0, total, 1024):
                length = min(1024, total - start)
                chunk = np.zeros((2, length), dtype=np.float32)
                available = max(0, min(length, samples.shape[1] - start))
                chunk[:, :available] = samples[:, start : start + available]
                frame = av.AudioFrame.from_ndarray(chunk, format="fltp", layout="stereo")
                frame.sample_rate, frame.pts, frame.time_base = 48000, start, Fraction(1, 48000)
                for packet in audio.encode(frame):
                    target.mux(packet)
            for packet in audio.encode():
                target.mux(packet)
    return output.getvalue()


def logo_card(logo, width, height, seconds, *, fade=0.0):
    """A silent end card: the uploaded logo, unaltered, centered on a plain background.

    The video cuts straight to it; `fade` (seconds) fades the logo in from the background instead.
    """
    with Image.open(io.BytesIO(logo)) as source:
        mark = ImageOps.exif_transpose(source).convert("RGBA")
    mark.thumbnail((round(width * 0.56), round(height * 0.3)), Image.Resampling.LANCZOS)
    alpha = np.asarray(mark.getchannel("A"), dtype=np.float32) / 255
    rgb = np.asarray(mark.convert("RGB"), dtype=np.float32)
    weight = alpha.sum()
    luminance = float((rgb @ [0.299, 0.587, 0.114] * alpha).sum() / weight) if weight else 0
    # Light logos (for example white on transparent) need a dark background to stay visible.
    background = (17, 17, 17) if luminance > 200 else (255, 255, 255)
    still = Image.new("RGB", (width, height), background)
    still.paste(mark, ((width - mark.width) // 2, (height - mark.height) // 2), mark)
    blank = Image.new("RGB", (width, height), background)
    output = io.BytesIO()
    frames = round(seconds * 30)
    with av.open(output, "w", format="mp4") as target:
        video = target.add_stream("libx264", rate=30)
        video.width, video.height, video.pix_fmt = width, height, "yuv420p"
        video.gop_size = 60
        video.options = {"crf": "18", "preset": "veryfast"}
        for index in range(frames):
            level = min(1, index / round(fade * 30)) if round(fade * 30) else 1
            frame = av.VideoFrame.from_image(Image.blend(blank, still, level) if level < 1 else still)
            frame.pts, frame.time_base = index, Fraction(1, 30)
            for packet in video.encode(frame):
                target.mux(packet)
        for packet in video.encode():
            target.mux(packet)
    return output.getvalue()
