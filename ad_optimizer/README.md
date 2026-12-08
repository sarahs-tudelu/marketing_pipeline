# Tudelu Ads optimizer

Open **Ads Optimizer** in the workspace switcher. Its side menu groups the pages: **Overview**; **Budgets** (**Weekly budgets**, **Monthly budget**); **Results** (**Ad campaigns**, **Promotions**, **Downloads**); **Promote** (**Pending promotions**, **Automatic promotion**, **Ad drafts**, **Experiments**, **Events**, **Convention ads**); and **Setup** (**Advertising lines**, **Connections & CRM**, **How it works**, **Activity log**, **Usage & costs**). **Overview** starts with **Get the optimizer ready**, a checklist of the go-live steps, until every required step is done; the checklist stays under **How it works**. Below it, choose the last 7, 28 or 90 days to see spend, qualified leads, cost per qualified lead, click-through rate and website clicks against the previous period, and **Performance by platform**. Point at a chart or use the arrow keys to read each day; **Show as table** lists every value. **How it works** explains the workflow and how each number is calculated. [Testing the live site](../docs/go-live-testing.md) covers turning it on in stages and choosing the budget.

**Ad campaigns** shows results for each advertising line over the same periods: spend and its share, impressions, clicks, click-through rate and cost per click, the platform's own conversion count, and Tudelu CRM leads with how many qualified and what each cost. The line above the table says how far platform reporting and the CRM import reach, so figures still to come aren't read as zero. Select a line to see its tiles against the previous period, daily spend against its current budget, running totals of conversions and leads, and the Studio ads assigned to it. Platforms report spend for a whole line, so a line that runs several Studio campaigns isn't split between them.

**Promotions** is the dashboard of what's being promoted. Tiles give the ads running now, pending promotions, the content promoted, spend and qualified leads. **By platform** puts each platform's spend, impressions, clicks, website clicks, interactions, platform conversions and qualified leads side by side. **Content by platform** is a grid with one row for each piece of content, marked by its image, and one column for each platform it ran on. Choose the figure the grid shows: spend, impressions, clicks, website clicks, click-through rate, cost per website click, interactions, interaction rate, platform conversions, qualified leads or cost per qualified lead. A cell adds up only that content's ads on that one platform, so platforms are never added together. A bar compares content within a platform, and the best piece of content on each platform is marked. Choose a platform's heading to sort by it. **Every figure** under a row lists each ad with all its figures, status, where it runs and whether it sits in a registered line. Content is a Studio idea published on several platforms, a Studio post, or for ads made in an ads manager, the post they promote or the ad text they share. Filters narrow the grid by platform, to ads running now, or to Studio posts or content made outside Studio.

The daily worker reads each connected ad account once, even when several lines share it. It reads every ad's daily results for Meta, LinkedIn, X, TikTok, Pinterest, Google, YouTube and Reddit, filling missed days and restating the last seven. It also reads the platform's list of current ads, with status, text, image and the post each ad promotes, so a running ad appears before it delivers. Ad sets, campaigns and line items, and ads Studio didn't make, are included even when they aren't registered lines. An ad account appears only once a line in it is registered. **Why an ad might be missing** shows how far each account was read, the last listing of its running ads, and any failure. It also shows how much of the registered lines' spend the per-ad results explain, and spend on ads outside those lines. **Website clicks** are the clicks that opened the website, as each platform records them: link clicks on Meta, landing page clicks on LinkedIn, link clicks on X and outbound clicks on Pinterest. Every click on TikTok, Google, YouTube and Microsoft ads opens the landing page, so there they equal clicks. Reddit and ChatGPT don't say which clicks opened the site. Website clicks are read for each advertising line and each ad from this release on; earlier days show as not reported. Microsoft Advertising and ChatGPT Ads report whole campaigns. Their Studio ads are listed without per-ad figures, and their spend stays under **Ad campaigns**. A lead counts toward the Studio ad named in its tracking link's `utm_content`, on any platform; ads made outside Studio don't carry it. Studio matches a platform ad to the Studio ad by its platform ID, by the Studio ad ID in the ad's name, or by the tracking link. It matches an ads-manager boost of a Studio post by the platform post ID. **Download ad results CSV** exports each ad's daily delivery, website clicks included, with its ad account, ad set or campaign, status and the Studio post it promotes.

The Overview is the optimizer's dashboard: shortcuts to set budgets, add an advertising line, run an experiment and open promotions, tiles for spend, qualified leads, cost per lead, click-through rate and website clicks, and **Performance by platform**, a line for each ad platform's spend, impressions, clicks, website clicks, click-through rate, cost per website click, platform conversions, qualified leads or cost per qualified lead. Rates and costs are 7-day rolling. **Weekly budgets** holds the week's allocation proposals and the weekly review with data health. **Monthly budget** shows the budget, month-to-date pacing with a month-end projection, and the budget and rollout controls. **Ad campaigns** opens with results by network. **Downloads** exports spending and ad results for any dates. **Pending promotions** lists every automatic promotion still waiting to launch or held for a correction, grouped by the content it promotes with its image, with **Recheck after correction** for a held one, then the most recent launches and cancellations; the side menu shows how many are pending. **Automatic promotion** holds the promotion rules, and **Ad drafts** links each proposal to its Social Studio post. **Advertising lines** registers lines, and **Connections & CRM** holds the ad platform authorizations and the CRM lead import. **Events** covers convention flights, **Experiments** style and copy tests, and **Activity log** the audit log. Create ad-only ideas or campaigns in Studio, or open an existing post and select **Create ad from post**, which keeps the post's media and facts and writes new ad copy. After content checks, assign the draft to a matching core line and review it for paid use. Budget amounts are entered in dollars and stored as USD cents.

## How the code is organized

| Module | What it does |
| --- | --- |
| `web.py` | Ads page data, form actions, the creative delivery packet and tagged tracking links |
| `console.py` | Destination-specific copy fields, media preparation and reviewed content for manual placement in the five ads-only platforms |
| `models.py` | Tables for budget controls, lines, daily results, leads, weekly decisions and reports, experiments, playbook, creatives, signals and the activity log |
| `data.py` | Budget controls, line registration, daily reporting rows, CRM lead import, UTM tracking links and the activity log |
| `providers.py` | Each platform's USD reporting (spend, impressions, clicks, conversions) and daily budget reads and writes |
| `ad_reports.py`, `ad_results.py` | Every ad in each connected ad account: daily results and the current ads with their status and content, matched to Studio posts and grouped by content for **Promotions** |
| `authorization.py` | Encrypted advertiser OAuth grants and token refresh |
| `campaign_providers.py`, `report_providers.py` | Google, YouTube, Microsoft, ChatGPT and Reddit reporting and supported daily budget operations |
| `native_ads.py` | Validates the selected advertiser ad group, prepares native creative, creates an active ad and reads back its provider status. [Automatic launch setup](../docs/ad-platform-setup.md#automatically-launch-ads-from-studio-posts) |
| `crm.py` | Qualified-lead import from the Tudelu CRM through the admin session or a service feed |
| `jobs.py` | The worker's daily run: reporting, CRM, experiment stop rules, events, flight limits, the weekly plan and review, and permitted budget writes |
| `allocation.py` | The weekly plan: daily pool pacing, health flags, the cost-per-lead model, proposals, write authorization and provider readback |
| `review.py` | The plan shared with the weekly review (health, pacing, network shares, eligible proposals), the convention calendar and saving the review |
| `research.py` | The weekly Claude review agent, its tools and limits, and trend signals |
| `events.py` | Event discovery, official-source corroboration, event flight budgets and targeting |
| `flights.py` | Staging confirmed event placements as paused provider lines |
| `limits.py` | Stopping event and test lines at their date or spend limit |
| `creative.py` | Promotion candidates, paid-use review, paused promotions and event-only drafts |
| `trafficking.py` | Ad-only creative payloads with checked media for each platform |
| `experiments.py` | Style tags, matched splits, the stop rule and approved style guidance |
| `demo.py` | The local sample workspace |

The Convention ads page (`social/conventions.py`, `convention_sources.py`, `convention_delivery.py`, `convention_web.py`) finds shows and schedules Meta venue flights; the optimizer reads its calendar.

## Local sample

From the marketing pipeline workspace, run this PowerShell command.

```powershell
.\.venv\Scripts\python.exe -m social.ads.demo
```

Open [the local Ads workspace](http://127.0.0.1:8765/admin/ads). The preview starts a temporary SQLite database with four advertising lines that each run one Studio campaign, 42 days of spend, 17 qualified leads, a convention and a style experiment. Its sample budget is **$4,000 per month**, including **$480 for testing**, plus a separate **$600 monthly events budget**. The preview binds to localhost, uses fixture providers and closes with Ctrl+C. Use `--check` to seed and render it once, or `--port` to choose another local port.

In an existing development Studio database, upgrade to Alembic head through the usual local migration command. Revision `ab4201f013a9` joins the convention and optimizer histories. An existing workspace starts with zero authorized budget. New ad lines reference a real Studio campaign and a USD advertiser account. Enter the current provider daily budget in cents. On X, enter the line item for reporting and its dedicated campaign for budgeting.

## Tudelu CRM

Sign in to Studio through Tudelu's Google-backed CRM as an administrator. Open **Connections & CRM → Qualified leads from Tudelu CRM**. Choose **Load my CRM lead stages** and select the stages Sales considers qualified, including downstream stages that should still count. The import reads the admin `GET /api/leads` endpoint through the configured Studio CRM origin and paginates the full selected pipeline. Each import replaces the prior Tudelu snapshot with the selected qualification scope. The personal session cookie is used only during that request.

The join uses the CRM's opaque intake receipt, original touch date and consented UTM attribution. A lead counts once when its current CRM stage qualifies and its `utm_medium=paid_social`, platform and line ID match. Leads with a shared organic link stay unattributed unless the paid touch is distinguishable. Studio stores the receipt identity, date, qualification and matching line. Contact names, email addresses, notes and Google credentials stay out of the optimizer database.

Each line displays its UTM campaign ID. `GET /api/ads/lines/{line_id}/tracking?url=…&creative_id=…` returns the tagged HTTPS destination. Paid creative packets include the matching UTM fields.

For unattended CRM coverage, configure a read-only service export with `ADS_CRM_FEED_URL` and `ADS_CRM_FEED_TOKEN`. The worker consumes the following JSON shape, which the admin page also accepts. Use the same stable receipt ID across revisions and sources. `through` certifies that the export covers the stated reporting day. An empty lead list is a complete zero-lead observation only when the source confirms coverage.

```json
{
  "through": "2026-11-20",
  "leads": [{
    "id": "tudelu-example-receipt",
    "day": "2026-11-12",
    "qualified": true,
    "updated_at": "2026-11-19T18:00:00Z",
    "utm_medium": "paid_social",
    "utm_source": "linkedin",
    "utm_campaign": "replace-with-the-Studio-ad-line-id",
    "utm_content": "replace-with-the-creative-id"
  }]
}
```

## Accounts and allocation

For Google Ads, YouTube Ads, Microsoft Advertising, ChatGPT Ads and Reddit Ads, follow the [developer console and advertising line setup guide](../docs/ad-platform-setup.md). Write those ads' text by the [ad text guidelines](../docs/ad-copy-guidelines.md).

| Platform | Advertising authorization |
| --- | --- |
| Facebook and Instagram | `META_ADS_TOKEN` for the assigned ad account. The convention scheduler uses the same paid credential. The legacy `CONVENTION_META_TOKEN` is the fallback. |
| LinkedIn | `LINKEDIN_ADS_CLIENT_ID` and `LINKEDIN_ADS_CLIENT_SECRET` identify the Advertising app. A pre-issued `ADS_LINKEDIN_TOKEN`, when supplied, takes priority. |
| X | Ads-approved OAuth 1.0a consumer key, consumer secret, user access token and token secret |
| TikTok | An advertiser-authorized Business API token and the advertiser's creative identity ID |
| Pinterest | A Studio account token with ads scopes, or the dedicated `ADS_PINTEREST_TOKEN` |

These settings use the existing Studio secret-resolution path. Weekly research uses the shared Anthropic key. An optional PredictHQ token enables event discovery.

For LinkedIn, register the callback `APP_BASE_URL/oauth/linkedin_ads/callback` on the Advertising app. Open **Ads Optimizer → Connections & CRM → Authorize LinkedIn Advertising** as a member with access to the advertiser. Studio requests `r_ads`, `r_ads_reporting` and `rw_ads`, encrypts the member grant and uses a refresh token when LinkedIn issues one. The screen shows the expiry date for reauthorization. [LinkedIn Advertising API access](https://learn.microsoft.com/en-us/linkedin/marketing/increasing-access)

**Weekly allocation review.** The live agent reads the repository's [allocation instructions](../ad_allocation.md), the saved policy, mature campaign results and the next 14 days of fresh organizer listings from **Convention ads**. Enable `CONVENTION_DAILY_SCAN=true` for automatic refreshes or use **Scan official calendars**. The review includes city, venue, dates, source and any reviewed flight's state and lifetime budget. The Conventions screen controls that separate placement.

In **Budget controls**, set the monthly ceiling, weekly approval threshold and, for an absolute goal, the target cost per qualified lead Sales accepts, all in dollars. Leaving the target empty uses relative efficiency. A line whose last increase cost more than 1.2 × the target per extra lead keeps its budget that week. Revision `5b8e2c41d7a9` moves the target from the retired `ADS_TARGET_CPA_CENTS` setting into the saved controls and carries over a value the environment still sets. **Run weekly analysis** shows the health check, selected proposals, premises, watchlist and evidence. With live agent review enabled, the worker can apply only the exact amounts selected for the current week and permitted by the rollout. When live review is unavailable, its automated selections are empty.

**Read and recommend.** With `ADS_ENABLED=true`, the worker runs at 07:15 UTC. It fills the historical reporting window and restates the last seven completed days. Weekly allocation samples CRM-qualified leads per $100 of spend over 28 mature days. The sample uses a seven-day maturity lag, a $250 minimum measured spend, a 20% change limit, a 60% network share ceiling and a 12% testing reserve. Facebook and Instagram share one network ceiling. The Ads page shows the weekly decision, its evidence, human comparisons and the activity log.

**Apply a decision.** Provider writes require `ADS_WRITES_ENABLED=true`, a funded policy, an eligible rollout and the Studio and Ads controls to permit changes. The recommendation period lasts at least 14 days. The decreases phase permits reductions and pauses. Managed mode also permits increases, with named approval for changes above the weekly threshold. Approved writes recheck the current portfolio and provider budget, then read back the result. Review an uncertain write with **Read provider budget**. Keep native advertiser spending limits for delivery that happens between reporting pulls. **Stop ad changes** freezes new optimizer writes. Active external campaigns retain their provider delivery settings.

## Events, creative and experiments

### Trend-driven generation

With `ADS_ENABLED=true`, the daily worker records US Pinterest keywords and X trends when their credentials are available. For TikTok it reads the seven-day US trending hashtag list using `ADS_TIKTOK_TOKEN` and either a registered TikTok advertiser or `ADS_TIKTOK_TREND_ADVERTISER_ID`. Meta uses the connected Marketing API token and registered Meta accounts to sample ad-level clicks and impressions in the last two completed seven-day windows. The review can compare CTR when the same ad appears in both. [TikTok Discovery](https://business-api.tiktok.com/portal/docs?id=1825119032526849) · [Meta Insights](https://developers.facebook.com/docs/graph-api/reference/adaccount/insights/)

For observations outside your own Meta account, set a token authorized for Ad Library access in `META_AD_LIBRARY_TOKEN`. Set `ADS_META_TREND_TERMS` to comma-separated keywords and `ADS_META_TREND_COUNTRY` to the market to observe. The default is Ireland (`IE`), an English-language EU market. The API limits commercial ad coverage outside the EU. These observations describe sampled active ads matching your terms. Each carries its market and source. [Meta Ad Library API](https://developers.facebook.com/docs/graph-api/reference/ads_archive/)

Enable `ADS_AGENT_ENABLED=true` and live AI for the weekly reviewer. It can commission an independent paid-only image or video concept, request newly generated variant media for a matched experiment, or add visual direction to the next batch of an enabled campaign. Each request cites observations from the last 30 days. Generation uses the existing Studio providers, facts, rights checks and usage accounting. The matched test uses an existing post as its control and the testing reserve for delivery. Standalone concepts need no existing post or campaign. Ad drafts go through paid review, and campaign batches keep their saved delivery settings.

Open **Ads Optimizer → Experiments** to see recent signals, pending campaign directions, generated jobs and their evidence. Studio drops expired directions when the next batch runs. The recurring campaign's saved prompt and cadence remain in effect for subsequent batches.

- PredictHQ supplies tentative construction conventions. Configure terms-reviewed official URLs under `ADS_OFFICIAL_SOURCES` as a JSON object. A value such as `{"authority":"venue-owner","event_id":"phq-example"}` associates a page with a specific event. Give mirrors from one owner the same authority. The worker checks robots policy, caches observations, uses the shared text provider for extraction and attempts US address geocoding where needed. Matching independent evidence or explicit human verification confirms an event. Cancelled events lose their proposed flight.
- A confirmed flight covers the three days preceding the convention through its last day. Attendance, relevance, competing events and historical attributed leads determine its share of the separate event pool. Stage a paused placement using a shared Studio campaign ID, an advertiser, its parent ID and venue time zone. Meta uses one venue radius. TikTok needs a verified advertiser location ID for each zip code. LinkedIn needs city, industry and title IDs. X uses a funding instrument as the parent and verified location IDs. Pinterest also requires verified geo IDs. The activity log records provider IDs and budget readback.
- Enable automatic promotion under **Automatic promotion** to route new posts and measured candidates to a selected destination per platform. The destination takes posts from the Studio campaigns its line runs, which is all of them unless you limit the line under **Advertising lines**. The rule can launch the published caption, a rewritten paid caption, or both within the line's shared daily budget. Manual proposals continue to stage paused ads. [Set up automatic post promotion](../docs/go-live-testing.md#automatically-promote-studio-posts)
- Ad copy is written for people who don't follow Tudelu, by its own writer brief rather than the organic caption voice. It names the product early, puts the hook and the reason to click in the text shown before "more" (`ad_preview_length` in `config/platforms.yaml`), ends with one next step that fits the button, follows the network's `ad_guidance` ([ad text guidelines](../docs/ad-copy-guidelines.md)) and stays within the ad's limits: `ad_max_length` (256 on X, leaving room for the tracked link; 100 for TikTok ad text) and `ad_headline_length` (40 on Facebook and Instagram, 100 for a Pinterest title, none elsewhere). It has no hashtags or links: the ad attaches its UTM-tagged link, and Meta ads get a **Learn more** button and the headline. Each Studio ad draft tries a different combination of `angle`, `hook`, `tone`, `length` and `cta`, recorded in its style tags, so results can be compared by style. The approved playbook and an experiment's tags and copy direction override that rotation. The same fact rules (`MARKETING_LATITUDE`), citations and caption review apply as for organic posts. Ads made before this change have footer links and hashtags in their copy; they fail the grounding check until their copy is rewritten.
- Event and experiment creatives go through Studio's normal caption and review pipeline and carry the paid-only flag. The organic scheduler, publisher, retry and repost paths enforce that flag. The delivery packet contains the reviewed assets and checksums. Where a platform requires previously uploaded media, the asset's `ads_media` tag maps the network and advertiser ID to `{"id":"provider-media-id","checksum":"Studio-asset-checksum"}`. Meta and Pinterest can upload a reviewed still directly. Studio can also upload the reviewed video to Meta and retrieve its thumbnail. An administrator can prepare, start and pause a core Meta promotion from **Ad drafts**. [Setup and launch instructions](../docs/go-live-testing.md#promote-a-facebook-or-instagram-post-from-studio) The dark-creative path supports one image or video per creative.
- The weekly research agent can read results, collect trend signals, propose experiments, request variants, evaluate a split, propose a playbook change and write a report. Enable it with `ADS_AGENT_ENABLED=true` and Studio's live AI mode. Web research has a domain allowlist and a three-search limit per run. Experiments change one style tag (`format`, `visual`, `hook`, `tone`, `length`, `cta`, `angle` or `audience`, with listed or new values), reserve equal budgets, and bind two dedicated lines to the same audience. An optional copy direction (`copy_brief`, up to 800 characters) tells the ad writer how the variant's copy carries out the change; both arms keep the source's facts and pass the same checks. Qualified leads determine the result when mature volume permits. CTR is labeled as an early indicator. A winning change, with its copy direction, enters ad copy and visual generation only after human approval. Organic Studio captions don't follow the paid playbook. Suggested retests appear after 90 days.

## Local verification

```powershell
.\.venv\Scripts\python.exe -m social.ads.demo --check
.\.venv\Scripts\python.exe -m pytest tests/test_ads_optimizer.py tests/test_ads_delivery.py tests/test_database_health.py
```

Tests use temporary databases and mocked provider responses. They exercise the six Studio platforms, the CRM session and attribution contract, weekly pacing and approvals, provider readback, event targeting, paid-only isolation, matched experiments and the research tool boundary. Live account permissions, the selected CRM qualification mapping and native advertiser minimums require account-specific verification.
