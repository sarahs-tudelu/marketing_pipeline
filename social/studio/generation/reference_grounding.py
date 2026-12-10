"""Choose real visual inputs before generation, with immutable per-scene evidence."""

import hashlib
import io
import json
import re
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import yaml
from PIL import Image
from sqlalchemy import select

from social.assets.library import drive_search_text
from social.assets.provenance import requires_ai_review
from social.db import now
from social.facts import Facts
from social.models import Asset, FactSheet
from social.storage import storage

from .architectural_scale import SCALE_SYSTEMS
from .product_rules import (
    HANGER_ROD_CUE,
    VisualGuidance,
    constrain_prompt,
    context_for,
    current_constraints,
    depiction_instruction,
    finish_and_scale_cue,
    normalize,
    profile_for,
    strip_finish_cues,
)
from .prompting import PROMPT_LIMIT, utf16_trim
from .reference_selection import (
    Selection,  # noqa: F401
    read_reference,
    select_reference,
    video_reference_frame,
)
from .rendering_guidelines import (
    DEFAULT_VISUAL_DIRECTION,
    SELECTION_VERSION,
    VERSION,
    policy,
)
from .video_segments import current_segment

# Rule text in the planning basis; see request_digest in prepare.
RULE_KEYS = ("policy", "builder", "owner")


def reference_config(name):
    """Read release-owned reference data from both source checkouts and installed wheels."""
    try:
        document = files("social").joinpath("resources", name).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError(
            f"Required product-reference configuration ({name}) is missing from this application build. "
            "Rebuild web and worker from the current source, then resume the job."
        ) from None
    return yaml.safe_load(document)


def compose_scene_prompt(prompt, requirements, profile, *, from_design=False, scale_cue=""):
    """Send the selected configuration and complete setting, without unrelated product options."""
    # A style scene is sent to Runway untagged, its documented way to style an output without copying
    # its content, so the prompt never names it.
    setting = re.sub(r"@ref[1-9]\b", "the style image", " ".join(prompt.split()))
    if not requirements:
        return constrain_prompt(setting, profile, profile.product_id, scale_cue=scale_cue)
    details = " ".join(" ".join(item.split()).rstrip(". ") + "." for item in requirements if item.strip())
    parts = [f"A Tudelu {profile.name} design." if from_design else "A new design using @ref0 for product construction.",
             details, setting]
    rods = bool(re.search(r"\brods?\b", " ".join(requirements) + " " + prompt, re.I))
    if finish := finish_and_scale_cue(profile.product_id, rods=rods):
        parts = [strip_finish_cues(part) for part in parts]
        parts.append(finish)
    if scale_cue:
        parts.append(scale_cue)
    # The complete Builder/owner rules remain in planning and independent review. Putting
    # an alternative support system in every canopy prompt was introducing unwanted rods.
    if rods:
        parts.append(HANGER_ROD_CUE)
    result = " ".join(parts)
    if len(result.encode("utf-16-le")) > PROMPT_LIMIT * 2:
        raise ValueError(
            "Scene requirements exceed the generation prompt limit together with the setting. "
            "Shorten the scene request, then generate again; "
            "no new scene task was submitted."
        )
    return result


def compose_motion_prompt(prompt, requirements, profile, *, scale_cue=""):
    if not requirements:
        return constrain_prompt(prompt, profile, profile.product_id, scale_cue=scale_cue)
    # Runway: image-to-video prompts describe motion. Only the product is held rigid; a cue that called the
    # whole scene "completely still" came back from Veo as a frozen picture.
    cue = (
        "Only the Tudelu structure stays rigid: its roof, supports and joints keep their shape and position "
        "throughout, while the rest of the scene moves naturally. One continuous shot."
    )
    rods = bool(re.search(r"\brods?\b", " ".join(requirements) + " " + prompt, re.I))
    if finish := finish_and_scale_cue(profile.product_id, rods=rods):
        prompt = strip_finish_cues(prompt)
        cue += " " + finish
    if scale_cue:
        cue += " " + scale_cue
    if rods:
        cue += " " + HANGER_ROD_CUE
    return utf16_trim(prompt, PROMPT_LIMIT - len(cue.encode("utf-16-le")) // 2 - 1) + " " + cue


def builder_guidance(db, job):
    facts = Facts.model_validate(db.get(FactSheet, job.brief["facts_id"]).document)
    # Older immutable caption sheets still get the reviewed Builder drawing rules.
    return facts.visual_guidance or VisualGuidance.model_validate(
        reference_config("visual-guidance.builder.yaml")
    )


def usable(asset, *, private=False):
    return bool(
        asset
        and source_cleared(asset, private)
        and asset.media.get("mime", "").startswith("image/")
        and not asset.tags.get("brand_logo")
        and (not asset.tags.get("rendition") or asset.tags.get("video_reference_frame"))
    )


def asset_record(asset):
    frame = asset.tags.get("video_reference_frame")
    parents = asset.tags.get("source_asset_ids", [])
    recorded_frame = isinstance(frame, dict) and isinstance(frame.get("seconds"), (float, int)) and bool(parents)
    return {
        "id": asset.id,
        "asset_id": asset.id,
        "storage_key": asset.storage_key,
        "checksum": asset.checksum,
        "original_name": asset.original_name,
        "media": asset.media,
        "origin": "video_frame" if recorded_frame else "google_drive" if asset.tags.get("google_drive_file_id") else "asset_library",
        **({"frame_seconds": frame["seconds"], "video_asset_id": parents[0]} if recorded_frame else {}),
        "source_url": asset.tags.get("source_url", ""),
        "rights": asset.rights,
        "source": asset.source,
        "metadata_digest": hashlib.sha256(
            json.dumps(
                {
                    "source": asset.source,
                    "tags": asset.tags,
                    "rights": asset.rights,
                    "expires": asset.rights_expire_at,
                    "permission": asset.permission_reference,
                    "customer_permission": asset.customer_permission,
                },
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest(),
    }


def website_references(db, settings, job, family, client=None):
    """Cache bounded, allowlisted company images as references, never as real/AI asset claims.

    Raw bytes are retained in the media store and referenced by the job's checksum records.
    Their creation model is unknown, so they are not registered as verified company photos.
    """
    catalog = reference_config("website-product-references.yaml")
    source = catalog.get(family, {})
    saved = dict(job.brief.get("website_reference_cache", {}))
    found = []
    owned = client is None
    client = client or httpx.Client(timeout=15, follow_redirects=False)
    try:
        for url in source.get("images", [])[:2]:
            if url in saved:
                found.append(saved[url])
                continue
            parts = urlsplit(url)
            if (
                parts.scheme != "https"
                or parts.netloc != "tudelu.com"
                or not parts.path.startswith("/system4/")
                or parts.query
                or parts.fragment
            ):
                continue
            try:
                with client.stream("GET", url) as response:
                    response.raise_for_status()
                    if response.status_code != 200:
                        continue
                    data = bytearray()
                    for block in response.iter_bytes():
                        data.extend(block)
                        if len(data) > min(settings.max_upload_bytes, 16_000_000):
                            raise ValueError("Website reference is too large")
                data = bytes(data)
                with Image.open(io.BytesIO(data)) as picture:
                    if (
                        picture.format not in {"JPEG", "PNG", "WEBP"}
                        or picture.width * picture.height > 25_000_000
                    ):
                        raise ValueError("Unsupported website reference")
                    if min(picture.size) < 320 or getattr(picture, "n_frames", 1) != 1:
                        raise ValueError("A full still product image is required")
                    picture.load()
                    mime = Image.MIME[picture.format]
                    width, height = picture.size
                checksum = hashlib.sha256(data).hexdigest()
                key = checksum + {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[mime]
                storage(settings).put(key, data, mime)
                record = {
                    "id": "website:" + checksum,
                    "storage_key": key,
                    "checksum": checksum,
                    "original_name": Path(parts.path).name,
                    "media": {"mime": mime, "width": width, "height": height, "duration": 0},
                    "origin": "company_website",
                    "source_url": url,
                    "page_url": source["page"],
                    "rights": "Company website image authorized as a generation reference by owner",
                    "source": "website_image_creation_method_unverified",
                    "fetched_at": now().isoformat(),
                }
                saved[url] = record
                found.append(record)
                job.brief = job.brief | {"website_reference_cache": saved}
                db.commit()
            except (httpx.HTTPError, ValueError, OSError):
                # Library photos can still ground a scene when the website cannot be read.
                continue
    finally:
        if owned:
            client.close()
    return found


def candidates(db, settings, job, profile):
    """Product images the planner may use as inspiration: the brief's and campaign's choices first, then any
    library image of the same product, whatever its setting."""
    selected = job.brief.get("reference_ids", [])
    pool = job.brief.get("campaign_reference_ids") or []
    private = job.brief.get("rights") == "not_public"
    repairing = (current_segment(job) or job.brief).get("repair", {}).get("route") == "scene"
    if pool:
        inserts = [s["original_asset_id"] for s in job.brief.get("video_segments", []) if s.get("original_asset_id")]
        selected = list(dict.fromkeys(inserts + selected))
        pool = list(dict.fromkeys(selected + pool))
    # A campaign's shortlist is ranked by its prompt, so the library's other photos of the product follow it.
    assets = [db.get(Asset, i) for i in pool]
    assets += [a for a in db.scalars(select(Asset).where(Asset.rights == "public", Asset.removed_at.is_(None))
                                     .order_by(Asset.created_at.desc())) if a.id not in pool]
    # Explicitly chosen private references are allowed only for a private output.
    if private:
        known = {a.id for a in assets if a}
        assets = [db.get(Asset, i) for i in selected if i not in known] + assets
    aliases = [normalize(n) for n in [profile.product_id, profile.name, *profile.aliases]]
    eligible = []
    rejected = set(job.brief.get("rejected_original_ids", []))
    for asset in assets:
        if not asset or asset.id in rejected or asset.removed_at or asset.tags.get("rendition") or asset.tags.get("brand_logo"):
            continue
        if asset.media["mime"].startswith("video/") and asset.id in (pool or selected):
            if source_cleared(asset, private):
                eligible.append(asset)
        elif usable(asset, private=private) and (asset.id in selected or not requires_ai_review(asset)):
            eligible.append(asset)

    def matches(a):
        description = normalize(
            json.dumps(a.tags)
            + " "
            + a.original_name
            + " "
            + drive_search_text(a)
            + " "
            + str(a.media.get("visual_summary", {}).get("summary", ""))
        )
        return any(n in description for n in aliases)

    eligible.sort(key=lambda a: (a.id not in selected, not matches(a), a.id not in pool,
                                 not bool(a.tags.get("google_drive_file_id"))))
    eligible = eligible[:6]
    records = [asset_record(video_reference_frame(db, settings, job, a)) if a.media["mime"].startswith("video/")
               else asset_record(a) for a in eligible]
    # A repair needs company photographs as evidence. A campaign whose library shows the product has its photos.
    if repairing or (pool and any(matches(a) for a in eligible)):
        return records
    # Website and Drive references are both available to the visual selector, not just their captions.
    records += website_references(db, settings, job, profile.product_id)
    return records


def current_plan(job):
    segment = current_segment(job) if job.stage == "visual" else None
    return (segment or job.brief).get("reference_plan")


def save_plan(job, plan):
    segment = current_segment(job)
    if segment:
        job.brief = job.brief | {
            "video_segments": [
                s | {"reference_plan": plan} if s["index"] == segment["index"] else s
                for s in job.brief["video_segments"]
            ]
        }
    else:
        job.brief = job.brief | {"reference_plan": plan}


def style_reference(job):
    """One reviewed scene anchors the film's look, including replacements of its first clip."""
    segment = current_segment(job)
    for clip in job.brief.get("video_segments", []):
        plan = clip.get("reference_plan", {})
        if (segment is None or clip["index"] != segment["index"]) and plan.get("scene_check", {}).get(
            "passed"
        ):
            return plan.get("scene_reference")
    return None


def source_cleared(asset, private, *, scene_rights=None):
    return (
        asset.removed_at is None
        and not asset.demo_only
        and (asset.rights == "public" or (private and asset.rights == "not_public")
             or (asset.tags.get("generated_scene") and asset.rights == scene_rights))
        and not (asset.rights_expire_at and asset.rights_expire_at <= now())
        and not (asset.tags.get("real_customer_content") and not (asset.customer_permission and asset.permission_reference))
    )


def validate_record(db, settings, record, *, private=False):
    if record.get("asset_id"):
        asset = db.get(Asset, record["asset_id"])
        if (
            not usable(asset, private=private)
            or asset.checksum != record["checksum"]
            or asset_record(asset)["metadata_digest"] != record.get("metadata_digest")
        ):
            raise ValueError(
                "The selected reference is missing or its usage permissions changed. Select a Public reference again."
            )
        from social.assets.asset_edit import ancestry

        sources, missing = ancestry(db, [asset])
        if missing or any(not source_cleared(a, private) for a in sources):
            raise ValueError("The product reference's source media is not cleared for this use.")
    read_reference(settings, record)


def approved_shot(job):
    """The setting, system and configuration the admin approved for this clip (or the single take)."""
    segment = current_segment(job)
    if segment and segment.get("shot"):
        return segment["shot"]
    shots = job.brief.get("shots") or []
    return shots[0] if len(shots) == 1 else {}


def request_intent(job):
    """Keep authored instructions separate from prompts and diagnoses the models produced."""
    target = current_segment(job) or job.brief
    retry = target.get("scene_retry") or {}
    retry_edits = retry.get("operator_edits", [])
    # Generate again on an image or clip records its edits on the job or clip; scene retries keep theirs.
    edits = [*target.get("operator_edits", []), *retry_edits]
    return {
        # The approved plan already reconciled the idea with Tudelu's offerings (e.g. a panel roof
        # for a rainy pergola), so later steps follow it rather than re-reading the raw idea.
        "approved_shot": approved_shot(job),
        "admin_idea": job.brief["prompt"],
        **({"media_intent": "AI design inspiration from a varied campaign"} if job.brief.get("generated_after_no_match") else {}),
        "operator_edits": edits,
        # Older jobs did not save the pre-edit text. Do not guess away an explicit instruction.
        "legacy_operator_prompt": retry.get("operator_prompt", "") if not retry_edits else "",
    }


def design_rules(profile, guidance):
    """Rules a design-based plan may cite: the product's Builder rules, then the Builder's global rules and
    the owner's current corrections, which the planner also receives."""
    general = {r.id: r.instruction for r in guidance.global_rules}
    general |= {r["id"]: r["instruction"] for r in current_constraints()["rules"]}
    return {r.id: depiction_instruction(r.id, r.instruction) for r in profile.rules}, general


def validate_design_choice(choice, profile, guidance):
    """Confirm a plan without a product image is built from real rules for this specific product."""
    product_rules, general_rules = design_rules(profile, guidance)
    applicable = product_rules | general_rules
    cited = list(dict.fromkeys(choice.design_rule_ids))
    if unknown := [i[:60] for i in cited if i not in applicable]:
        raise ValueError(
            f"The design plan for {profile.name} cited rules that don't apply to it ({', '.join(unknown)}). "
            "Resume to replan."
        )
    if not any(i in product_rules for i in cited):
        raise ValueError(
            f"The design plan for {profile.name} cited none of its Builder rules ({', '.join(product_rules)}). "
            "Resume to replan."
        )
    if not choice.scene_requirements:
        raise ValueError(f"The design plan for {profile.name} listed no construction requirements. Resume to replan.")
    if re.search(r"@ref\d+\b", " ".join([choice.prompt, choice.scene_prompt, *choice.scene_requirements]), re.I):
        raise ValueError("The design plan refers to an image it did not select. Resume to replan this scene.")
    return {i: applicable[i] for i in cited}


def prepare(db, settings, job):
    """Commit the product inputs before submission. None lets other operations use their own inputs."""
    if (
        job.stage != "visual"
        or job.brief["operation"] not in {"image", "video"}
        or job.brief.get("as_uploaded")
        or job.brief["execution_mode"] == "fixture"
    ):
        return None
    guidance = builder_guidance(db, job)
    segment = current_segment(job)
    target = segment or job.brief
    system = target.get("system") or target.get("shot", {}).get("system") or job.brief.get("depicted_system")
    profile = profile_for(guidance, system or job.brief["product"])
    prompt = target.get("prompt") if segment else job.brief["generation_prompt"]
    saved = target.get("reference_plan") or {}
    source_prompt = saved.get("source_prompt") if prompt == saved.get("prompt") else prompt
    basis = {
        "policy": policy(),
        "builder": context_for(guidance),
        "owner": current_constraints(),
        "system": profile.product_id,
        "prompt": source_prompt,
        "operation": job.brief["operation"],
        "admin_idea": job.brief["prompt"],
        "requested_scene": approved_shot(job),
        "visual_direction": job.brief.get("visual_direction") or DEFAULT_VISUAL_DIRECTION,
        "seed": target.get("seed", job.brief["seed"]),
        "selected_reference_ids": job.brief.get("reference_ids", []),
    }
    if target.get("scene_retry"):
        basis["scene_retry"] = target["scene_retry"]
    digest = hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()
    # The same request without the rule text. A paid scene planned for it stays when only rule
    # wording changed in a release; it is still reviewed under the current rules.
    request_digest = hashlib.sha256(
        json.dumps({k: v for k, v in basis.items() if k not in RULE_KEYS}, sort_keys=True).encode()
    ).hexdigest()
    if saved.get("digest") == digest or (
        saved.get("scene_reference") and saved.get("request_digest") == request_digest
    ):
        for record in saved["references"]:
            validate_record(db, settings, record, private=job.brief.get("rights") == "not_public")
        return saved["references"]
    records = candidates(db, settings, job, profile)
    if target.get("repair", {}).get("route") == "scene":
        from ..editing.video_repair import source_for_repair
        failed_clip = source_for_repair(db, job, target["repair"])
        basis["failed_clip"] = asset_record(failed_clip)
        # Company photos are the evidence for a repair; without one the planner corrects it from the Builder rules.
        records = [r for r in records if r.get("source") == "company" and r.get("asset_id")]
    style = style_reference(job)
    rejected = basis.get("scene_retry", {}).get("scene")
    if rejected and basis["scene_retry"].get("review", {}).get("passed") is False:
        from .scene_generation import validate_scene

        try:
            validate_scene(db, settings, rejected)
        except ValueError:
            if basis["scene_retry"].get("source") != "held_post":
                raise
            # A held post's old scene whose permissions changed isn't shown; its findings still apply.
            basis = basis | {"scene_retry": {k: v for k, v in basis["scene_retry"].items() if k != "scene"}}
    intent = request_intent(job)
    product_rules, general_rules = design_rules(profile, guidance)
    context = basis | {
        "request_intent": intent,
        "design_rule_choices": {"product": list(product_rules), "general": list(general_rules)},
        "style_reference": {"role": "style only", "id": style["id"]} if style else None,
        "prior_scene_references": [
            {
                "configuration": s["reference_plan"]["physical_description"],
                "creative_changes": s["reference_plan"].get("creative_changes", ""),
                "scene": s.get("shot", {}),
                "reference_ids": [r["id"] for r in s["reference_plan"]["references"]],
                "scale_anchor": s["reference_plan"].get("scale_anchor"),
            }
            for s in job.brief.get("video_segments", [])
            if s.get("reference_plan")
            and s["reference_plan"]["system"] == profile.product_id
            and (segment is None or s["index"] < segment["index"])
        ],
    }
    choice = select_reference(settings, records, context)
    if choice.reference_id and choice.footprint_differs:
        # The image model keeps a photo's outline whatever the text asks, so a reshaped footprint
        # (an L from a rectangular photo) is planned from the Builder design without the photo.
        choice = select_reference(settings, [], context)
    # Without a product image, the scene is an AI concept from the Builder design.
    from_design = not choice.reference_id
    if choice.problem.strip():
        raise ValueError(f"Planning stopped for {profile.name}: {choice.problem.strip()[:700]}")
    if not choice.prompt.strip() or not choice.physical_description.strip():
        raise ValueError(f"The plan for {profile.name} came back without a prompt or product description. Resume to replan.")
    if job.brief["operation"] == "video" and not choice.scene_prompt.strip():
        raise ValueError("Scene planning did not return an image prompt. Resume to finish planning before generation.")
    if basis.get("scene_retry", {}).get("review", {}).get("passed") is False and not choice.scene_requirements:
        raise ValueError("Scene correction did not return explicit product requirements. Generate the scene again.")
    if from_design:
        rules = validate_design_choice(choice, profile, guidance)
        selected = []
    else:
        record = next((r for r in records if r["id"] == choice.reference_id), None)
        if record is None:
            raise ValueError("Reference review selected an unknown image. Resume to choose from the available company references.")
        validate_record(db, settings, record, private=job.brief.get("rights") == "not_public")
        selected = [record]
    still_prompt = choice.scene_prompt if job.brief["operation"] == "video" else choice.prompt
    anchor = choice.scale_anchor if profile.product_id in SCALE_SYSTEMS else None
    scale_cue = anchor.cue() if anchor else ""
    scene_prompt = compose_scene_prompt(
        still_prompt or choice.prompt, choice.scene_requirements, profile, from_design=from_design, scale_cue=scale_cue
    )
    prompt = (
        scene_prompt if job.brief["operation"] == "image"
        else compose_motion_prompt(choice.prompt, choice.scene_requirements, profile, scale_cue=scale_cue)
    )
    plan = {
        "version": VERSION,
        "digest": digest,
        "request_digest": request_digest,
        "source_prompt": source_prompt,
        "prompt": prompt,
        "references": selected,
        **({"design_rules": rules} if from_design else {}),
        "physical_description": choice.physical_description,
        "reason": choice.reason,
        "system": profile.product_id,
        "checked_at": now().isoformat(),
        "builder_version": guidance.version,
        "owner_constraints_version": current_constraints()["version"],
        "model": settings.openai_vision_model,
        "scene_prompt": scene_prompt,
        "scene_requirements": choice.scene_requirements,
        **({"scale_anchor": anchor.model_dump(), "scale_cue": scale_cue} if anchor else {}),
        "scene_prompt_version": "selected-configuration-v2",
        "selection_version": SELECTION_VERSION,
        "request_intent": intent,
        "creative_changes": choice.creative_changes,
        "visual_direction": basis["visual_direction"],
        "style_reference": style,
    }
    if basis.get("scene_retry"):
        plan["scene_retry"] = basis["scene_retry"]
    if segment:
        job.brief = job.brief | {
            "video_segments": [
                s | {"reference_plan": plan, "prompt": prompt} if s["index"] == segment["index"] else s
                for s in job.brief["video_segments"]
            ]
        }
        if segment["index"] == 0:
            job.brief = job.brief | {"generation_prompt": prompt}
    else:
        job.brief = job.brief | {"reference_plan": plan, "generation_prompt": prompt}
    # Asset-edit concurrency checks must include automatically selected library references.
    plans = [
        job.brief.get("reference_plan"),
        *[s.get("reference_plan") for s in job.brief.get("video_segments", [])],
    ]
    ids = list(
        dict.fromkeys(
            r["asset_id"]
            for p in plans
            if p
            for r in [*p["references"], p.get("style_reference"), p.get("scene_reference")]
            if r and r.get("asset_id")
        )
    )
    job.brief = job.brief | {"grounded_reference_ids": ids, "rendering_guidelines": policy()}
    db.commit()
    return selected
