"""Real company photos and videos, edited with standard tools into posts that show completed projects.

Real media is never sent to Runway. A vision model chooses which photos or clips to use and the edit
values; this module applies them with ordinary image and video code: cropping and reframing,
straightening, modest brightness, contrast, saturation and warmth corrections, collages, trimming and
joining clips, speeding up a slow movement, a slow push-in on a photo shown in a video, and placing uploaded
audio. Nothing is added to or removed from what the camera recorded, so the result stays company media with
no AI label. A clip never stops partway through a movement the editor saw, such as a partition lowering or
retracting: it is widened to show the whole movement and sped up when it then runs too long (social/studio/editing/motion.py).
AI images and videos, including Runway re-renders of uploads, are the inspiration posts.
"""

import json
import math
import re
from itertools import islice

import av
import httpx
from PIL import Image

from social.ai.structured import response_json, strict_schema
from social.assets.library import drive_search_text
from social.assets.provenance import requires_ai_review
from social.db import now
from social.prompts.studio.footage import PLANNER_INSTRUCTIONS
from social.storage import load_assets
from social.studio.planning.idea_signals import END_CARD_SECONDS

from ..generation.video_shape import brief_shape, requested_shape, requested_shapes, shape_note, video_size
from ..shared_media import media_platform, render_platform
from .edit_schema import (
    LAYOUTS,
    MAX_ITEMS,
    MAX_SEARCH_BATCHES,
    MAX_STILL_SECONDS,
    MIN_SECONDS,
    VERSION,
    AudioCue,
    EditItem,
    NoMatchingMedia,
    RealEditPlan,
    on_screen,
)
from .footage_render import (
    _open,
    _picture,
    _read,
    _reduce,
    real_copy,  # noqa: F401
    sample_times,
    video_frames,
)
from .motion import asset_motion, faster, fit_clip, placed_movements, whole_movements
from .real_sources import candidate_batches, job_batches, no_real_media, real_asset, real_sound, recent_uses
from .renditions import MAX_SPEED

# Ideas about a process (an installation, a build, a walk-through) are shown as video.
_SEQUENCE = re.compile(
    r"\b(process|steps?|install\w*|progress|timeline|time-?lapse|walk-?through|tour|before and after|how)\b", re.I
)
DEFAULT_SECONDS = 20
_FOOTAGE = re.compile(r"\b(clips?|footage)\b", re.I)


def _span(clip_seconds):
    low, high = (f"{s:g}" for s in clip_seconds)
    return low if low == high else f"{low}–{high}"


def visual_plan(db, settings, request, batches, sounds, video, footage, size, **options):
    reviewed = []
    last_error = None
    for group in islice(batches, MAX_SEARCH_BATCHES):
        reviewed.extend(a.id for a in group)
        try:
            plan = ask_planner(db, settings, request, group, sounds, video, footage, size, **options)
            return fit_plan(plan, group, sounds, video, footage, portrait=size[1] > size[0],
                            clip_seconds=options.get("clip_seconds"))
        except NoMatchingMedia as exc:
            last_error = exc
    if last_error:
        raise NoMatchingMedia(f"Reviewed {len(reviewed)} eligible files. {last_error}", reviewed) from last_error
    raise NoMatchingMedia(no_real_media(request["platform"]))


def plan_real_idea(
    db, settings, *, idea, title, uploads, platforms, product, kind, rights, requested="", signals=None, allowed=None,
    revision=None, replanning=False,
):
    """The real project plan for an idea: which company photos and videos to use, and the edit.

    The photos and videos added with the idea are the media; without any, the library is searched for what
    the idea describes. Returns the format, length, edit, matches and notes for the plan page, or raises
    ValueError saying what is missing. `replanning` marks `uploads` as the media ticked on the plan page,
    planned again; `revision` then holds the admin's change request and the edit it changes.
    """
    from social.assets.media_search import VISUAL_INSPECTION, search, video_gaps
    from social.config import REAL_MEDIA_ONLY, profiles

    signals = signals or {}
    public = rights != "not_public"
    drive_only = bool(set(platforms) & REAL_MEDIA_ONLY)
    notes = []
    if any(requires_ai_review(a) for a in uploads):
        raise ValueError(
            "A real project post uses only real photos, videos and audio. Upload AI-made media in the asset "
            "library and use an AI format for it."
        )

    def drive(asset):
        return not drive_only or bool((asset.tags or {}).get("google_drive_file_id"))

    pictures = [a for a in uploads if not a.media["mime"].startswith("audio/") and real_asset(a, public=public)]
    sounds = [a for a in uploads if real_sound(a, public=public) and drive(a)]
    if drive_only:
        notes.append("Pinterest is selected, so only media imported from Google Drive is used.")
        if pictures and not any(drive(a) for a in pictures):
            raise ValueError(
                "Pinterest only posts media imported from Google Drive, and the files you added weren't. Untick "
                "Pinterest, or plan the idea without them to search your Drive imports."
            )
        pictures = [a for a in pictures if drive(a)]
    if requested in {"photo", "video"}:
        want = requested
    elif signals.get("video") or _SEQUENCE.search(idea):
        want = "video"
    else:
        want = "photo" if signals.get("image") else "any"
    library = {"product": product, "public": public, "drive_only": drive_only, "allowed": allowed}
    if pictures:
        found = [(a, "Chosen on the plan page" if replanning else "Added with your idea") for a in pictures]
    else:
        found, problem = search(db, settings, idea, want=want, inspect_originals=True, **library)
        if not found:
            raise ValueError(
                f"No real photos or videos in the library show this idea. {problem} Upload some (new files are "
                "searched automatically), or choose Image or Video to make AI inspiration instead."
            )
    videos = [a for a, _ in found if a.media["mime"].startswith("video/")]
    photos = [a for a, _ in found if a.media["mime"].startswith("image/")]
    photo_ok = bool(photos) and all(profiles(settings)[p].image_formats for p in platforms)
    ranked = [a for a, why in found if why != VISUAL_INSPECTION] or [found[0][0]]
    chosen = want if want != "any" else "video" if any(a.media["mime"].startswith("video/") for a in ranked) else "photo"
    if chosen == "photo" and not photo_ok:
        chosen = "video"
        notes.append("A platform you chose takes only video, so the photos become a video.")
    video = chosen == "video"
    if video and not videos:
        notes.append(_no_footage(db, pictures, library, video_gaps))
    # A revision keeps the clips as the admin left them unless the request itself gives clip lengths.
    clips = (clip_lengths(revision.get("request", "")) if revision else signals.get("clip_seconds")) if video else None
    # An idea asking for clips or footage gets clips only when the search found videos; files added with
    # the idea are all used.
    footage_only = video and bool(videos) and not pictures and bool(_FOOTAGE.search(idea))
    if video:
        longest = min(profiles(settings)[p].max_duration for p in platforms)
        duration = int(max(END_CARD_SECONDS + 2, min(signals.get("seconds") or DEFAULT_SECONDS, longest)))
        if clips:
            notes.append(f"Each clip lasts {_span(clips)} seconds, as written in your idea.")
    else:
        duration = 5
    batches = candidate_batches([] if footage_only else photos, videos, video)
    sounds = sounds if video else []
    footage = duration - END_CARD_SECONDS if video else 0
    request = (revision or {}).get("request", "")
    shapes = (requested_shapes(idea) | requested_shapes(request)) if video else {}
    # The edit is planned for the shared render's shape: a change request can ask for one; otherwise the idea's,
    # or the platform's. A destination asking for the other shape gets its own copy of the edit.
    owner = render_platform(platforms, profiles(settings), video=video, shapes=shapes)
    profile = profiles(settings)[owner]
    shape = (requested_shape(request, owner) or requested_shape(idea, owner)) if video else ""
    size = video_size(profile, shape) if video else (profile.image_width, profile.image_height)
    if note := shape_note(shapes, platforms):
        notes.append(note)
    if settings.ai_mode == "live":
        request = {"prompt": idea, "campaign": title, "product": product, "kind": kind, "platform": platforms[0]}
        plan = visual_plan(
            db, settings, request, islice(batches, 1) if revision else batches, sounds, video, footage, size,
            clip_seconds=clips, footage_only=footage_only, revision=revision,
        )
        planner = settings.openai_vision_model
    else:
        candidates = next(batches, [])
        plan = fixture_revision(revision, candidates, [], video, footage) if revision else fixture_plan(
            candidates, sounds, video, footage, clip_seconds=clips
        )
        plan = fit_plan(plan, candidates, sounds, video, footage, portrait=size[1] > size[0], clip_seconds=clips)
        planner = "fixture/" + VERSION
    if video:
        used = sum(on_screen(i) for i in plan.items)
        if used < footage - 1:
            duration = max(END_CARD_SECONDS + 2, math.ceil(used) + END_CARD_SECONDS)
            notes.append(f"The matching footage fills {math.ceil(used)} seconds, so the video is {duration} seconds long.")
        notes += movement_notes(plan, clips)
    if plan.changes:
        notes.insert(0, "What the editor changed: " + plan.changes)
    if not pictures:
        inspected = {item.asset_id for item in plan.items}
        found = [(a, "Chosen by the visual editor" if why == VISUAL_INSPECTION else why) for a, why in found
                 if why != VISUAL_INSPECTION or a.id in inspected]
        notes.append(f"Found {len(found)} matching file{'s' if len(found) != 1 else ''} in the library.")
    return {
        "real_format": chosen,
        "duration": duration,
        "edit": plan.model_dump() | {"planner": planner, "version": VERSION},
        "matches": [{"asset_id": a.id, "why": why} for a, why in found],
        "sounds": [a.id for a in sounds] if video else [],
        "notes": notes,
        "planner": planner,
    }


def movement_notes(plan, clip_seconds=None):
    """What the plan page says about clips fitted to whole movements."""
    notes = []
    sped = [(n, i.speed) for n, i in enumerate(plan.items, 1) if i.speed > 1]
    if sped:
        clips = ", ".join(f"clip {n} at {speed:g}×" for n, speed in sped)
        notes.append(f"Sped up so each movement shows from start to finish: {clips}.")
    if clip_seconds and any(on_screen(i) > clip_seconds[1] + 0.05 for i in plan.items):
        notes.append(f"Clips that show a movement keep all of it, so some run longer than {_span(clip_seconds)} seconds.")
    return notes


def room_for(settings, idea, platforms, current):
    """The length of a video that more media is added to: at least `current`, and the idea's length (or
    the default) when that is longer, within the platforms' limits. The edit can end sooner."""
    from social.config import profiles
    from social.studio.planning.idea_signals import read_signals

    longest = min(profiles(settings)[p].max_duration for p in platforms)
    return int(min(longest, max(current, read_signals(idea)["seconds"] or DEFAULT_SECONDS)))


def _no_footage(db, pictures, library, video_gaps):
    """Why a video plan shows only photos, and what would add footage."""
    if pictures:
        return (
            "You added only photos, so the video shows them as stills with a slow push-in. Add videos, or "
            "choose more under Add media from the library."
        )
    usable, reasons = video_gaps(db, **library)
    if usable == 1:
        why = "The one video this post can use doesn't match the idea"
    elif usable:
        why = f"None of the {usable} videos this post can use match the idea"
    else:
        why = "The asset library has no videos this post can use"
    detail = f" ({'; '.join(reasons)})" if reasons else ""
    return (
        f"{why}{detail}, so the video shows the matching photos as stills with a slow push-in. To use footage, "
        "tick videos under Add media from the library, or upload them."
    )


def plan_edit(db, settings, job):
    """Choose the media and edit values for a real-project post, saved before anything is rendered."""
    from social.assets.provenance import real_drive_media_error
    from social.config import REAL_MEDIA_ONLY, profiles

    brief = job.brief
    platform = media_platform(job)
    profile = profiles(settings)[platform]
    video = brief["real_format"] == "video"
    assets = load_assets(db, brief["reference_ids"])
    sounds = load_assets(db, brief["audio_reference_ids"]) if video else []
    fixed = brief.get("prepared_edit") or brief.get("revision")
    if any(a is None for a in sounds) or (fixed and (not assets or any(a is None for a in assets))):
        raise ValueError("Media chosen for this real project post is missing from the asset library")
    footage = brief["duration"] - END_CARD_SECONDS if video else 0
    size = video_size(profile, brief_shape(brief, platform)) if video else (profile.image_width, profile.image_height)
    prepared = brief.get("prepared_edit") or {}
    revision = brief.get("revision") or {}
    # A revision keeps the clips as the admin reviewed them unless the request itself gives clip lengths.
    clips = clip_lengths(revision.get("request", "") if revision else brief["prompt"]) if video else None
    batches = iter([assets]) if fixed else job_batches(db, settings, job, assets, video)
    if prepared:
        # Planned on the idea's plan page and kept by the admin, trims included; checked against the media
        # again below, without the idea's clip lengths, so the admin's own trims stay.
        plan = RealEditPlan.model_validate({k: v for k, v in prepared.items() if k in RealEditPlan.model_fields})
        planner, clips = prepared.get("planner", ""), None
    elif brief["execution_mode"] == "fixture":
        assets = next(batches, [])
        if not assets:
            raise NoMatchingMedia(no_real_media(job.platform))
        plan = fixture_revision(revision, assets, sounds, video, footage) if revision else fixture_plan(
            assets, sounds, video, footage, clip_seconds=clips
        )
        planner = "fixture/" + VERSION
    else:
        request = {k: brief[k] for k in ("prompt", "campaign", "product", "kind")} | {"platform": job.platform}
        if brief.get("trend_direction"):
            request["prompt"] += "\nFor this batch: " + brief["trend_direction"]
        plan = visual_plan(
            db, settings, request, batches, sounds, video, footage, size, clip_seconds=clips, revision=revision
        )
        planner = settings.openai_vision_model
    if prepared or brief["execution_mode"] == "fixture":
        plan = fit_plan(
            plan, assets, sounds, video, footage, portrait=size[1] > size[0], clip_seconds=clips, whole=not prepared
        )
    selected = list(dict.fromkeys(i.asset_id for i in plan.items))
    originals = list(dict.fromkeys(selected + [cue.asset_id for cue in plan.audio]))
    if REAL_MEDIA_ONLY.intersection(brief.get("media_destinations", [platform])) and (error := real_drive_media_error(db, load_assets(db, originals))):
        raise ValueError(error)
    job.brief = job.brief | {
        "reference_ids": brief["reference_ids"] if set(selected) <= set(brief["reference_ids"]) else selected,
        "real_edit": plan.model_dump() | {"planner": planner, "version": VERSION, "planned_at": now().isoformat()}
    }
    # Saved, so a resumed job renders this edit instead of planning another.
    job.source_asset_ids = originals
    db.commit()
    return plan


def clip_lengths(text):
    """[shortest, longest] seconds per clip when the text gives them, or None."""
    from social.studio.planning.idea_signals import read_signals

    return read_signals(text).get("clip_seconds") if text else None


def fixture_revision(revision, assets, sounds, video, footage):
    """Offline revision: the previous edit, with any newly added media appended."""
    previous = RealEditPlan.model_validate(
        {k: v for k, v in (revision.get("previous_edit") or {}).items() if k in RealEditPlan.model_fields}
        | {"changes": "Offline fixture revision: the previous edit is kept."}
    )
    used = {i.asset_id for i in previous.items}
    added = [a for a in assets if a.id not in used]
    if added:
        extra = fixture_plan(added, [], video, footage)
        previous.items += extra.items
    return previous


def fixture_plan(assets, sounds, video, footage, *, clip_seconds=None):
    """A fixed edit for offline runs: the first photo, or the first clips shared equally (or, with clip
    lengths, clips of the longest length taken in turn from the media until the footage is filled)."""
    if not video:
        return RealEditPlan(layout="single", items=[EditItem(asset_id=assets[0].id)], story="Offline fixture edit")
    if clip_seconds:
        items, offsets, total = [], {}, 0.0
        for _ in range(MAX_ITEMS):
            for asset in assets:
                room = footage - total
                if room < MIN_SECONDS or len(items) >= MAX_ITEMS:
                    break
                photo = asset.media["mime"].startswith("image/")
                start = offsets.get(asset.id, 0.0)
                length = MAX_STILL_SECONDS if photo else float(asset.media.get("duration") or 0)
                if photo and start:
                    continue
                end = min(start + clip_seconds[1], length, start + room)
                if end - start < max(MIN_SECONDS, min(clip_seconds[0], room)):
                    continue
                items.append(EditItem(asset_id=asset.id, start=start, end=end))
                offsets[asset.id], total = end, total + end - start
        if items:
            return RealEditPlan(layout="sequence", items=items, story="Offline fixture edit")
    chosen = assets[:3]
    share = footage / len(chosen)
    items = [
        EditItem(
            asset_id=a.id,
            end=min(share, MAX_STILL_SECONDS if a.media["mime"].startswith("image/") else a.media.get("duration", 0)),
        )
        for a in chosen
    ]
    audio = [AudioCue(asset_id=s.id, duration=s.media.get("duration", 0)) for s in sounds[:1]]
    return RealEditPlan(layout="sequence", items=items, audio=audio, story="Offline fixture edit")


def fit_plan(plan, assets, sounds, video, footage, *, portrait=True, clip_seconds=None, whole=True):
    """Keep what the media allows: known IDs, the layout's photo count, clips inside their source and length,
    and, when the idea gives one, each clip's [shortest, longest] length.

    With `whole`, a clip that cuts into one of the plan's movements is widened to show all of it, past the
    clip length when it must, and sped up when the footage left can't hold it (see motion.fit_clip). The
    admin's own trims are kept as they are (whole=False)."""
    by_id = {a.id: a for a in assets}
    items = [i for i in plan.items if i.asset_id in by_id]
    if not video:
        unique = {}
        for item in items:
            if by_id[item.asset_id].media["mime"].startswith("image/"):
                unique.setdefault(item.asset_id, item)
        photos = list(unique.values())
        if not photos:
            raise NoMatchingMedia(_nothing(plan))
        layout = plan.layout if plan.layout in LAYOUTS else "single"
        if LAYOUTS[layout] > len(photos):
            layout = {1: "single", 2: "pair_stacked" if portrait else "pair_side", 3: "feature_three"}[len(photos)]
        chosen = [p.model_copy(update={"start": 0.0, "end": 0.0, "framing": "fill"}) for p in photos[: LAYOUTS[layout]]]
        return RealEditPlan(
            layout=layout, items=chosen, keep_clip_sound=False, story=plan.story[:600], changes=plan.changes[:400]
        )
    shortest = max(MIN_SECONDS, clip_seconds[0]) if clip_seconds else MIN_SECONDS
    longest = max(shortest, clip_seconds[1]) if clip_seconds else None
    footages = {a.id: a for a in assets if a.media["mime"].startswith("video/")}
    seen = [m for m in plan.movements if m.asset_id in footages and m.end > m.start][:30]
    movements = {
        a.id: placed_movements(
            [(m.start, m.end) for m in seen if m.asset_id == a.id], float(a.media.get("duration") or 0),
            a.media.get("motion"),
        )
        for a in footages.values()
    } if whole else {}
    still = min(MAX_STILL_SECONDS, longest or MAX_STILL_SECONDS)

    def window(item, asset):
        """The clip's video length, start, end and speed, before the footage left is known."""
        length, speed = float(asset.media.get("duration") or 0), item.speed
        start = min(item.start, max(0.0, length - shortest * speed))
        end = max(item.end, start + shortest * speed)
        if longest:
            end = min(end, start + longest * speed)
        return length, start, min(end, length), speed

    # Clips widened to whole movements share the footage: all of them play equally faster when together
    # they run too long, so a wall closing later in the plan isn't left out for one opening earlier.
    together, fixed, reaching, planned = 1.0, 0.0, {}, {}
    for index, item in enumerate(items[:MAX_ITEMS]):
        asset = by_id[item.asset_id]
        if asset.media["mime"].startswith("image/"):
            fixed += min(max(item.end - item.start, min(shortest, still)), still)
            continue
        length, start, end, speed = window(item, asset)
        moves, earlier = movements.get(asset.id, []), planned.setdefault(asset.id, [])
        start, end = whole_movements(start, end, length, moves)
        if _clash(start, end, earlier):
            continue  # Shown by an earlier clip, so it is left out below.
        earlier.append((start, end))
        if any(start < b and a < end for a, b in moves):
            reaching[index] = end - start
        else:
            fixed += (end - start) / speed
    if reaching and fixed + sum(reaching.values()) > footage and footage - fixed >= MIN_SECONDS:
        together = min(MAX_SPEED, faster(sum(reaching.values()), footage - fixed))
    fitted, total, shown = [], 0.0, {}
    for index, item in enumerate(items[:MAX_ITEMS]):
        room = round(footage - total, 2)
        if room < MIN_SECONDS:
            break
        asset = by_id[item.asset_id]
        speed = 1.0
        if asset.media["mime"].startswith("image/"):
            start, end = 0.0, min(max(item.end - item.start, min(shortest, still)), still, room)
        else:
            length, start, end, speed = window(item, asset)
            if index in reaching:
                speed = max(speed, together)
            moves, earlier = movements.get(asset.id, []), shown.setdefault(asset.id, [])
            start, end, speed = fit_clip(start, end, length, moves, room, speed)
            if clash := _clash(start, end, earlier):
                # Widened into a clip already shown: carry on after it, or stop before it.
                start, end = (clash[1], max(end, clash[1])) if start >= clash[0] else (start, clash[0])
                start, end, speed = fit_clip(start, end, length, moves, room, speed)
                if _clash(start, end, earlier):
                    continue
        seconds = round((end - start) / speed, 2)
        if seconds < MIN_SECONDS - 0.01:
            continue
        fitted.append(item.model_copy(update={"start": round(start, 2), "end": round(end, 2), "speed": speed}))
        shown.get(asset.id, []).append((start, end))
        total += seconds
    if not fitted:
        raise NoMatchingMedia(_nothing(plan, video=True))
    by_sound = {s.id: s for s in sounds}
    cues = []
    for cue in plan.audio[:3]:
        sound = by_sound.get(cue.asset_id)
        if not sound:
            continue
        length = float(sound.media.get("duration") or 0)
        start = min(max(cue.start, 0.0), length)
        at = min(max(cue.at, 0.0), total)
        duration = min(cue.duration if cue.duration > 0 else length, length - start, total - at)
        if duration >= 0.5:
            cues.append(AudioCue(asset_id=sound.id, start=round(start, 2), at=round(at, 2), duration=round(duration, 2)))
    return RealEditPlan(
        layout="sequence", items=fitted, audio=cues, movements=seen, keep_clip_sound=plan.keep_clip_sound,
        story=plan.story[:600], changes=plan.changes[:400],
    )


def _clash(start, end, spans):
    """The first span of the same video this clip shows again, if any."""
    return next(((a, b) for a, b in spans if start < b - 0.3 and a + 0.3 < end), None)


def _nothing(plan, *, video=False):
    reason = plan.problem.strip()[:400]
    if reason:
        return "No real media fits this post: " + reason
    if video:
        return "The chosen footage is too short for a video. Add longer clips, or let the campaign make a photo post."
    return "No real photo fits this post. Add photos of completed projects to the asset library."


def _candidate_preview(settings, asset):
    data = _read(settings, asset)
    photo = asset.media["mime"].startswith("image/")
    times = [] if photo else sample_times(float(asset.media.get("duration") or 0))
    if photo:
        picture = _open(data)
        width, height = picture.size
        pictures = [_reduce(picture, 768)]
    else:
        pictures = video_frames(data, times)
        width, height = asset.media.get("width"), asset.media.get("height")
    if not pictures:
        raise NoMatchingMedia("No frames could be read from this candidate.")
    # Saved on the asset, so the edit can be fitted to whole movements (fit_plan) without reading it again.
    motion = None if photo else asset_motion(asset, lambda: data)
    record = {
        "asset_id": asset.id,
        "name": asset.original_name,
        "drive": drive_search_text(asset),
        "kind": "photo" if photo else "video",
        "width": width,
        "height": height,
        "duration": None if photo else asset.media.get("duration"),
        "has_sound": bool(asset.media.get("audio_codecs")),
        "frame_times": times,
        "moving": None if photo else [
            {"from": r["from"], "to": r["to"], "share": r["share"]} for r in (motion or {}).get("moving", [])[:20]
        ],
        "summary": (asset.media.get("visual_summary") or {}).get("summary", ""),
    }
    return [{"type": "input_text", "text": json.dumps(record)}, *(_picture(p) for p in pictures)]


def ask_planner(
    db, settings, request, assets, sounds, video, footage, size, *, clip_seconds=None, footage_only=False, revision=None
):
    """The vision model's edit. `request` has the idea (prompt), campaign, product, kind and platform.

    `clip_seconds` is each clip's [shortest, longest] length; `footage_only` leaves photos out; `revision`
    holds an admin's change request and the previous edit it changes.
    """
    from social.audio_review import observe_audio
    from social.providers import OpenAI, Providers

    bites = []
    for sound in sounds:
        # Machine listening, cached on the file and reused by the post's audio review.
        heard = observe_audio(db, settings, sound, Providers(settings))
        tracks = heard["tracks"]
        bites.append({
            "asset_id": sound.id,
            "name": sound.original_name,
            "duration": sound.media.get("duration"),
            "summary": " ".join(t["observation"]["summary"] for t in tracks),
            "transcript": [s["text"] for t in tracks for s in t["observation"]["segments"]][:20],
        })
    db.commit()
    # A revision keeps the media the admin saw, so recently shown files aren't avoided.
    uses = {} if revision else recent_uses(db)
    context = {
        "post": "video" if video else "photo",
        "platform": request["platform"],
        "output_size": list(size),
        "footage_seconds": footage if video else None,
        "admin_idea": request["prompt"],
        "campaign": request["campaign"],
        "product": request["product"],
        "content_kind": request["kind"],
        "recently_shown": [a.id for a in assets if a.id in uses],
        "audio_bites": bites,
        "clip_seconds": clip_seconds,
        "footage_only": footage_only,
    }
    if revision:
        context["change_request"] = revision.get("request", "")
        context["previous_edit"] = {
            k: v for k, v in (revision.get("previous_edit") or {}).items() if k in RealEditPlan.model_fields
        }
    content = [{"type": "input_text", "text": PLANNER_INSTRUCTIONS + " Input: " + json.dumps(context)}]
    shown = set()
    for asset in assets:
        try:
            content.extend(_candidate_preview(settings, asset))
            shown.add(asset.id)
        except (FileNotFoundError, Image.UnidentifiedImageError, av.InvalidDataError, NoMatchingMedia):
            if revision:
                raise
    if not shown:
        raise NoMatchingMedia("The candidate media files could not be read.")
    with httpx.Client(timeout=settings.ai_timeout_seconds) as client:
        result = OpenAI(settings, client).call(
            "responses",
            {
                "model": settings.openai_vision_model,
                "store": False,
                "input": [{"role": "user", "content": content}],
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "real_media_edit",
                        "strict": True,
                        "schema": strict_schema(RealEditPlan.model_json_schema()),
                    }
                },
                "max_output_tokens": 3000,
            },
        )
    if result.get("status") != "completed":
        raise ValueError("The edit planner didn't finish. Resume the job to plan the edit again.")
    plan = RealEditPlan.model_validate(response_json(result))
    plan.items = [item for item in plan.items if item.asset_id in shown]
    return plan
