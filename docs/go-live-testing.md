# Testing the live site after deployment

Turn things on in four stages. Each stage is safe on its own, and you can stop after any of them. In the Ads Optimizer, the **Get the optimizer ready** checklist on **Overview** shows which advertising steps are done.

The Droplet reads `.env` only when the containers are recreated: `docker compose -f compose.droplet.yaml --env-file .env up -d --no-deps --force-recreate web worker`. A plain `restart` keeps the old values. Every secret value must be a `gsm://projects/…/secrets/…/versions/N` reference; `scripts/check_droplet_config.py` rejects pasted keys.

## Stage 1: the site runs, nothing is published or spent

Keep these defaults: `LIVE_PLATFORMS=` (empty, so every platform is simulated), `AI_MODE=fixture`, `ANALYTICS_ENABLED=false`, and `ADS_ENABLED`, `ADS_WRITES_ENABLED` and `ADS_AGENT_ENABLED` all `false`.

1. Check the configuration inside the container: `docker compose -f compose.droplet.yaml --env-file .env run --rm --no-deps web python scripts/check_droplet_config.py --environment --check-adc-file --check-ca-files`. It checks the HTTPS origins, sign-in mode, database TLS, `gsm://` references and file permissions. It does not check that the secrets exist, OAuth callbacks, `LIVE_PLATFORMS` or the `ADS_*` flags.
2. Run the migrations (`run --rm --no-deps migrate`), then `up -d`.
3. The template `deploy/droplet.env.example` prefills `gsm://` references for the Anthropic, OpenAI and OpenAI admin keys. Every non-empty reference is read at startup, so create those secrets first or blank the lines.
4. Sign in. With `AUTH_MODE=basic`, the site only answers from `ADMIN_ALLOWED_CIDRS`, including the OAuth callbacks.
5. **Automation & connections → Automatic posts**: turn automatic posts off while you test.
6. **Approved facts**: save a `demo_only: false` sheet. In `tudelu-2026-11-17-builder-v2`, five facts expired on 2026-11-24, two expire on 2026-12-04 and the other 33 expire on 2026-12-17. Posts that cite expired facts are held when they're delivered, so save a version with new dates before testing.
7. **Asset library**: upload the Tudelu logo (tick **This is the Tudelu logo**) and the ambient tracks, then set up **Automatic Google Drive imports**.
8. Create a post with **New post from an idea**, approve it and check that it appears under **Published posts → Simulated posts**.

## Stage 2: real posting

1. Set `AI_MODE=live`, `EMBEDDING_PROVIDER=openai` and the `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and `RUNWAY_API_KEY` secrets. Live AI costs money; **Usage & costs** tracks it.
2. Register these callback URLs on each platform's developer app, using `APP_BASE_URL` plus the path:

   | Platform | Callback | Notes |
   | --- | --- | --- |
   | LinkedIn | `/oauth/linkedin/callback` | Without Marketing Developer Platform approval, LinkedIn issues no refresh token, so you'll be asked to reconnect. |
   | X | `/oauth/x/callback` | Needs prepaid API credits. |
   | TikTok | `/oauth/tiktok/callback` | Studio also asks for `video.list` while `POST_AVAILABILITY_ENABLED` or `ANALYTICS_ENABLED` is on; the app must be granted it. Posts go to the TikTok inbox for someone to finish. |
   | Pinterest | `/oauth/pinterest/callback` | Real Google Drive media only. Trial-access Pins are visible only to you. |
   | YouTube | `/oauth/youtube/callback` | A Google OAuth web client with the YouTube Data API v3 enabled. Separate from the Google Ads sign-in, though the same client can hold both redirect addresses. Publish the consent screen: in Testing, Google ends the sign-in after seven days. |
   | Meta | none | Use **Connect with System User** with `META_SYSTEM_USER_TOKEN`, `META_PAGE_ID` and `INSTAGRAM_USER_ID`. |

   The Droplet template has no `PINTEREST_*` lines, so copy them from `.env.example`. It has the `YOUTUBE_*` lines.
3. **Automation & connections**: connect each account. Connecting doesn't publish anything.
4. Choose **Enable live posting** for one platform. Posts that were already scheduled stay simulated, so create a new post. **Stop all publishing** stops everything.
5. Set `ANALYTICS_ENABLED=true` so **Post performance** in Social Studio collects views and interactions once a day.

## Stage 3: the Ads Optimizer reads spend and leads

The Optimizer only recommends at this stage. Nothing changes on the ad platforms.

1. Set `ADS_ENABLED=true` and the advertising credentials for each network you'll register:
   - Meta: `META_ADS_TOKEN` with `ads_management`.
   - For LinkedIn, set `LINKEDIN_ADS_CLIENT_ID` and `LINKEDIN_ADS_CLIENT_SECRET`. In the LinkedIn Developer Portal, open the advertising app, check **Products → Advertising API**, and add the full Studio HTTPS URL ending in `/oauth/linkedin_ads/callback` under **Auth → Authorized redirect URLs**. Under **Ads Optimizer → Connections & CRM → LinkedIn Advertising**, choose **Authorize sponsored posts** for rewritten ad captions. The member needs ad creation access to the account, a Page role such as Direct Sponsored Content Poster, and the app's `w_organization_social` permission. **Authorize LinkedIn Advertising** requests the base ad and reporting scopes. [LinkedIn image ad permissions](https://learn.microsoft.com/en-us/linkedin/marketing/integrations/ads/advertising-targeting/version/image-ads-integrations)
   - For X, use the existing Studio app with X Ads API Standard Access. In **Connections & CRM**, select **Authorize X Ads** and sign in as the connected X user with access to the advertiser. Studio requests `ads.read` and `ads.write` alongside its publishing permissions and renews the shared user token. The registered callback remains `/oauth/x/callback`. [X Ads API authentication](https://docs.x.com/x-ads-api/fundamentals/making-authenticated-requests)
   - TikTok: `ADS_TIKTOK_TOKEN` and `ADS_TIKTOK_IDENTITY_ID`.
   - Pinterest: `ADS_PINTEREST_TOKEN`. The organic login has no ads scopes.
   - For Google Ads, YouTube Ads, Microsoft Advertising, ChatGPT Ads and Reddit Ads, use the [developer console setup guide](ad-platform-setup.md).

   Copy the variables the Droplet template is missing (`ADS_TIKTOK_*`, `ADS_PINTEREST_TOKEN`, `ADS_CRM_FEED_*`, `ADS_PREDICTHQ_TOKEN`) from `.env.example`.
2. Create the Studio campaigns. An advertising line runs ads from all of them, or only from those you tick when registering it. Change a line's campaigns later under **Change campaigns**, without registering it again.
3. **Ads Optimizer → Advertising lines → Register an advertising line**: enter each existing ad set, campaign or line item with its current daily budget. On X, enter the line item for reporting and its campaign for budgeting. On every other network, the reporting and budget IDs are the same; on Meta both are the ad set ID, which differs from the ad account ID.
4. **Connections & CRM → Qualified leads from Tudelu CRM**: choose the stages Sales counts as qualified. A session import covers through yesterday. Weekly runs without anyone signed in need `ADS_CRM_FEED_URL` and `ADS_CRM_FEED_TOKEN`.
5. **Monthly budget → Edit budget and rollout**: set the amounts (see [Choosing the budget](#choosing-the-budget)) and keep **Recommend only**.
6. Choose **Refresh provider metrics**, then **Calculate allocation**, then **Run weekly analysis**. **Overview** now draws each platform's performance, and **Monthly budget** shows the month's pacing. For two weeks, enter **Your daily budget** beside each proposal so you can compare your choices with the Optimizer's.
7. Once ads are running, check **Promotions → Content by platform**. Each running ad appears in the row of the content it shows, under its platform, including ads made in an ads manager. Choose **Website clicks** and compare one ad's figure for a completed day with the platform's outbound clicks (Meta), link clicks (X), landing page clicks (LinkedIn) or clicks less calls and directions (Google, in the click type segment). Filter to **Running now** and compare the list with each platform's ads manager. Compare one ad's spend, impressions and clicks for a completed day. Open **Why an ad might be missing** and check that each ad account is read through yesterday, that its running ads were listed, and that the per-ad results explain most of the line spend.
8. Optional: a target cost per qualified lead under **Monthly budget → Edit budget and rollout**, and `ADS_AGENT_ENABLED=true` (needs `AI_MODE=live`) for the Claude weekly review.

## Promote a Facebook or Instagram post from Studio

For an existing core Meta ad set, set `META_PROMOTIONS_ENABLED=true` in the authenticated Studio environment and apply it to web and worker during your release. Use a Meta system-user token in `META_ADS_TOKEN` with `ads_management` and access to the ad account and the Facebook Page or linked Instagram account. Ad-only video uploads use the configured public HTTPS `MEDIA_BASE_URL`. Live paid review requires `AI_MODE=live`, an active line and a funded core budget. The optimizer can stay in **Recommend only** with `ADS_WRITES_ENABLED=false`. Enable `ADS_ENABLED=true` if you also want reporting.

1. Under **Ads Optimizer → Ad drafts**, assign the post to the matching line and choose **Review for paid use**. An already reviewed post can go straight to preparation.
2. Click **Prepare paused ad**. Studio transfers the reviewed image or video for ad-only posts, or uses the published post for an eligible organic promotion. If Meta is processing a video, click the same button again after a moment. Studio saves the video ID between attempts.
3. Check the ad set and daily budget, then click **Start Meta ad** to authorize delivery. Meta reviews the ad and determines when it serves. **Refresh Meta status** shows its current delivery state. **Pause Meta ad** stops this individual ad.

Studio checks the native ad set budget before preparation and launch. The displayed daily budget is shared by the ads in that set. These controls apply to a registered core line and do not create a new ad set or change its budget. [Meta video uploads](https://developers.facebook.com/docs/marketing-api/reference/ad-account/advideos/) · [Meta ad status](https://developers.facebook.com/docs/marketing-api/reference/adgroup/)

## Automatically promote Studio posts

For automatic launch on Google Ads, YouTube Ads, Microsoft Advertising, ChatGPT Ads and Reddit Ads, use the destination-specific setup and account requirements. [Launch ads from Studio posts](ad-platform-setup.md#automatically-launch-ads-from-studio-posts)

1. Apply the release migration (`alembic upgrade head`). Set `POST_PROMOTIONS_ENABLED=true` and `AI_MODE=live` for the authenticated web and worker services. For Facebook and Instagram, an existing `META_PROMOTIONS_ENABLED=true` also permits an explicit rule. The budget optimizer can stay in **Recommend only**.
2. Under **Ads Optimizer → Advertising lines**, register an active core destination with the intended audience and current daily budget. Fund the monthly core budget in **Monthly budget**. One destination per source platform takes posts from the Studio campaigns its line runs: all of them, unless you limited the line. Facebook and Instagram can select the same registered Meta ad set by saving a rule for each source. That set controls placements, shares one budget and receives the CRM attribution.
3. Open **Automatic promotion**. Choose **New posts and current candidates** to include new live posts and current measured candidates aged 3–7 days. Choose **All eligible posts, including older posts** to include your published library regardless of age or engagement history. Both options accept new posts without a call to action. **Measured candidates only** uses the existing candidate list and needs live analytics. Studio skips simulated posts, ineligible sources and manually managed promotions on that destination.
4. Choose **Write a paid caption**, **Use the published caption**, or **Run both captions as separate ads**. Add optional direction for the writer, then choose **Enable or update automatic promotion**. Each rewritten caption gets its own Studio ad draft with the source media and facts. Comparison creates two ads within one shared daily budget. The advertiser determines how much delivery each receives.
5. The worker checks every five minutes. **Pending promotions** shows the source post, paid caption, advertiser ad ID and launch result. Use those IDs to compare the two captions in the advertiser's reporting. **Launched** means the provider confirmed an active ad configuration. Delivery also depends on the provider's review and parent campaign. Open a held draft to correct it, then choose **Recheck after correction**. After an unconfirmed send, Studio looks up the ad by its provider ID or, on Meta, its creative and ad set. An unconfirmed send on another network without a returned ID requires checking the advertiser account.

Rewritten paid creatives support one reviewed image or video. For LinkedIn, X and Pinterest video, Studio can reuse the media reference from the original live upload. Historical posts without a usable upload record need a matching advertiser media ID. Meta and TikTok video uploads need a public HTTPS media origin. On TikTok, link the advertiser's identity and authorize Spark Ads push for a rewritten caption. On X, the registered line item must be active. [TikTok ad identities and permissions](https://business-api.tiktok.com/portal/docs/get-the-identity-list/v1.3) · [LinkedIn sponsored creatives](https://learn.microsoft.com/en-us/linkedin/marketing/integrations/ads/account-structure/create-and-manage-creatives)

For a LinkedIn image, select an active **Single image** ad set in Campaign Manager. In **Advertising lines → Register an advertising line**, enter the numeric ad account ID, the ad set ID in both object ID fields, its current daily budget, and the **Core** pool. Include the source Studio campaign. In **Automatic promotion**, select the new LinkedIn destination and save the rule. For a held submission, check the original ad set in Campaign Manager for the Studio creative name. If the ad exists, choose **Recheck after correction** to recover its ID. If it is absent, confirm the check and choose **Move to LinkedIn ad set**. Studio checks the old destination again before queuing the approved post for the new one. [LinkedIn campaign formats](https://learn.microsoft.com/en-us/linkedin/marketing/integrations/ads/campaign-formats)

**Stop future promotions** cancels pending launches for that rule. Use the individual ad's pause control in Studio for Meta or in the advertiser account to stop an ad already running. Changing the destination or caption rule starts a new selection window.

## Stage 4: allow budget changes

Rollout can advance 14 days after the first complete weekly plan, not 14 days after you turn reporting on.

1. Set `ADS_WRITES_ENABLED=true`, then change **Rollout** to **Decreases allowed**. Move to **Managed** once the decreases look right.
2. If `ADS_AGENT_ENABLED` is `false`, the worker applies every eligible decrease each day (and, in Managed, increases under the approval threshold) without a Claude review. Turn the agent on first if you want each change selected. Pauses always need a person.
3. Keep native spending limits in each ad account. **Stop ad changes** halts the Optimizer's writes; campaigns already running keep their settings.
4. Convention venue flights (**Convention ads → Schedule … in Meta**) don't check `ADS_WRITES_ENABLED`. They spend from their lifetime budget once you schedule them. Only **Stop all publishing** or paused Meta accounts block them.

## Choosing the budget

All amounts are entered in dollars under **Monthly budget → Edit budget and rollout**.

1. **Price a qualified lead.** Target cost per lead = average gross profit per won job × the share of qualified leads that close × the share of that profit you'll spend to acquire it. For example, $8,000 × 20% × 25% = **$400**. Enter it as **Target cost per qualified lead**.
2. **Size the month from the leads you want.** Monthly core budget ≈ qualified leads Sales can handle × target cost per lead. Then add the testing reserve: monthly budget = core ÷ (1 − reserve%). For example, 8 leads × $400 = $3,200 core, ÷ 0.88 = **about $3,650**.
3. **Give every line enough to be measured.** A line's budget doesn't move until it has $250 of spend in the 28-day mature window, about **$9 a day**. To compare lines on cost per lead, each needs a few qualified leads a month, so plan roughly 3 × target cost per lead per line per month. If the budget can't cover that for every line, register fewer lines rather than spreading it thin.
4. **Respect platform minimums.** Set **Minimum daily line budget** to at least the highest minimum among your networks. LinkedIn and TikTok minimums are higher than Meta's; confirm the current figures in each Ads Manager.
5. **Set the guardrails.**
   - Approval threshold: the default $0 sends every increase to you. $50–$100 a week lets small increases through in Managed.
   - Testing reserve: 10–15%. Experiments use two equal arms from it, and at most three can start each week.
   - Maximum network share: 60% by default. Facebook and Instagram count as one network.
6. **Set the event budget separately** if you want convention flights. A flight covers the three days before a show through its last day, and its budget is split by attendance, relevance and past results.
7. **Watch the first month on Overview.**
   - **Monthly budget** shows spend against an even plan and projects the month end from the last seven days. Pace outside ±15% is flagged.
   - **Cost per qualified lead** shows the seven-day rolling figure against your target. The shaded days at the end read high until their leads qualify in the CRM.
   - Line budgets move at most 20% a week, so judge the starting budget after three to four weeks.
