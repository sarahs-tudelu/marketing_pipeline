# Configuration reference

Generated from `social/config.py` and `.env.example`. All variables are optional in offline development; blank values use defaults. Production/live startup requires authenticated administration, a session secret and an encryption key. Values are loaded from environment variables first, then the ignored local `.env`.

Actual client IDs, API keys, tokens, passwords and origin domains are deliberately unset. Version/model settings are pinned defaults, not credentials. `LIVE_PLATFORMS` is an explicit additional switch; missing connections still remain dry. Restart web and worker after changes.

For DigitalOcean, the ignored `.env` is generated from `deploy/droplet.env.example`. With `SECRET_BACKEND=google`, sensitive settings and OAuth client IDs accept `gsm://projects/PROJECT/secrets/NAME/versions/VERSION` references. ADC authenticates reads at startup; failed reads stop startup. `DATABASE_PASSWORD` is injected into a SQLAlchemy URL object, separate from the password-free `DATABASE_URL`. See [Droplet deployment](digitalocean.md) for the extra Compose variables and bootstrap credential file.

`TUDELU_ENV_FILE` is a process environment selector for the settings file (default `.env`); it is not a setting to place inside that file. Select `.env.local` for the offline demo. Compose additionally uses `LOCAL_ENV_FILE` to choose its development env file. The Droplet template uses `GCP_PROJECT_ID`, `GCP_ADC_HOST_PATH`, `TLS_EMAIL`, `ADMIN_ALLOWED_CIDRS` and `DATABASE_CA_HOST_DIR` for reference interpolation, credential/certificate mounts, HTTPS and source restrictions. Its database URL targets the existing DigitalOcean Managed PostgreSQL cluster with `sslmode=verify-full`.

| Environment variable | Default | Purpose / group note |
|---|---|---|
| `ENVIRONMENT` | `"development"` | Copy to .env locally. Never commit .env or put real secrets in this file. Every Settings variable is listed here; blank values use the documented default. Runtime: development or production. Production rejects missing login/encryption config. |
| `DATABASE_URL` | `"sqlite:///./data/social.db"` | Local SQLite. Compose overrides with PostgreSQL. URL-encode special password characters. |
| `DATABASE_PASSWORD` | `(unset secret)` | Optional PostgreSQL password kept separate from DATABASE_URL. Supports gsm:// references. |
| `SECRET_BACKEND` | `"none"` | none for local development; google resolves gsm:// references in sensitive settings. |
| `SECRET_TIMEOUT_SECONDS` | `15` | Secret Manager reads are bounded; failed/missing references stop startup. |
| `GOOGLE_APPLICATION_CREDENTIALS` | `(unset)` | Optional ADC JSON / Workload Identity Federation configuration path. Docker mounts it read-only. |
| `APP_BASE_URL` | `(unset)` | Create later: https://social.[company-domain] (no trailing slash). |
| `MEDIA_BASE_URL` | `(unset)` | Create later: https://media.[company-domain] (public, read-only media origin). |
| `LIVE_PLATFORMS` | `(unset)` | Explicit live opt-in: comma-separated linkedin,instagram,facebook,x,tiktok,pinterest,youtube; empty = all dry. |
| `PROFILES_PATH` | `config/platforms.yaml` | Versioned platform profiles and initial facts (admin saves immutable DB versions). |
| `FACTS_PATH` | `config/facts.seed.yaml` | Related configuration in the group above. |
| `STORAGE_BACKEND` | `"local"` | local or s3. Original bytes, including C2PA/IPTC, are kept unchanged. |
| `MEDIA_DIR` | `data/media` | Related configuration in the group above. |
| `WATCH_DIR` | `data/inbox` | Drop media then a JSON manifest here; see README for the manifest format. |
| `GOOGLE_DRIVE_CREDENTIALS_FILE` | `(unset)` | Optional Drive credentials file; defaults to GOOGLE_APPLICATION_CREDENTIALS / ADC. |
| `GOOGLE_DRIVE_CREDENTIALS_JSON` | `(unset secret)` | Optional service-account JSON, preferably a gsm:// Secret Manager reference; takes precedence over the file. |
| `GOOGLE_DRIVE_POLL_SECONDS` | `300` | Delay after a completed Drive scan. Configure the folder and rights in Asset library. |
| `GOOGLE_DRIVE_BATCH_SIZE` | `10` | Maximum Drive entries processed per background batch; pagination resumes automatically. |
| `S3_BUCKET` | `(unset)` | S3-compatible bucket name. Droplet deployment can serve a private Spaces bucket through MEDIA_BASE_URL. |
| `S3_ENDPOINT_URL` | `(unset)` | Regional S3 API origin, e.g. https://nyc3.digitaloceanspaces.com (not a bucket/CDN URL). |
| `S3_REGION` | `"us-east-1"` | Bucket region, e.g. nyc3 for Spaces. |
| `AWS_ACCESS_KEY_ID` | `(unset secret)` | Spaces access key ID; accepts a gsm:// reference with SECRET_BACKEND=google. |
| `AWS_SECRET_ACCESS_KEY` | `(unset secret)` | Spaces secret key; accepts a gsm:// reference with SECRET_BACKEND=google. |
| `TOKEN_ENCRYPTION_KEY` | `(unset secret)` | Required for storing tokens: Fernet key, or comma-separated new,old keys during rotation. |
| `SESSION_SECRET` | `(unset secret)` | Required for production/live: random 32+ byte session signing secret. |
| `AUTH_MODE` | `"dev"` | dev = loopback only. basic = internal/VPN. proxy = trusted SSO proxy. crm = verify CRM session and Social Studio role on each request. |
| `ADMIN_USERNAME` | `(unset)` | Related configuration in the group above. |
| `ADMIN_PASSWORD` | `(unset secret)` | Related configuration in the group above. |
| `CRM_ACCESS_URL` | `(unset)` | Full HTTPS URL of the CRM API's `/auth/social-studio/access` route, including its API prefix. |
| `CRM_SESSION_COOKIE` | `"TUDELU_TOKEN"` | CRM session cookie name for this environment. |
| `PROXY_AUTH_SECRET` | `(unset secret)` | Proxy must strip incoming auth headers and set X-Authenticated-User and X-Tudelu-Proxy-Secret. |
| `META_API_VERSION` | `"v26.0"` | Verified/pinned platform API versions; review docs before updating. |
| `ADS_ENABLED` | `false` | Paid media uses Studio storage and accounts. Enable reads, writes and weekly AI independently. |
| `META_ADS_TOKEN` | `(unset secret)` | Dedicated Meta Marketing API access token for paid reporting, budget changes and convention flights. |
| `LINKEDIN_ADS_CLIENT_ID` | `(unset)` | LinkedIn Advertising app credentials for member consent in Ads optimizer. |
| `LINKEDIN_ADS_CLIENT_SECRET` | `(unset secret)` | Advertising app secret used to exchange the member authorization code and renew access. |
| `GOOGLE_ADS_CLIENT_ID` | `(unset)` | Web OAuth client in the Google Cloud project approved for Google Ads and YouTube Ads. |
| `GOOGLE_ADS_CLIENT_SECRET` | `(unset secret)` | Secret for the Google Ads web OAuth client. |
| `GOOGLE_ADS_LOGIN_CUSTOMER_ID` | `(unset)` | Optional 10-digit Google Ads manager customer ID, without hyphens. |
| `MICROSOFT_ADS_CLIENT_ID` | `(unset)` | Microsoft Entra application ID for Microsoft Advertising. |
| `MICROSOFT_ADS_CLIENT_SECRET` | `(unset secret)` | Microsoft Entra application client secret value. |
| `MICROSOFT_ADS_DEVELOPER_TOKEN` | `(unset secret)` | Production token from the Microsoft Advertising Developer Portal. |
| `REDDIT_ADS_CLIENT_ID` | `(unset)` | Reddit Ads Manager developer application ID. |
| `REDDIT_ADS_CLIENT_SECRET` | `(unset secret)` | Secret for the Reddit Ads developer application. |
| `REDDIT_ADS_USER_AGENT` | `(unset)` | Descriptive Reddit application user agent including version and Reddit username. |
| `REDDIT_ADS_PROFILE` | `u/tudelu_ny` | Reddit profile that experiment ads and winning ads are posted as: a `u/` username or a `t2_` ID. Business Manager must list it under the ad account's profiles. |
| `OPENAI_ADS_API_KEY` | `(unset secret)` | Account-scoped Advertiser API key generated in OpenAI Ads Manager. |
| `ADS_WRITES_ENABLED` | `false` | Permit provider mutations that pass the saved budget policy and rollout checks. |
| `META_PROMOTIONS_ENABLED` | `false` | Allow signed-in admins to prepare, start and pause core Meta ads, and enable automatic rules for Facebook or Instagram. |
| `POST_PROMOTIONS_ENABLED` | `false` | Allow per-platform rules to promote published Studio posts at the selected line's existing daily budget. Set on web and worker. [Automatic promotion setup](go-live-testing.md#automatically-promote-studio-posts) |
| `ADS_AGENT_ENABLED` | `false` | Enable the weekly live AI review of budget proposals and creative ideas. The agent can commission new media and guide the next campaign batch. |
| `ADS_LINKEDIN_TOKEN` | `(unset secret)` | Optional pre-issued advertising bearer token. Takes precedence over member consent. |
| `ADS_TIKTOK_TOKEN` | `(unset secret)` | Advertiser-authorized TikTok Business API token. Trending hashtags require access to the Discovery endpoint. |
| `ADS_TIKTOK_TREND_ADVERTISER_ID` | `(unset)` | Advertiser ID for the US trending hashtag feed. Defaults to a registered TikTok line's advertiser. |
| `META_AD_LIBRARY_TOKEN` | `(unset secret)` | Optional token with Meta Ad Library API access for external headline research. Connected-account ad performance uses the existing Meta Ads credential. |
| `ADS_META_TREND_COUNTRY` | `IE` | Two-letter market for the Ad Library search. Ireland is the default English-language EU market. |
| `ADS_META_TREND_TERMS` | `operable partitions,flexible space,pergola` | Comma-separated Ad Library search terms. |
| `ADS_TIKTOK_IDENTITY_ID` | `(unset)` | Identity authorized on the TikTok advertiser account for approved creative. |
| `ADS_PINTEREST_TOKEN` | `(unset secret)` | Related configuration in the group above. |
| `ADS_PREDICTHQ_TOKEN` | `(unset secret)` | Related configuration in the group above. |
| `ADS_CRM_FEED_URL` | `(unset)` | Related configuration in the group above. |
| `ADS_CRM_FEED_TOKEN` | `(unset secret)` | Related configuration in the group above. |
| `WEBSITE_EVENTS_TOKEN` | `(unset secret)` | Shared with the tudelu.com server to authenticate website outcomes. Use a dedicated random value of at least 32 characters. |
| `ADS_AGENT_MODEL` | `"claude-opus-5-5"` | Related configuration in the group above. |
| `ADS_WEB_DOMAINS` | `"constructiondive.com,agc.org,aia.org"` | Related configuration in the group above. |
| `ADS_OFFICIAL_SOURCES` | `"{}"` | Related configuration in the group above. |
| `ADS_TIKTOK_VERSION` | `"v1.3"` | Related configuration in the group above. |
| `ADS_X_VERSION` | `"12"` | Related configuration in the group above. |
| `ADS_PINTEREST_VERSION` | `"v5"` | Related configuration in the group above. |
| `META_APP_ID` | `(unset)` | Optional Meta App ID. Not used for publishing: Facebook videos upload as Reels with the Page token. |
| `LINKEDIN_API_VERSION` | `"202609"` | Related configuration in the group above. |
| `X_API_VERSION` | `"2"` | Related configuration in the group above. |
| `TIKTOK_API_VERSION` | `"v2"` | Related configuration in the group above. |
| `META_SYSTEM_USER_TOKEN` | `(unset secret)` | Automatically validated/imported at web and worker startup when all three values are set. |
| `META_PAGE_ID` | `(unset)` | Related configuration in the group above. |
| `CONVENTION_DAILY_SCAN` | `false` | Refresh official construction and interior design calendars daily in the worker. |
| `CONVENTION_META_ACCOUNT_ID` | `(unset)` | Numeric Meta USD ad account and active awareness campaign with ad-set budgets for convention ads. |
| `CONVENTION_META_CAMPAIGN_ID` | `(unset)` | Related configuration in the group above. |
| `CONVENTION_META_TOKEN` | `(unset secret)` | Legacy dedicated paid token used when META_ADS_TOKEN is empty. |
| `INSTAGRAM_USER_ID` | `(unset)` | Related configuration in the group above. |
| `LINKEDIN_CLIENT_ID` | `(unset)` | Three-legged LinkedIn OAuth. Organization numeric ID, not a member ID. OAuth client IDs also accept gsm:// references with SECRET_BACKEND=google. |
| `LINKEDIN_CLIENT_SECRET` | `(unset secret)` | Related configuration in the group above. |
| `LINKEDIN_ORGANIZATION_ID` | `(unset)` | Related configuration in the group above. |
| `X_CLIENT_ID` | `(unset)` | Shared X OAuth 2.0 PKCE app for publishing and advertising. Authorize X Ads in Connections & CRM to grant `ads.read` and `ads.write`. Accepts a literal value or a gsm:// reference with SECRET_BACKEND=google. |
| `X_CLIENT_SECRET` | `(unset secret)` | Related configuration in the group above. |
| `X_INCLUDE_LINKS` | `false` | Keep links off unless desired; current billing must be checked in the X Console. |
| `TIKTOK_CLIENT_ID` | `(unset)` | TikTok calls the client ID a client_key. Only inbox upload is implemented. Client ID accepts a literal value or a gsm:// reference with SECRET_BACKEND=google. |
| `TIKTOK_CLIENT_SECRET` | `(unset secret)` | Related configuration in the group above. |
| `TIKTOK_VERIFIED_URL_PREFIX` | `(unset)` | Optional verified HTTPS domain/prefix; required when transfer=url. |
| `TIKTOK_TRANSFER` | `"file"` | file or url. File upload works without verified public media prefix. |
| `TIKTOK_MANUAL_ASSIGNEE` | `"Tudelu social owner"` | Named internal owner mentioned in the completion alert. |
| `PINTEREST_CLIENT_ID` | `(unset)` | Pinterest app ID for OAuth. Pinterest posts only real photos and videos imported from Google Drive. Accepts a literal value or a gsm:// reference with SECRET_BACKEND=google. |
| `PINTEREST_CLIENT_SECRET` | `(unset secret)` | Related configuration in the group above. |
| `PINTEREST_BOARD_ID` | `(unset)` | Numeric ID of the board Pins are saved to. Connecting checks that the connected account owns it. |
| `YOUTUBE_CLIENT_ID` | `(unset)` | Google OAuth web client for posting videos to the YouTube channel (YouTube Data API v3). Register exactly APP_BASE_URL/oauth/youtube/callback. The Google Ads client may be reused; the sign-in and its permissions are separate. Accepts a literal value or a gsm:// reference with SECRET_BACKEND=google. |
| `YOUTUBE_CLIENT_SECRET` | `(unset secret)` | Related configuration in the group above. |
| `YOUTUBE_CHANNEL_ID` | `(unset)` | Optional channel ID (UC...). When set, connecting refuses any other channel. |
| `YOUTUBE_CATEGORY_ID` | `(unset)` | Optional numeric YouTube category for uploads, such as 26 (Howto & Style). Blank uses YouTube's default. |
| `AI_MODE` | `"fixture"` | fixture = offline deterministic demo; live = actual AI calls with configured keys. |
| `CAPTION_PROVIDER` | `"anthropic"` | Provider choices requested by Tudelu. These interfaces can be replaced independently. |
| `REVIEW_PROVIDER` | `"anthropic"` | Related configuration in the group above. |
| `VISION_PROVIDER` | `"openai"` | Related configuration in the group above. |
| `IMAGE_PROVIDER` | `"runway"` | Related configuration in the group above. |
| `VIDEO_PROVIDER` | `"runway"` | Runway is the default video provider. http retains the legacy neutral gateway contract. |
| `RUNWAY_API_KEY` | `(unset secret)` | Runway media generation; paste a Runway API key here (or a gsm:// reference). |
| `RUNWAY_API_VERSION` | `"2024-11-06"` | Official Runway API version and supported model identifiers. |
| `RUNWAY_IMAGE_MODEL` | `"nano_banana_2.1"` | Related configuration in the group above. |
| `RUNWAY_VIDEO_MODEL` | `"veo3.1"` | Related configuration in the group above. |
| `RUNWAY_EDIT_MODEL` | `"aleph2"` | Related configuration in the group above. |
| `RUNWAY_AUDIO_MODEL` | `"seed_audio"` | Related configuration in the group above. |
| `RUNWAY_MUSIC_MODEL` | `"eleven_music_v2_5"` | Full-length instrumental soundtracks for videos (Runway text_to_music, billed per requested second). |
| `RUNWAY_TASK_TIMEOUT_SECONDS` | `3600` | Maximum saved-task wait and number of background jobs advanced per worker tick. |
| `MEDIA_JOBS_PER_TICK` | `4` | Related configuration in the group above. |
| `MEDIA_AUTO_RETRIES` | `3` | Separate retry limits for corrected scenes, held-post media replacements and delayed music rate-limit failures. Video music switches once to Runway Seed Audio after a provider generation timeout or exhausted rate-limit retries. `0` disables automatic retries and model switching. See [recovery](runway.md#recovery). |
| `VIDEO_PROVIDER_URL` | `(unset)` | Related configuration in the group above. |
| `VIDEO_PROVIDER_KEY` | `(unset secret)` | Related configuration in the group above. |
| `ANTHROPIC_API_KEY` | `(unset secret)` | Claude captions + independent fact/brand review. xhigh maps the requested extra effort. |
| `ANTHROPIC_MODEL` | `"claude-opus-5-5"` | Related configuration in the group above. |
| `ANTHROPIC_API_VERSION` | `"2026-10-21"` | Related configuration in the group above. |
| `ANTHROPIC_EFFORT` | `"xhigh"` | Related configuration in the group above. |
| `ANTHROPIC_MAX_TOKENS` | `16000` | Includes thinking and answer. Incomplete results are held, never accepted silently. |
| `OPENAI_API_KEY` | `(unset secret)` | OpenAI API key (a ChatGPT subscription alone is not an API credential). |
| `OPENAI_VISION_MODEL` | `"gpt-6-astra"` | Related configuration in the group above. |
| `OPENAI_AUDIO_REVIEW_MODEL` | `"gpt-audio-1.5"` | Full-track listening/transcription for the audio review gate; uses OPENAI_API_KEY. |
| `OPENAI_IMAGE_MODEL` | `"gpt-image-2.5-sunburst-2026-09-08"` | Related configuration in the group above. |
| `OPENAI_EMBEDDING_MODEL` | `"text-embedding-3-small"` | Related configuration in the group above. |
| `OPENAI_ADMIN_KEY` | `(unset secret)` | Organization Admin key (`sk-admin-…`) for billed OpenAI costs in Settings → Usage & costs. See [usage](usage.md). |
| `OPENAI_COST_PROJECT_ID` | `(unset)` | Counts only this OpenAI project (`proj_…`); unset reads the whole organization. |
| `ANTHROPIC_ADMIN_KEY` | `(unset secret)` | Optional. Claude costs are read with `ANTHROPIC_API_KEY` when it's an admin's personal key not scoped to a workspace; this Admin API key (`sk-ant-admin…`) overrides it. |
| `ANTHROPIC_COST_API_KEY_ID` | `(unset)` | Counts only this Anthropic API key (`apikey_…`); unset reads the whole organization. |
| `USAGE_SYNC_HOURS` | `6` | Hours between reads of the providers' billed costs (1–48). **Refresh billed costs** reads them at once. |
| `EMBEDDING_PROVIDER` | `"hash"` | hash = offline similarity fixture; openai required for live publishing. |
| `REVIEW_MIN_SCORE` | `0.9` | Independent reviewer acceptance and duplicate similarity thresholds (0..1). |
| `DUPLICATE_THRESHOLD` | `0.94` | Related configuration in the group above. |
| `DUPLICATE_DAYS` | `30` | Related configuration in the group above. |
| `RETRY_MAX_ATTEMPTS` | `5` | Durable delayed retries. Policy/validation/ambiguous public-write errors are terminal. |
| `RETRY_BASE_SECONDS` | `60` | Related configuration in the group above. |
| `WORKER_INTERVAL_SECONDS` | `15` | Single APScheduler worker, durable DB state. Polling does not create per-post memory jobs. |
| `CAMPAIGN_STAGGER_MINUTES` | `20` | Related configuration in the group above. |
| `FAILURE_PAUSE_THRESHOLD` | `3` | Related configuration in the group above. |
| `HELD_ALERT_THRESHOLD` | `10` | Related configuration in the group above. |
| `EXPIRY_ALERT_DAYS` | `14` | Related configuration in the group above. |
| `ALERT_SLACK_WEBHOOK` | `(unset secret)` | Optional alert channels; empty means local admin/log outbox only. |
| `ALERT_EMAIL_TO` | `(unset)` | Related configuration in the group above. |
| `SMTP_HOST` | `(unset)` | Related configuration in the group above. |
| `SMTP_PORT` | `587` | Related configuration in the group above. |
| `SMTP_USERNAME` | `(unset)` | Related configuration in the group above. |
| `SMTP_PASSWORD` | `(unset secret)` | Related configuration in the group above. |
| `SMTP_FROM` | `(unset)` | Related configuration in the group above. |
| `SMTP_STARTTLS` | `true` | Related configuration in the group above. |
| `HTTP_TIMEOUT_SECONDS` | `30` | Network/AI timeouts and maximum ingestion size (bytes). |
| `AI_TIMEOUT_SECONDS` | `300` | Related configuration in the group above. |
| `MAX_UPLOAD_BYTES` | `250000000` | Maximum original media size for uploads, Google Drive imports, bucket imports and Runway downloads (250 MB). Publishing renditions must still fit each platform's limits. |
| `ANALYTICS_ENABLED` | `false` | Phase 2 read-only metrics. TikTok needs reconnect with video.list; Meta insights scopes required. |
| `AUTO_ADVANCE` | `true` | Advance drafts through generation, gate and scheduling on worker ticks. |
| `POSTGRES_PASSWORD` | (unset secret) | Compose-only PostgreSQL password; use a random alphanumeric value. |

## Platform profile fields

`PROFILES_PATH` is YAML keyed by `linkedin`, `instagram`, `facebook`, `x`, `tiktok`, `pinterest`, `youtube`. The following defaults apply unless a platform overrides them. Required fields have no default. Caps, caption length, asset counts and supported media envelopes are validated against conservative code ceilings; lower limits are configurable. Expanding the supported format envelope requires another official-documentation review.

| Field | Default |
|---|---|
| `max_length` | `required` |
| `hashtag_limit` | `required` |
| `allow_links` | `true` |
| `allow_mentions` | `false` |
| `tone` | `required` |
| `lead_in` | `required` |
| `target_per_day` | `1` |
| `hard_cap` | `3` |
| `documented_daily_limit` | `null` |
| `operational_ceiling` | `10` |
| `timezone` | `"America/New_York"` |
| `windows` | `[["09:00", "17:00"]]` |
| `minimum_spacing_minutes` | `180` |
| `promotional_ratio` | `0.7` |
| `image_formats` | `["image/jpeg", "image/png"]` |
| `image_max_bytes` | `5000000` |
| `video_max_bytes` | `100000000` |
| `min_width` | `320` |
| `min_height` | `320` |
| `max_width` | `1920` |
| `image_min_ratio` | `0.8` |
| `image_max_ratio` | `1.91` |
| `video_min_ratio` | `0.5625` |
| `video_max_ratio` | `1.777778` |
| `min_duration` | `3` |
| `max_duration` | `90` |
| `max_assets` | `1` |
| `title_length` | `0` |
| `image_width` | `1080` |
| `image_height` | `1080` |
| `video_width` | `1280` |
| `video_height` | `720` |
| `ad_max_length` | `null` |
| `ad_preview_length` | `null` |
| `ad_headline_length` | `0` |
| `ad_guidance` | `""` |

The `ad_` fields shape paid ad copy only: its text limit where shorter than a caption, roughly how much shows before "more", the headline limit (0 for none) and the network's ad guidance. See [Ad text guidelines](ad-copy-guidelines.md).

Windows are same-day local clock pairs such as `[[09:00, 12:00], [14:00, 17:00]]`; quote time values in YAML. Overnight windows must be split into same-day ranges. Use IANA time zones. Targets are calendar-day preferences; hard caps use rolling 24-hour windows. Promotional mix uses a seven-day trailing history rounded up for small samples.

Default hard caps: LinkedIn 3, Instagram 5, Facebook 3, X 3, TikTok 3, Pinterest 3, YouTube 2. All targets are 1/day. Platform YAML overrides include Instagram JPEG-only images, TikTok 360-pixel minimum width/height, image-only carousel counts, YouTube's 100-character `title_length` (the caption's first paragraph is the video title; only YouTube sets it) with one video and no photos, and distinct platform lead-ins. Native account-specific limits may be lower and always take precedence.

## Provider gateway and credentials

Claude uses official Messages with adaptive thinking and `output_config.effort=xhigh`. Runway uses official asynchronous image/video/audio tasks. OpenAI provides Responses vision, Chat Completions audio listening and embeddings; legacy image generation remains optional. `OPENAI_AUDIO_REVIEW_MODEL` defaults to `gpt-audio-1.5` and uses `OPENAI_API_KEY`. Claude independently reviews the complete audio transcript against active approved facts. `AI_MODE=fixture` is offline; live publication additionally requires live AI checks and semantic embeddings. Media Studio workflows and job recovery are in `docs/runway.md`; connection steps are in `README.md`.

Meta credentials are automatically validated/imported from the three configured environment values at web/worker startup, or entered through Connections; all persisted tokens and live response checkpoints use Fernet encryption. X, LinkedIn, TikTok and Pinterest tokens come from OAuth callbacks. Do not place access/refresh tokens in the YAML profiles or facts files. Secret rotation accepts comma-separated Fernet keys, newest first; run `tudelu rotate-tokens` before removing an old key.
