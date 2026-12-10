"""Fit library media to a destination, including the soundtrack and logo for video."""

import hashlib

from social.assets.rights import combined_rights
from social.config import platform_name, profiles
from social.models import Account, Asset
from social.storage import ingest, storage
from social.studio.planning.idea_signals import END_CARD_SECONDS

from ..generation.video_rules import (
    NO_LOGO,
    ambient_tag,
    ambient_track,
    default_logo,
    fit_track,
    has_sound,
    music_tracks,
    next_ambient_style,
    seed_for,
    track_tag,
)
from ..generation.video_shape import video_size
from .renditions import fitted_size, image_rendition, logo_card, video_rendition, video_sequence


def fitted_copy(
    settings,
    asset,
    profile,
    platform,
    *,
    duration=None,
    soundtrack=None,
    logo=None,
    card_seconds=0,
    ambient="",
    replace_sound=False,
    seed=0,
    shape="",
):
    """Bytes, file extension and sound tags of a platform copy of real media, keeping its own shape.

    A video takes the `shape` the idea asks for instead (see social/studio/generation/video_shape.py), shown whole over a
    blurred copy of itself when it has another shape. Media too small for the platform is padded to the
    platform's size instead. A video ends on the
    logo card when one is given. It keeps its own sound unless a soundtrack is given. The `ambient`
    music (see real_ambient) replaces it when `replace_sound` is set or the video is silent.
    """
    data = storage(settings).read(asset.storage_key)
    if hashlib.sha256(data).hexdigest() != asset.checksum:
        raise ValueError(f"{asset.original_name} changed in storage; upload it again")
    media = asset.media
    if media["mime"].startswith("image/"):
        size = fitted_size(
            media["width"], media["height"], profile.image_width, profile.image_height,
            profile.image_min_ratio, profile.image_max_ratio,
        )
        if size[0] < profile.min_width or size[1] < profile.min_height:
            size = (profile.image_width, profile.image_height)
        return image_rendition(data, *size, source=asset.source, generator=asset.generator), "jpg", {}
    size = fitted_size(
        media["width"], media["height"], profile.video_width, profile.video_height,
        profile.video_min_ratio, profile.video_max_ratio,
    )
    # Facebook Reels need at least 540x960 in either orientation.
    small = size[0] < profile.min_width or size[1] < profile.min_height or (
        platform == "facebook" and (min(size) < 540 or max(size) < 960)
    )
    if small:
        size = (profile.video_width, profile.video_height)
    if shape:
        size = video_size(profile, shape)
    # The requested length includes the logo card; the footage never runs past the video's own end.
    card = card_seconds if logo else 0
    total = min(duration or media.get("duration", 0) + card, profile.max_duration)
    footage = min(total - card, media.get("duration", 0))
    sound_tags = {"video_sound": "upload" if soundtrack is not None else "own"}
    if soundtrack is None and ambient and (replace_sound or not has_sound(data)):
        soundtrack, sound_tags = ambient_sound(settings, ambient, footage + card, seed)
    if logo is None:
        return video_rendition(data, *size, footage, soundtrack), "mp4", sound_tags
    logo_data = storage(settings).read(logo.storage_key)
    if hashlib.sha256(logo_data).hexdigest() != logo.checksum:
        raise ValueError("Logo integrity failed before creating the end card")
    ending = logo_card(logo_data, *size, card)
    return video_sequence([(data, 0, footage), (ending, 0, card)], *size, soundtrack), "mp4", sound_tags


def real_ambient(db, *, live=False, public=True, track_id="", style=""):
    """Ambient music for a real video: a library track (the chosen one if still usable, otherwise the
    least recently used), or the app's own music in `style` when the library has none."""
    tracks = music_tracks(db, live=live, public=public)
    track = next((t for t in tracks if t.id == track_id), None) or (tracks[0] if tracks else None)
    return {"track": track, "style": style or next_ambient_style(db)}


def ambient_sound(settings, ambient, seconds, seed=0):
    """Soundtrack bytes and copy tags for the ambient music a real video gets."""
    track = ambient.get("track")
    if track:
        data = storage(settings).read(track.storage_key)
        if hashlib.sha256(data).hexdigest() != track.checksum:
            raise ValueError(f"{track.original_name} changed in storage; upload it again")
        return fit_track(data, seconds), {"video_sound": "ambient", "ambient_music": track_tag(track, seconds)}
    style = ambient["style"]
    return ambient_track(style, seconds, seed), {
        "video_sound": "ambient",
        "ambient_music": ambient_tag(style, seconds),
    }


def music_asset(db, sound_tags):
    """The library track a copy's ambient music came from, if any."""
    track_id = (sound_tags.get("ambient_music") or {}).get("asset_id")
    return db.get(Asset, track_id) if track_id else None


def platform_copy(db, settings, asset, platform):
    """Use real media as it is when the platform accepts it, otherwise a resized copy linked to it.

    A video always gets sound and the logo ending as well (see finish_video).
    """
    from social.config import platform_profile
    from social.publishing.gate import media_errors

    if asset.media["mime"].startswith("video/"):
        return finish_video(db, settings, asset, platform)
    profile = platform_profile(settings, platform)
    if not media_errors([asset], profile, platform):
        return asset
    data, extension, _ = fitted_copy(settings, asset, profile, platform)
    copy = ingest(
        db,
        settings,
        data,
        f"{platform}-{asset.id}.{extension}",
        source=asset.source,
        generator=asset.generator,
        prompt=asset.prompt,
        rights=asset.rights,
        owner=asset.owner,
        rights_expire_at=asset.rights_expire_at,
        customer_permission=asset.customer_permission,
        permission_reference=asset.permission_reference,
        demo_only=asset.demo_only,
        tags=asset.tags
        | {"source_asset_ids": [asset.id], "rendition": {"platform": platform, "original_asset_id": asset.id}},
    )
    errors = media_errors([copy], profile, platform)
    if errors:
        raise ValueError(f"{asset.original_name} can't be fitted for {platform_name(platform)}: " + ", ".join(errors))
    return copy


def finish_video(db, settings, asset, platform):
    """A video that follows the house rules: it has sound and ends with a cut to the Tudelu logo.

    Returns the video itself when it already does and fits the platform, otherwise a copy linked to
    it. The copy keeps the video's shape and its own sound; a silent video gets the app's ambient
    music. Nothing is sent to Runway, so real media stays real. Images are returned unchanged.
    """
    from social.publishing.gate import media_errors

    from ..generation.video_rules import video_rule_errors
    from ..planning.idea_plan import _platform_names

    if not asset.media["mime"].startswith("video/"):
        return asset
    profile = profiles(settings)[platform]
    if not video_rule_errors([asset]) and not media_errors([asset], profile, platform):
        return asset
    name = _platform_names([platform])
    ended = bool((asset.tags or {}).get("end_card"))
    logo = None if ended else default_logo(db, live=settings.wants_live(platform, db.get(Account, platform)))
    if not ended and not logo:
        raise ValueError(NO_LOGO)
    card = 0 if ended else END_CARD_SECONDS
    length = asset.media.get("duration", 0)
    if length + card > profile.max_duration + 0.1:
        limit = (
            f"With the {card}-second logo ending, videos for {name} can be at most "
            f"{profile.max_duration - card:g} seconds."
            if card
            else f"Videos for {name} can be at most {profile.max_duration:g} seconds."
        )
        raise ValueError(
            f"{asset.original_name} is {length:.0f} seconds long. {limit} Trim it, import it again and "
            "create the post from the shorter video."
        )
    live = settings.wants_live(platform, db.get(Account, platform))
    data, extension, sound_tags = fitted_copy(
        settings,
        asset,
        profile,
        platform,
        logo=logo,
        card_seconds=card,
        ambient=real_ambient(db, live=live, public=asset.rights != "not_public"),
        seed=seed_for(asset.id, platform),
    )
    music = music_asset(db, sound_tags)
    tags = (asset.tags or {}) | {
        "source_asset_ids": [asset.id] + [a.id for a in (logo, music) if a],
        "rendition": {"platform": platform, "original_asset_id": asset.id},
        **sound_tags,
    }
    if logo:
        tags["end_card"] = {
            "asset_id": logo.id,
            "checksum": logo.checksum,
            "seconds": card,
            "note": "The final seconds show Tudelu's official logo, supplied as company media and added by the app.",
        }
    used = [a for a in (asset, logo, music) if a]
    copy = ingest(
        db,
        settings,
        data,
        f"{platform}-{asset.id}.{extension}",
        source=asset.source,
        generator=asset.generator,
        prompt=asset.prompt,
        rights=combined_rights(asset.rights, used[1:]) if used[1:] else asset.rights,
        owner=asset.owner,
        rights_expire_at=min([a.rights_expire_at for a in used if a.rights_expire_at], default=None),
        customer_permission=asset.customer_permission,
        permission_reference=asset.permission_reference,
        demo_only=any(a.demo_only for a in used),
        tags=tags,
    )
    errors = media_errors([copy], profile, platform)
    if errors:
        raise ValueError(f"{asset.original_name} can't be fitted for {name}: " + ", ".join(errors))
    return copy
