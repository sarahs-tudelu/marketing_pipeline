"""Keep AI creation records, review and disclosure consistent."""


def is_tulia_episode(asset):
    tags = asset.tags or {}
    return (
        tags.get("series") == "tulia-mini" and tags.get("series_edition") in ("Posts", "Widescreen")
        and (asset.media or {}).get("mime", "").startswith("video/")
    )


def is_screen_recording(asset):
    """Capture describes the scene. It never changes the underlying AI declaration."""
    tags = asset.tags or {}
    return (
        asset.source in {"company", "ai_edited"}
        and (asset.media or {}).get("mime", "").startswith("video/")
        and (tags.get("capture_type") == "screen_recording" or is_tulia_episode(asset))
    )


def media_kind(assets, ai):
    if len(assets) == 1 and is_screen_recording(assets[0]):
        return "screen_recording"
    return "ai_inspiration" if ai else "real_media"


def fact_products(product, assets):
    products = {product, "company"}
    if len(assets) == 1 and (is_screen_recording(assets[0]) or is_tulia_episode(assets[0])):
        products.add("design_studio")
    return products


def requires_ai_review(asset):
    # The generator/prompt fields describe AI creation, not camera/encoder metadata.
    # Legacy uploads could retain these fields while incorrectly selecting company.
    return bool(
        asset.source != "company"
        or (asset.generator or "").strip()
        or (asset.prompt or "").strip()
        or (asset.tags or {}).get("asset_type") == "ai_concept"
        or (asset.media or {}).get("embedded_provenance", {}).get("ai_declared", False)
    )


def source_error(source, generator, prompt, tags):
    if source not in {"company", "ai_generated", "ai_edited"}:
        return "Invalid asset source"
    if source == "company" and (generator or prompt or tags.get("asset_type") == "ai_concept"):
        return "AI creation details require Source: AI-generated or AI-edited. Choose the matching source."
    if source != "company" and (not generator or not prompt):
        return "AI assets require generator/model and prompt provenance"
    return ""


def asset_source_error(asset):
    from .image_provenance import TYPES

    embedded = (asset.media or {}).get("embedded_provenance", {})
    if embedded.get("ai_declared"):
        if asset.source == "company":
            return "Embedded IPTC metadata declares AI media; correct its Source and creation record"
        if embedded.get("digital_source_type") != TYPES.get(asset.source):
            return "Embedded IPTC declaration conflicts with the selected AI source. Verify the creation record."
    return source_error(
        asset.source, (asset.generator or "").strip(), (asset.prompt or "").strip(), asset.tags or {}
    )


def asset_type(asset):
    # Source alone establishes an AI concept, but never establishes a verified
    # installation or product family. Preserve explicit classifications.
    return (asset.tags or {}).get("asset_type") or (
        "ai_concept" if asset.source in {"ai_generated", "ai_edited"} else None
    )


def real_drive_media_error(db, assets):
    """Why media can't go to a real-media-only platform such as Pinterest, or "" when it can.

    Every asset and everything it was made from must be real (no AI generation or editing), and the
    originals must have been imported from Google Drive. Resized platform copies count as the original,
    and the logo and ambient music a video gets are company assets, not Drive media.
    """
    from .asset_edit import ancestry

    sources, missing = ancestry(db, assets)
    if missing:
        return "Media this post was made from is missing from the asset library."
    if any(requires_ai_review(a) for a in sources):
        return "Pinterest only posts real photos and videos, and this media was made or edited with AI."
    # The logo and library ambient music are company assets added to the video, not Drive media.
    added = {
        ((a.tags or {}).get(key) or {}).get("asset_id") for a in sources for key in ("end_card", "ambient_music")
    }
    originals = [a for a in sources if "rendition" not in (a.tags or {}) and a.id not in added]
    if not originals or not all((a.tags or {}).get("google_drive_file_id") for a in originals):
        return (
            "Pinterest only posts photos and videos imported from Google Drive. Import them through "
            "Asset library → Automatic Google Drive imports, then create the post from them."
        )
    return ""
