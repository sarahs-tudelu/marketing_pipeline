"""Read file-level XMP in MP4 and prepare a separate, metadata-only delivery copy."""

import hashlib
import struct

from botocore.exceptions import BotoCoreError, ClientError

from .image_provenance import TYPES, declaration_xmp, inspect_xmp

# Adobe XMP Specification Part 3, MPEG-4. Only top-level UUID boxes describe the whole file.
XMP_UUID = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")
C2PA_UUID = bytes.fromhex("d8fec3d61b0e483c92975828877ec481")


def mp4_metadata(data):
    offset = 0
    packet = None
    signed = False
    boxes = set()
    terminal_box = None
    while offset < len(data):
        if len(data) - offset < 8:
            raise ValueError("Truncated MP4 box header")
        size, kind = struct.unpack_from(">I4s", data, offset)
        header = 8
        if size == 1:
            if len(data) - offset < 16:
                raise ValueError("Truncated extended MP4 box header")
            size = struct.unpack_from(">Q", data, offset + 8)[0]
            header = 16
        elif size == 0:
            size = len(data) - offset
            terminal_box = offset
        if size < header or size > len(data) - offset:
            raise ValueError("Invalid MP4 box length")
        start, end = offset + header, offset + size
        if kind == b"uuid":
            if end - start < 16:
                raise ValueError("Truncated MP4 UUID")
            identifier = data[start : start + 16]
            if identifier == XMP_UUID:
                if packet is not None or end - start - 16 > 256_000 or end == start + 16:
                    raise ValueError("Ambiguous, oversized or empty MP4 XMP")
                packet = data[start + 16 : end]
            elif identifier == C2PA_UUID:
                signed = True
        if kind in (b"ftyp", b"moov", b"mdat"):
            boxes.add(kind)
        offset = end
    if len(boxes) != 3:
        raise ValueError("Missing MP4 file, movie or media box")
    return packet, signed, terminal_box


def read_video_provenance(data):
    try:
        packet, signed, _ = mp4_metadata(data)
    except ValueError as exc:
        return inspect_xmp({}) | {"error": str(exc)}
    return inspect_xmp({"xmp": packet}) | {"c2pa_present": signed}


def declared_video(data, source, generator, checksum):
    """Return a marked copy only when an unmarked, intact MP4 can accept a new declaration."""
    packet, signed, terminal = mp4_metadata(data)
    if packet is not None or signed:
        return None  # Preserve existing declarations, ambiguous evidence and signed originals.
    xmp = declaration_xmp(source, generator, checksum)
    box = struct.pack(">I4s", 24 + len(xmp), b"uuid") + XMP_UUID + xmp
    if terminal is not None:
        # A final size-zero box owns the rest of the file. Close it before appending the UUID.
        length = len(data) - terminal
        if length > 0xFFFFFFFF:
            raise ValueError("The terminal MP4 box is too large for a metadata-only update")
        data = data[:terminal] + struct.pack(">I", length) + data[terminal + 4 :]
    return data + box


def matches_video_declaration(db, settings, original, copy):
    """Accept only the exact MP4 that Studio can reproduce from this published source."""
    from ..storage import storage

    rendition = copy.tags.get("rendition") or {}
    if (
        original.media.get("mime") != "video/mp4"
        or copy.media.get("mime") != "video/mp4"
        or original.source not in TYPES
        or (copy.source, copy.generator, copy.prompt) != (original.source, original.generator, original.prompt)
        or rendition.get("purpose") != "embedded_video_disclosure"
        or rendition.get("original_asset_id") != original.id
        or copy.tags.get("source_asset_ids") != [original.id]
    ):
        return False
    # Authorization runs several times per worker session. Only cache the expected immutable digest.
    expected = db.info.setdefault("video_declaration_digests", {})
    key = (original.checksum, original.source, original.generator)
    if key not in expected:
        store = storage(settings)
        try:
            data = store.read(original.storage_key)
        finally:
            if hasattr(store, "client"):
                store.client.close()
        if hashlib.sha256(data).hexdigest() != original.checksum:
            return False
        marked = declared_video(data, original.source, original.generator, original.checksum)
        if marked is None:
            return False
        expected[key] = hashlib.sha256(marked).hexdigest()
    return copy.checksum == expected[key]


def uses_video_declaration(post):
    from social.ads.promotions.console import SEARCH

    return post.platform == "linkedin" or (post.ad_only and post.platform in SEARCH | {"youtube", "reddit"})


def prepare_video_declarations(db, settings, post):
    """Bind review to a verifiable MP4 for destinations that rely on embedded disclosure."""
    from social.publishing.human_review import require_unpublished

    from ..models import Transition
    from ..storage import ingest, load_assets, storage
    from .provenance import asset_source_error

    if not uses_video_declaration(post):
        return False
    ids = list(post.asset_ids)
    for i, asset in enumerate(load_assets(db, ids)):
        if (
            asset is None
            or asset.media.get("mime") != "video/mp4"
            or asset.source not in TYPES
            or asset_source_error(asset)
        ):
            continue
        store = storage(settings)
        try:
            data = store.read(asset.storage_key)
        except (OSError, ValueError, BotoCoreError, ClientError):
            continue  # The ordinary checks record unavailable storage and withhold approval.
        finally:
            if hasattr(store, "client"):
                store.client.close()
        if hashlib.sha256(data).hexdigest() != asset.checksum:
            continue  # The gate reports the checksum failure against the original.
        try:
            marked = declared_video(data, asset.source, asset.generator, asset.checksum)
        except ValueError:
            continue  # An unreadable container stays available for the verifier to diagnose.
        if marked is None:
            continue
        require_unpublished(db, post)
        copy = ingest(
            db,
            settings,
            marked,
            asset.original_name,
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
            | {
                "source_asset_ids": [asset.id],
                "rendition": {
                    "platform": post.platform,
                    "original_asset_id": asset.id,
                    "purpose": "embedded_video_disclosure",
                },
            },
        )
        evidence = copy.media["embedded_provenance"]
        if (
            evidence["digital_source_type"] != TYPES[asset.source]
            or evidence["derived_from"] != "urn:sha256:" + asset.checksum
        ):
            raise ValueError("The delivery copy does not contain the recorded video source declaration.")
        # The MP4 box change preserves every encoded sample. Retain the original visual observation
        # with its source checksum so the caption reviewer still has the evidence the writer used.
        summary = asset.media.get("visual_summary") or {}
        if summary.get("asset_checksum") == asset.checksum:
            copy.media = copy.media | {
                "visual_summary": summary
                | {
                    "asset_checksum": copy.checksum,
                    "source_asset_checksum": asset.checksum,
                }
            }
        ids[i] = copy.id
        db.add(
            Transition(
                post_id=post.id,
                from_status=post.status,
                to_status=post.status,
                actor="pipeline",
                reason=f"Prepared MP4 disclosure for review. Original {asset.id}, delivery copy {copy.id}.",
            )
        )
    if ids == post.asset_ids:
        return False
    post.asset_ids = ids
    post.approved_digest = post.human_approved_digest = ""
    return True
