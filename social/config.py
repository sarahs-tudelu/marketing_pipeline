import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PLATFORMS = ("linkedin", "instagram", "facebook", "x", "tiktok", "pinterest", "youtube")
# Real photos and videos imported from Google Drive only; never generated media.
REAL_MEDIA_ONLY = frozenset({"pinterest"})
# One video and no photos: a campaign or post that includes one of these is a video.
VIDEO_ONLY = frozenset({"tiktok", "youtube"})
# Names that plain title case gets wrong.
PLATFORM_NAMES = {"linkedin": "LinkedIn", "x": "X", "tiktok": "TikTok", "youtube": "YouTube"}


def platform_name(platform):
    """A platform as people write it: YouTube, not Youtube."""
    return PLATFORM_NAMES.get(platform, str(platform).title())


OAUTH_CLIENT_ID_FIELDS = frozenset({
    "linkedin_client_id", "x_client_id", "tiktok_client_id", "pinterest_client_id", "youtube_client_id",
    "linkedin_ads_client_id", "google_ads_client_id", "microsoft_ads_client_id",
    "reddit_ads_client_id",
})


def validate_crm_access(endpoint: str, cookie_name: str):
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username or url.password or url.query
            or url.fragment or not url.path.endswith("/auth/social-studio/access")):
        raise ValueError("CRM_ACCESS_URL must be the HTTPS CRM Social Studio access endpoint")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", cookie_name):
        raise ValueError("Invalid CRM_SESSION_COOKIE")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_ignore_empty=True, hide_input_in_errors=True
    )
    environment: Literal["development", "production"] = "development"
    database_url: str = "sqlite:///./data/social.db"
    database_password: SecretStr = SecretStr("")
    secret_backend: Literal["none", "google"] = "none"
    secret_timeout_seconds: float = Field(default=15, ge=1, le=60)
    google_application_credentials: str = ""
    app_base_url: str = ""
    media_base_url: str = ""
    live_platforms: str = ""  # Comma separated; explicit live opt-in in addition to credentials.
    profiles_path: Path = Path("config/platforms.yaml")
    facts_path: Path = Path("config/facts.seed.yaml")
    storage_backend: Literal["local", "s3"] = "local"
    media_dir: Path = Path("data/media")
    watch_dir: Path = Path("data/inbox")
    google_drive_credentials_file: str = ""
    google_drive_credentials_json: SecretStr = SecretStr("")
    google_drive_poll_seconds: int = Field(default=300, ge=60, le=86400)
    google_drive_batch_size: int = Field(default=10, ge=1, le=100)
    s3_bucket: str = ""
    s3_endpoint_url: str = ""
    s3_region: str = "us-east-1"
    aws_access_key_id: SecretStr = SecretStr("")
    aws_secret_access_key: SecretStr = SecretStr("")
    token_encryption_key: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")
    auth_mode: Literal["basic", "proxy", "crm", "dev"] = "dev"
    crm_access_url: str = ""
    crm_session_cookie: str = "TUDELU_TOKEN"
    admin_username: str = ""
    admin_password: SecretStr = SecretStr("")
    proxy_auth_secret: SecretStr = SecretStr("")
    meta_api_version: str = "v26.0"
    ads_enabled: bool = False
    meta_ads_token: SecretStr = SecretStr("")
    linkedin_ads_client_id: str = ""
    linkedin_ads_client_secret: SecretStr = SecretStr("")
    google_ads_client_id: str = ""
    google_ads_client_secret: SecretStr = SecretStr("")
    google_ads_login_customer_id: str = Field("", pattern=r"^(?:[0-9]{10})?$")
    microsoft_ads_client_id: str = ""
    microsoft_ads_client_secret: SecretStr = SecretStr("")
    microsoft_ads_developer_token: SecretStr = SecretStr("")
    reddit_ads_client_id: str = ""
    reddit_ads_client_secret: SecretStr = SecretStr("")
    reddit_ads_user_agent: str = ""
    # The Reddit profile Studio posts experiment and winning ads as: a u/ username or a t2_ ID.
    reddit_ads_profile: str = Field("u/tudelu_ny", max_length=100)
    openai_ads_api_key: SecretStr = SecretStr("")
    ads_writes_enabled: bool = False
    meta_promotions_enabled: bool = False
    post_promotions_enabled: bool = False
    ads_agent_enabled: bool = False
    ads_linkedin_token: SecretStr = SecretStr("")
    ads_tiktok_token: SecretStr = SecretStr("")
    ads_tiktok_trend_advertiser_id: str = ""
    meta_ad_library_token: SecretStr = SecretStr("")
    ads_meta_trend_country: str = "IE"
    ads_meta_trend_terms: str = "operable partitions,flexible space,pergola"
    ads_tiktok_identity_id: str = ""
    ads_pinterest_token: SecretStr = SecretStr("")
    ads_predicthq_token: SecretStr = SecretStr("")
    ads_crm_feed_url: str = ""
    ads_crm_feed_token: SecretStr = SecretStr("")
    website_events_token: SecretStr = SecretStr("")
    ads_agent_model: str = "claude-opus-5-5"
    ads_web_domains: str = "constructiondive.com,agc.org,aia.org"
    ads_official_sources: str = "{}"  # Terms-reviewed official URL to source owner.
    ads_tiktok_version: str = "v1.3"
    ads_x_version: str = "12"
    ads_pinterest_version: str = "v5"
    meta_app_id: str = ""
    linkedin_api_version: str = "202609"
    x_api_version: Literal["2"] = "2"
    tiktok_api_version: Literal["v2"] = "v2"
    meta_system_user_token: SecretStr = SecretStr("")
    meta_page_id: str = ""
    convention_daily_scan: bool = False
    convention_meta_account_id: str = ""
    convention_meta_campaign_id: str = ""
    convention_meta_token: SecretStr = SecretStr("")
    instagram_user_id: str = ""
    linkedin_client_id: str = ""
    linkedin_client_secret: SecretStr = SecretStr("")
    linkedin_organization_id: str = ""
    x_client_id: str = ""
    x_client_secret: SecretStr = SecretStr("")
    x_include_links: bool = False
    tiktok_client_id: str = ""  # TikTok calls this client_key.
    tiktok_client_secret: SecretStr = SecretStr("")
    tiktok_verified_url_prefix: str = ""
    tiktok_transfer: Literal["file", "url"] = "file"
    tiktok_manual_assignee: str = "Tudelu social owner"
    pinterest_client_id: str = ""
    pinterest_client_secret: SecretStr = SecretStr("")
    pinterest_board_id: str = ""  # Numeric ID of the board Pins are saved to.
    # Posting to the channel is its own Google authorization, separate from Google Ads (YouTube Ads).
    youtube_client_id: str = ""
    youtube_client_secret: SecretStr = SecretStr("")
    # Optional. The channel that must be chosen when connecting, so a personal channel can't be linked.
    youtube_channel_id: str = Field("", pattern=r"^(?:UC[A-Za-z0-9_-]{22})?$")
    # Optional numeric video category; without one YouTube files the video under its default.
    youtube_category_id: str = Field("", pattern=r"^[0-9]{0,3}$")
    ai_mode: Literal["fixture", "live"] = "fixture"
    caption_provider: Literal["anthropic"] = "anthropic"
    review_provider: Literal["anthropic"] = "anthropic"
    vision_provider: Literal["openai"] = "openai"
    image_provider: Literal["runway", "openai"] = "runway"
    video_provider: Literal["runway", "disabled", "http"] = "runway"
    runway_api_key: SecretStr = SecretStr("")
    runway_api_version: str = "2024-11-06"
    runway_image_model: Literal["nano_banana_2.1", "gen4_image"] = "nano_banana_2.1"
    runway_video_model: Literal["veo3.1", "gen4.5"] = "veo3.1"
    runway_edit_model: Literal["aleph2"] = "aleph2"
    runway_audio_model: Literal["seed_audio"] = "seed_audio"
    runway_music_model: Literal["eleven_music_v2_5"] = "eleven_music_v2_5"
    runway_task_timeout_seconds: int = Field(default=3600, ge=60, le=86400)
    media_jobs_per_tick: int = Field(default=4, ge=1, le=20)
    # Automatic paid retries when generated media fails a quality review: corrected scenes per clip,
    # replacements in a row for a post held by the visual check, and delayed music rate-limit retries.
    # Each has its own bounded count. Music can switch once to Seed Audio after timeouts/exhaustion.
    # 0 turns off all automatic retries and model switching.
    media_auto_retries: int = Field(default=3, ge=0, le=10)
    video_provider_url: str = ""
    video_provider_key: SecretStr = SecretStr("")
    anthropic_api_key: SecretStr = SecretStr("")
    anthropic_model: str = "claude-opus-5-5"
    anthropic_api_version: str = "2026-10-21"
    anthropic_effort: Literal["high", "xhigh", "max"] = "xhigh"
    anthropic_max_tokens: int = Field(default=16000, ge=1024)
    openai_api_key: SecretStr = SecretStr("")
    openai_vision_model: str = "gpt-6-astra"
    openai_audio_review_model: str = "gpt-audio-1.5"
    openai_image_model: str = "gpt-image-2.5-sunburst-2026-09-08"
    openai_embedding_model: str = "text-embedding-3-small"
    # Settings → Usage reads billed costs from each provider's cost API. OpenAI needs an organization Admin
    # key. Claude costs are read with ANTHROPIC_API_KEY when it's an admin's personal key that isn't scoped to a
    # workspace; ANTHROPIC_ADMIN_KEY overrides it. The optional IDs keep other projects' or apps' spend out.
    openai_admin_key: SecretStr = SecretStr("")
    openai_cost_project_id: str = ""
    anthropic_admin_key: SecretStr = SecretStr("")
    anthropic_cost_api_key_id: str = ""
    usage_sync_hours: int = Field(default=6, ge=1, le=48)
    embedding_provider: Literal["hash", "openai"] = "hash"
    review_min_score: float = Field(default=0.9, ge=0, le=1)
    duplicate_threshold: float = Field(default=0.94, gt=0, le=1)
    duplicate_days: int = Field(default=30, ge=1)
    retry_max_attempts: int = Field(default=5, ge=1)
    retry_base_seconds: int = Field(default=60, ge=1)
    worker_interval_seconds: int = Field(default=15, ge=5)
    campaign_stagger_minutes: int = Field(default=20, ge=1)
    failure_pause_threshold: int = Field(default=3, ge=1)
    held_alert_threshold: int = Field(default=10, ge=1)
    expiry_alert_days: int = Field(default=14, ge=1)
    alert_slack_webhook: SecretStr = SecretStr("")
    alert_email_to: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = ""
    smtp_starttls: bool = True
    http_timeout_seconds: float = 30
    ai_timeout_seconds: float = 300
    max_upload_bytes: int = 250_000_000
    analytics_enabled: bool = False
    post_availability_enabled: bool = True
    post_availability_interval_hours: int = Field(default=6, ge=1, le=168)
    post_availability_batch_size: int = Field(default=20, ge=1, le=100)
    auto_advance: bool = True

    def __init__(self, **values):
        if "_env_file" not in values and os.environ.get("TUDELU_ENV_FILE"):
            values["_env_file"] = os.environ["TUDELU_ENV_FILE"]
        super().__init__(**values)

    @model_validator(mode="before")
    @classmethod
    def load_google_secrets(cls, values):
        from .cloud_secrets import resolve_references

        data = dict(values)
        secret_capable = {
            name: data[name]
            for name, field in cls.model_fields.items()
            if name in data and (field.annotation is SecretStr or name in OAUTH_CLIENT_ID_FIELDS)
        }
        resolved = resolve_references(
            secret_capable,
            backend=data.get("secret_backend", "none"),
            timeout=float(data.get("secret_timeout_seconds", 15)),
            credentials_file=data.get("google_application_credentials") or None,
        )
        return data | resolved

    @property
    def database_dsn(self):
        from sqlalchemy.engine import make_url

        url = make_url(self.database_url)
        if self.database_password.get_secret_value():
            if url.get_backend_name() != "postgresql":
                raise ValueError("DATABASE_PASSWORD requires a PostgreSQL DATABASE_URL")
            url = url.set(password=self.database_password.get_secret_value())
        return url

    @model_validator(mode="after")
    def secure_production(self):
        if set(self.live_platforms.split(",")) - set(PLATFORMS) - {""}:
            raise ValueError("Unknown LIVE_PLATFORMS entry")
        if self.environment == "production" or self.live_platforms:
            if self.auth_mode == "dev" or not self.session_secret.get_secret_value():
                raise ValueError("Production/live requires authentication and SESSION_SECRET")
            if not self.token_encryption_key.get_secret_value():
                raise ValueError("Production/live requires TOKEN_ENCRYPTION_KEY")
        if self.auth_mode == "crm":
            validate_crm_access(self.crm_access_url, self.crm_session_cookie)
        if self.auth_mode == "basic" and (
            not self.admin_username or not self.admin_password.get_secret_value()
        ):
            raise ValueError("Basic auth requires ADMIN_USERNAME and ADMIN_PASSWORD")
        if self.auth_mode == "proxy" and not self.proxy_auth_secret.get_secret_value():
            raise ValueError("Proxy authentication requires PROXY_AUTH_SECRET")
        return self

    def wants_live(self, platform: str, account=None) -> bool:
        if account is not None and account.live_enabled is not None:
            return account.live_enabled
        return platform in self.live_platforms.split(",")

    def paid_meta_token(self):
        return self.meta_ads_token.get_secret_value() or self.convention_meta_token.get_secret_value()

    def automates_posts(self, control=None) -> bool:
        if control is not None and control.automation_enabled is not None:
            return control.automation_enabled
        return self.auto_advance


class Profile(BaseModel):
    max_length: int = Field(gt=0)
    hashtag_limit: int = Field(ge=0)
    allow_links: bool = True
    allow_mentions: bool = False
    tone: str
    lead_in: str
    target_per_day: int = Field(default=1, ge=1)
    hard_cap: int = Field(default=3, ge=1)
    documented_daily_limit: int | None = None
    operational_ceiling: int = Field(default=10, ge=1)
    timezone: str = "America/New_York"
    windows: list[list[str]] = [["09:00", "17:00"]]
    minimum_spacing_minutes: int = Field(default=180, ge=15)
    promotional_ratio: float = Field(default=0.7, ge=0, le=1)
    image_formats: list[str] = ["image/jpeg", "image/png"]
    image_max_bytes: int = 5_000_000
    video_max_bytes: int = 100_000_000
    min_width: int = 320
    min_height: int = 320
    max_width: int = 1920
    image_min_ratio: float = 0.8
    image_max_ratio: float = 1.91
    video_min_ratio: float = 0.5625
    video_max_ratio: float = 1.777778
    min_duration: float = 3
    max_duration: float = 90
    max_assets: int = 1
    # Above 0 where the platform shows a title: the caption's first paragraph, within this many characters.
    title_length: int = Field(default=0, ge=0, le=100)
    image_width: int = Field(default=1080, ge=320, le=1920)
    image_height: int = Field(default=1080, ge=320, le=1920)
    video_width: int = Field(default=1280, ge=360, le=1920)
    video_height: int = Field(default=720, ge=360, le=1920)
    # Paid ad copy. ad_max_length caps the ad's text where it is shorter than an organic caption;
    # ad_preview_length is roughly what shows before "more"; ad_headline_length is 0 where the
    # ad format has no headline field we fill.
    ad_max_length: int | None = Field(default=None, gt=0)
    ad_preview_length: int | None = Field(default=None, gt=0)
    ad_headline_length: int = Field(default=0, ge=0)
    # Who sees ads on this network and how their text reads. Only the paid ad writer receives it.
    ad_guidance: str = Field(default="", max_length=1500)

    @model_validator(mode="after")
    def limits(self):
        from datetime import time
        from zoneinfo import ZoneInfo

        ZoneInfo(self.timezone)
        if self.hard_cap > self.operational_ceiling or self.target_per_day > self.hard_cap:
            raise ValueError("Target <= hard cap <= operational ceiling required")
        if self.documented_daily_limit and self.hard_cap >= self.documented_daily_limit:
            raise ValueError("Cap must be strictly below documented limit")
        if not self.windows or any(time.fromisoformat(a) >= time.fromisoformat(b) for a, b in self.windows):
            raise ValueError("Windows must be nonempty same-day start/end pairs")
        for kind in ("image", "video"):
            w, h = getattr(self, kind + "_width"), getattr(self, kind + "_height")
            if w > self.max_width or w < self.min_width or h < self.min_height or not (
                getattr(self, kind + "_min_ratio") <= w / h <= getattr(self, kind + "_max_ratio")
            ) or w % 2 or h % 2:
                raise ValueError("Generation dimensions must fit the platform envelope and be even")
        return self


def platform_profile(settings, platform, *, paid=False):
    """A platform's posting rules. YouTube is both a channel Studio posts to and an ad destination placed
    through Google Ads: paid=True gives the ad's rules."""
    from .ads.platforms import PAID_ONLY

    if platform in PLATFORMS and not (paid and platform in PAID_ONLY):
        return _configured_profiles(settings)[platform].model_copy(deep=True)
    from .ads.promotions.console import profile

    return profile(platform)


def profiles(settings: Settings) -> dict[str, Profile]:
    return {name: profile.model_copy(deep=True) for name, profile in _configured_profiles(settings).items()}


def _configured_profiles(settings):
    # Key the cache by content so edits take effect even when the file timestamp is unchanged.
    return _parse_profiles(settings.profiles_path.read_text(encoding="utf-8"))


@lru_cache(maxsize=4)
def _parse_profiles(document):
    raw = yaml.safe_load(document)
    result = {p: Profile.model_validate(raw[p]) for p in PLATFORMS}
    # These ceilings cannot be loosened via a YAML typo.
    ceilings = {"instagram": 49, "tiktok": 4, "x": 50, "linkedin": 10, "facebook": 10, "pinterest": 10,
                "youtube": 10}
    # Pinterest's API accepts 800-character descriptions; its own Pin editor stops at 500.
    lengths = {
        "instagram": 2200,
        "tiktok": 2200,
        "x": 280,
        "linkedin": 3000,
        "facebook": 5000,
        "pinterest": 500,
        "youtube": 5000,
    }
    max_assets = {"instagram": 10, "tiktok": 1, "x": 4, "linkedin": 9, "facebook": 1, "pinterest": 1,
                  "youtube": 1}
    for name, profile in result.items():
        formats = {"image/jpeg"} if name == "instagram" else {"image/jpeg", "image/png"}
        minimum = 360 if name == "tiktok" else 320
        # Pinterest takes images up to 20 MB, tall 2:3 Pins and videos of at least 4 seconds.
        image_bytes = 20_000_000 if name == "pinterest" else 5_000_000
        tallest = 0.5 if name == "pinterest" else 0.8
        shortest = 4 if name == "pinterest" else 3
        if (
            profile.hard_cap > ceilings[name]
            or profile.max_length > lengths[name]
            or profile.max_assets < 1
            or profile.max_assets > max_assets[name]
            or not set(profile.image_formats) <= formats
            or not 0 < profile.image_max_bytes <= image_bytes
            or not 0 < profile.video_max_bytes <= 100_000_000
            or profile.min_width < minimum
            or profile.min_height < minimum
            or not profile.min_width <= profile.max_width <= 1920
            or not tallest <= profile.image_min_ratio <= profile.image_max_ratio <= 1.91
            or not 0.5625 <= profile.video_min_ratio <= profile.video_max_ratio <= 1.777778
            or not shortest <= profile.min_duration <= profile.max_duration <= 90
            or profile.hashtag_limit > 30
            # A title only where the platform shows one, and a video-only platform takes no photos.
            or (profile.title_length > 0) != (name == "youtube")
            or (name in VIDEO_ONLY and profile.max_assets != 1)
            or (name == "youtube" and profile.image_formats)
        ):
            raise ValueError(f"{name}: exceeds verified conservative envelope")
    return result


@lru_cache
def get_settings():
    return Settings()
