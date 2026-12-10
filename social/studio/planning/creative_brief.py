"""Creative briefs and validation of the source media they reference."""

from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from social.assets.provenance import requires_ai_review
from social.assets.rights import owner_value, usage_rights
from social.config import PLATFORMS, REAL_MEDIA_ONLY, VIDEO_ONLY, platform_name
from social.db import now
from social.models import Asset, FactSheet
from social.storage import load_assets
from social.studio.planning.idea_signals import END_CARD_SECONDS, MAX_CLIPS, MIN_CLIP_SECONDS

from ..generation.video_rules import NO_LOGO, default_logo
from .idea_plan import Shot

REFERENCE_TYPES = {"image": ("image/", "video/"), "video": ("image/", "video/"), "video_edit": "video/", "audio": "audio/"}


class CreativeBrief(BaseModel):
    campaign: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=1000)
    trend_direction: str = Field(default="", max_length=700)
    # real: the company's own photos and videos of completed projects, edited with standard tools only
    # (social/studio/editing/real_edit.py). mixed (recurring only) alternates real projects with AI inspiration.
    operation: Literal["image", "video", "video_edit", "audio", "real", "mixed"] = "image"
    platforms: list[str] = Field(min_length=1, max_length=len(PLATFORMS))
    facts_id: str
    product: str = Field(default="company", min_length=1, max_length=200)
    kind: Literal["promotional", "non_promotional", "mixed"] = "promotional"
    reference_ids: list[str] = Field(default_factory=list, max_length=30)
    audio_reference_ids: list[str] = Field(default_factory=list, max_length=3)
    audio_prompt: str = Field(default="", max_length=1800)
    rights: str = Field(min_length=1, max_length=2000)
    owner: str = Field(default="", max_length=200)
    duration: int = Field(default=5, ge=3, le=90)
    website: bool = True
    create_posts: bool = True
    ad_only: bool = False
    interval_hours: float = Field(default=24, gt=0, allow_inf_nan=False)
    workflow: Literal["automatic", "immediate", "next"] = "automatic"
    # Clips in viewing order (setting and Tudelu system each), from the reviewed idea plan.
    shots: list[Shot] = Field(default_factory=list, max_length=MAX_CLIPS)
    # Company logo image appended as a short end card after the generated clips.
    end_card_asset_id: str = Field(default="", max_length=64)
    # Post the admin's own photo or video as it is: no Runway request, only a platform-sized copy.
    # reference_ids holds that photo or video and audio_reference_ids an optional soundtrack.
    as_uploaded: bool = False
    # Your own video only: the app's ambient music replaces its sound (always, when it has none).
    ambient_music: bool = False
    # Real project posts from an idea: the format chosen on the plan page, and the edit planned there,
    # used when the media, format and length weren't changed (social/studio/editing/real_edit.py).
    real_format: Literal["", "photo", "video"] = ""
    prepared_edit: dict = Field(default_factory=dict)

    @field_validator("rights")
    @classmethod
    def rights_choice(cls, value, info: ValidationInfo):
        # Briefs saved before the Public/Not public choice keep their text when reloaded.
        if (info.context or {}).get("stored") and value.strip():
            return value
        return usage_rights(value)

    @field_validator("owner")
    @classmethod
    def owner_text(cls, value):
        return owner_value(value)

    @field_validator("interval_hours")
    @classmethod
    def recurring_interval(cls, value, info: ValidationInfo):
        if info.data.get("rights") != "not_public" and (not 24 <= value <= 720 or not value.is_integer()):
            raise ValueError("Public campaigns require interval_hours to be a whole number from 24 to 720")
        try:
            now() + timedelta(hours=value)
        except OverflowError:
            raise ValueError("interval_hours is too large to schedule") from None
        return value

    @model_validator(mode="after")
    def valid(self):
        if not self.campaign.strip() or not self.prompt.strip() or not self.rights.strip():
            raise ValueError("Campaign, prompt and usage rights cannot be blank")
        if len(set(self.platforms)) != len(self.platforms) or set(self.platforms) - set(PLATFORMS):
            raise ValueError("Select distinct supported platforms")
        from social.ads.platforms import PAID_ONLY

        # YouTube is posted to as a channel; its ads go through Google Ads and are made from a post.
        if self.ad_only and (console := [p for p in self.platforms if p in PAID_ONLY]):
            raise ValueError(
                f"{PAID_ONLY[console[0]]} are made from a post with Create ad; choose another platform for "
                "ad-only media"
            )
        # Real project posts and varied campaigns give Pinterest real Google Drive media only.
        if set(self.platforms) & REAL_MEDIA_ONLY and self.operation not in {"real", "mixed"}:
            raise ValueError(
                "Pinterest only posts real photos and videos from Google Drive. Choose Real project or a varied "
                "campaign, or choose Create post in the Asset library for Pinterest."
            )
        if self.operation == "audio" and self.create_posts:
            raise ValueError("Save audio to the library, or add it as a video soundtrack")
        if self.as_uploaded:
            if self.operation not in {"image", "video"} or len(self.reference_ids) != 1:
                raise ValueError("Posting your media as it is takes one photo or one video")
            if self.shots or self.audio_prompt.strip() or len(self.audio_reference_ids) > 1:
                raise ValueError("Your own media is posted without generated clips or music")
            if self.operation == "image" and (self.audio_reference_ids or self.end_card_asset_id):
                raise ValueError("A photo can't carry a soundtrack or a logo end card")
            if self.ambient_music and (self.operation != "video" or self.audio_reference_ids):
                raise ValueError("Ambient music replaces a video's own sound; it can't be added to an audio file")
            return self
        if self.ambient_music:
            raise ValueError("Ambient music without a description is only for posting your own video")
        if self.prepared_edit and self.operation != "real":
            raise ValueError("A planned edit is only for real project posts")
        if self.operation == "audio" and len(set(self.reference_ids + self.audio_reference_ids)) > 3:
            raise ValueError("Audio generation accepts at most three reference bites in total")
        video_only = [p for p in self.platforms if p in VIDEO_ONLY]
        if self.operation == "image" and video_only and self.create_posts:
            raise ValueError(f"{platform_name(video_only[0])} requires video; choose video or a mixed campaign")
        if self.audio_reference_ids and not self.audio_prompt.strip() and self.operation not in {"audio", "real"}:
            raise ValueError("Describe how to use or edit the audio references")
        if self.operation == "image" and (self.audio_prompt or self.audio_reference_ids):
            raise ValueError("Soundtracks require a video operation")
        if self.end_card_asset_id and self.operation not in {"video", "video_edit", "real", "mixed"}:
            raise ValueError("A logo end card requires a video")
        if self.end_card_asset_id and self.duration < END_CARD_SECONDS + MIN_CLIP_SECONDS:
            raise ValueError(
                f"A logo end card needs a video of at least {END_CARD_SECONDS + MIN_CLIP_SECONDS} seconds"
            )
        if len(self.shots) > 1 and self.operation != "video":
            raise ValueError("Several clips require a generated video")
        if self.operation == "video" and len(self.shots) > 1:
            footage = self.duration - (END_CARD_SECONDS if self.end_card_asset_id else 0)
            if footage < MIN_CLIP_SECONDS * len(self.shots):
                raise ValueError(
                    f"{len(self.shots)} clips need at least {MIN_CLIP_SECONDS * len(self.shots)} seconds of "
                    "footage. Lengthen the video or remove clips."
                )
        return self


def validate_sources(db, brief, *, live=False):
    sheet = db.get(FactSheet, brief.facts_id)
    if not sheet:
        raise ValueError("Select an existing approved facts version")
    if live and sheet.document.get("demo_only"):
        raise ValueError("Live campaigns require approved non-demo facts")
    source_ids = list(dict.fromkeys(brief.reference_ids + brief.audio_reference_ids))
    sources = load_assets(db, source_ids)
    audio_ids = set(brief.audio_reference_ids)
    visual_ids = set(brief.reference_ids)
    for asset in sources:
        if asset is not None and asset.removed_at is not None:
            raise ValueError(f"{asset.original_name} was deleted from the asset library. Choose other media.")
        if (
            not asset
            or not asset.rights.strip()
            or (asset.rights_expire_at and asset.rights_expire_at <= now())
        ):
            raise ValueError("A reference is missing or its usage rights have expired")
        if live and asset.demo_only:
            raise ValueError("Live campaigns cannot use demo references")
        if asset.tags.get("real_customer_content") and not (
            asset.customer_permission and asset.permission_reference
        ):
            raise ValueError("Customer references require documented permission")
        if asset.id in audio_ids and not asset.media["mime"].startswith("audio/"):
            raise ValueError("Soundtrack references must be audio files")
        if brief.rights == "public" and asset.rights == "not_public":
            raise ValueError(
                f"{asset.original_name} is marked Not public, so media made from it cannot be Public. "
                "Choose Not public, or use a reference cleared for public use."
            )
    if brief.end_card_asset_id:
        check_logo(db.get(Asset, brief.end_card_asset_id), brief, live=live)
    visual = [a for a in sources if a.id in visual_ids]
    if brief.as_uploaded:
        return _uploaded_sources(brief, visual, sources)
    if brief.operation == "real":
        if any(requires_ai_review(a) for a in sources):
            raise ValueError(
                "Real project posts show only real photos, videos and audio. Use AI-made media in an AI image "
                "or video instead."
            )
        if any(a.media["mime"].startswith("audio/") for a in visual):
            raise ValueError("Put audio in the soundtrack selection")
        return sources
    if brief.operation in REFERENCE_TYPES and any(
        not a.media["mime"].startswith(REFERENCE_TYPES[brief.operation]) for a in visual
    ):
        raise ValueError("Reference media type does not match the selected operation")
    limit = {"image": 3, "video": 1, "video_edit": 1, "audio": 3}.get(brief.operation, 30)
    if len(visual) > limit:
        raise ValueError(f"This operation accepts at most {limit} reference assets")
    if brief.operation == "video_edit" and len(visual) != 1:
        raise ValueError("Video editing requires one uploaded video")
    if brief.operation == "mixed" and any(a.media["mime"].startswith("audio/") for a in visual):
        raise ValueError("Put audio in the soundtrack reference selection")
    footage = brief.duration - END_CARD_SECONDS
    if brief.operation == "video_edit" and footage > 10 and visual[0].media["duration"] + 0.1 < footage:
        raise ValueError("The requested edit is longer than the uploaded video. Choose a shorter duration or generate a new video.")
    return sources


def check_logo(logo, brief, *, live=False):
    if not logo or not logo.media["mime"].startswith("image/"):
        raise ValueError("Choose an uploaded logo image for the end card")
    if logo.removed_at is not None:
        raise ValueError(f"{logo.original_name} was deleted from the asset library. Choose another logo.")
    if logo.rights_expire_at and logo.rights_expire_at <= now():
        raise ValueError("The logo's usage rights have expired")
    if live and logo.demo_only:
        raise ValueError("Live campaigns cannot use a demo logo")
    if brief.rights == "public" and logo.rights == "not_public":
        raise ValueError(
            f"{logo.original_name} is marked Not public, so it cannot close a Public video. "
            "Upload the logo as Public, or choose Not public."
        )
    return logo


def ending_logo(db, brief, *, live=False):
    """The logo a video ends on: the one chosen in the brief, otherwise the newest tagged logo."""
    if not brief.end_card_asset_id and not (logo := default_logo(db, live=live)):
        raise ValueError(NO_LOGO)
    return check_logo(db.get(Asset, brief.end_card_asset_id) if brief.end_card_asset_id else logo, brief, live=live)


def _uploaded_sources(brief, visual, sources):
    """Checks for posting the admin's own media as it is."""
    if len(visual) != 1 or not visual[0].media["mime"].startswith(brief.operation + "/"):
        raise ValueError(f"Choose one {'photo' if brief.operation == 'image' else 'video'} to post as it is")
    if any(requires_ai_review(a) for a in sources):
        raise ValueError("Only real media can be posted as it is. Use AI-made media as a reference instead.")
    if brief.operation == "video":
        card = END_CARD_SECONDS
        length = visual[0].media["duration"]
        if brief.duration - card > length + 0.1:
            raise ValueError(
                f"Your video is {length:.0f} seconds long. Choose a length of at most {int(length + card)} seconds."
            )
    return sources
