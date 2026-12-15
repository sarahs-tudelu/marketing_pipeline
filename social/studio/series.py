"""Independent campaigns for ordered library episodes and rotating construction studies."""

from collections import defaultdict
from functools import cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from social.assets.library import can_compose_with
from social.assets.provenance import asset_source_error
from social.config import platform_name
from social.db import now
from social.facts import Facts, active
from social.models import Asset, FactSheet, MediaJob
from social.publishing.human_review import lock_delivery

from .planning.creative_brief import CreativeBrief, validate_sources
from .planning.idea_plan import Shot
from .planning.idea_signals import END_CARD_SECONDS, MIN_CLIP_SECONDS
from .tulia_facts import includes_capabilities

TULIA = Path(__file__).parents[1] / "resources" / "tulia.yaml"


class Episode(BaseModel):
    file: str = Field(pattern=r"^\d\d - [^/\\]+\.mp4$")
    product: str
    angle: str = Field(min_length=1, max_length=700)

    @property
    def title(self):
        return self.file.removesuffix(".mp4")


class Build(BaseModel):
    title: str
    product: str
    setting: str
    system: str
    stages: list[str] = Field(min_length=3, max_length=3)


class Series(BaseModel):
    id: Literal["tulia-mini", "construction"]
    widescreen: list[str]
    episodes: list[Episode] = Field(default_factory=list)
    builds: list[Build] = Field(default_factory=list)

    @model_validator(mode="after")
    def ordered(self):
        if bool(self.episodes) != (self.id == "tulia-mini") or bool(self.builds) != (self.id == "construction"):
            raise ValueError("Supply just the episodes or just the construction studies for this campaign")
        for number, episode in enumerate(self.episodes, 1):
            if not episode.file.startswith(f"{number:02} - "):
                raise ValueError("Series files must be numbered consecutively from 01")
        return self

    def remaining(self, sequence):
        if self.episodes:
            return self.episodes[sequence:]
        start = sequence % len(self.builds)
        return self.builds[start:] + self.builds[:start]

    def edition(self, platform):
        return "Widescreen" if platform in self.widescreen else "Posts"

    def validate_brief(self, brief):
        if brief.operation != "video" or brief.ad_only or brief.kind == "mixed":
            raise ValueError("The series needs organic video and a single content style")
        if self.episodes:
            if brief.reference_ids or brief.audio_reference_ids or brief.audio_prompt:
                raise ValueError("Tulia uses the complete episode files and their original sound")
            return
        if brief.duration < END_CARD_SECONDS + 3 * MIN_CLIP_SECONDS:
            raise ValueError("Allow at least 9 seconds for the construction stages and logo")
        if len(brief.prompt) > 750:
            raise ValueError("Keep the construction prompt within 750 characters to leave room for each setting")


@cache
def series_templates():
    entries = yaml.safe_load(TULIA.read_text(encoding="utf-8"))["campaigns"]
    return {v["series"]["id"]: Series.model_validate(v["series"]) for v in entries}


def episode_tags(filename, edition):
    series = series_templates()["tulia-mini"]
    match = next((ep for ep in series.episodes if ep.file == filename), None)
    if not match or edition not in ("Posts", "Widescreen"):
        raise ValueError("Choose a numbered Tulia MP4 with its original playlist filename and folder.")
    return {"series": series.id, "series_edition": edition, "product": match.product,
            "capture_type": "screen_recording"}


def episode_files(db, series, brief, episodes):
    """Resolve only explicitly linked originals. Never choose arbitrarily between duplicates."""
    matches = defaultdict(list)
    files = [episode.file for episode in episodes]
    for asset in db.scalars(select(Asset).where(
        Asset.original_name.in_(files), Asset.removed_at.is_(None),
        Asset.tags["series"].as_string() == series.id,
    )):
        edition = asset.tags.get("series_edition")
        if edition in ("Posts", "Widescreen") and can_compose_with(asset):
            matches[asset.original_name, edition].append(asset)

    resolved, issues = {}, {}
    for edition in dict.fromkeys(series.edition(p) for p in brief.platforms):
        for filename in files:
            key = filename, edition
            candidates = matches[key]
            if len(candidates) != 1:
                issues[key] = "duplicate files" if candidates else "missing upload"
                continue
            asset = candidates[0]
            if asset.demo_only or asset.media.get("mime") != "video/mp4":
                issues[key] = "requires an original, non-demo MP4"
            elif brief.rights != "not_public" and asset.rights != "public":
                issues[key] = "requires Public usage rights"
            elif asset.rights_expire_at and asset.rights_expire_at <= now():
                issues[key] = "expired rights"
            elif asset.tags.get("real_customer_content") and not (
                asset.customer_permission and asset.permission_reference
            ):
                issues[key] = "customer permission required"
            elif error := asset_source_error(asset):
                issues[key] = error
            else:
                resolved[key] = asset
    return resolved, issues


def series_status(db, campaign):
    series = Series.model_validate(campaign.brief["series"])
    brief = CreativeBrief.model_validate(campaign.brief, context={"stored": True})
    remaining = series.remaining(campaign.sequence)
    episodes = [item for item in remaining if isinstance(item, Episode)]
    resolved, issues = episode_files(db, series, brief, episodes) if episodes else ({}, {})
    document = db.get(FactSheet, brief.facts_id).document
    facts = Facts.model_validate(document)
    current = [f for f in facts.facts if active(f, now()) and not facts.demo_only]
    if not series.episodes:
        current = [f for f in current if f.product != "design_studio"]
    return {
        "total": len(series.episodes or series.builds), "next": remaining[0] if remaining else None,
        "remaining": remaining, "ready": len(resolved), "missing": issues,
        "editions": {p: series.edition(p) for p in brief.platforms},
        "facts": facts.version, "has_facts": bool(current),
        "tulia_facts": includes_capabilities(document),
        "expires": min((f.valid_until.date() for f in current if f.valid_until), default=None),
    }


def next_slot(db, campaign, brief):
    series = Series.model_validate(campaign.brief["series"])
    series.validate_brief(brief)
    remaining = series.remaining(campaign.sequence)
    if not remaining:
        return series, None
    slot = remaining[0]
    facts = Facts.model_validate(db.get(FactSheet, brief.facts_id).document)
    products = {slot.product, "company"}
    if isinstance(slot, Episode):
        products.add("design_studio")
    if facts.demo_only or not any(active(f, now()) and f.product in products for f in facts.facts):
        raise ValueError(f"Select current approved facts for {slot.title} before continuing the series.")
    return series, slot


def construction_brief(series, brief, build):
    # The writer needs a Builder product ID in system, with the configuration kept separate.
    shots = [
        Shot(system=build.product, configuration=build.system, setting=f"{build.setting}. {stage}")
        for stage in build.stages
    ]
    shapes = []
    for edition, shape in (("Posts", "9:16"), ("Widescreen", "16:9")):
        names = [platform_name(p) for p in brief.platforms if series.edition(p) == edition]
        if names:
            shapes.append(f"{shape} for {', '.join(names)}.")
    return CreativeBrief.model_validate(brief.model_dump() | {
        "prompt": f"{build.system} in {build.setting}. {brief.prompt} {' '.join(shapes)}",
        "shots": shots, "product": build.product,
    }, context={"stored": True})


def queue_episode(db, settings, campaign, brief, series, episode, metadata):
    """Bind the finished originals as library drafts, without re-editing or generating them."""
    from .job_render import _bind_post

    lock_delivery(db)
    files, issues = episode_files(db, series, brief, [episode])
    if issues:
        detail = ", ".join(f"{edition} ({issue})" for (_, edition), issue in issues.items())
        raise ValueError(f"Check {episode.file} in Asset library — {detail}.")
    for platform in brief.platforms:
        edition = series.edition(platform)
        asset = files[episode.file, edition]
        # As with a direct library draft, both company and properly attributed AI media
        # are allowed. The editing workflow's as_uploaded mode accepts real footage only.
        source = brief.model_copy(update={
            "platforms": [platform], "reference_ids": [asset.id], "audio_reference_ids": [],
            "product": episode.product, "prompt": episode.angle, "audio_prompt": "",
        })
        validate_sources(db, source, live=True)
        values = source.model_dump() | metadata | {
            "execution_mode": settings.ai_mode, "as_uploaded": True, "duration": asset.media["duration"],
            "series_episode": episode.title, "series_edition": edition,
            "series_direction": brief.prompt,
        }
        job = MediaJob(
            campaign_id=campaign.id, platform=platform, source_asset_ids=[asset.id], brief=values,
            batch_key=f"{campaign.id}:{campaign.sequence}:{platform}",
        )
        db.add(job)
        _bind_post(db, job, asset)
