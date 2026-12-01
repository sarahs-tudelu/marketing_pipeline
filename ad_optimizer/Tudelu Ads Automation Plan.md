# Tudelu Ads Automation Plan

Nov 23, 2026 · @Sarah

## Overview

The ad side is two connected systems: an **allocation agent** that moves budget between campaigns and platforms based on results, and an **event finder** that creates short, location-targeted campaigns around construction conventions.

Because this spends real money, one design rule governs both: **the agent recommends, fixed rules enforce the limits, and people approve budget increases until the system has proven itself.**

## Ad API access

Each platform's ad API is separate from the organic posting access already set up.

| Platform | What's needed |
| --- | --- |
| Meta | The Marketing API, with Tudelu's ad account in the business portfolio and ad permissions (`ads_read`, `ads_management`) added to the System User |
| LinkedIn | The Advertising API on a **separate developer app**, because the Community Management API must be the only product on its app. Complete the vetting survey within 21 days. Development tier is enough; Standard is only needed to create ads for more than 5 ad accounts |
| X | Apply per developer app through the Ads API access form, choosing Standard Access (analytics and campaign management). Regenerate user tokens after approval |
| TikTok | The TikTok API for Business (Marketing API), separate from the Content Posting API, with its own approval |
| Pinterest | The `ads:read` and `ads:write` scopes, plus Standard access |

## Measurement: leads, not clicks

The allocator is only as good as its success metric. Each platform counts conversions its own way and claims credit for the same lead, so the CRM is the final word.

- **One success measure:** a qualified lead or demo request recorded in Tudelu's CRM.
- **UTM tags on every ad,** so each CRM lead traces back to a campaign and platform.
- **Each platform's conversion tracking** (Meta Pixel or Conversions API, LinkedIn Insight Tag, TikTok Pixel, X Pixel, Pinterest Tag) as the faster early signal.
- **A daily data pull** of spend, impressions, clicks and conversions for every campaign on every platform, into the pipeline's database.

## Budget allocation

An optimizer does the math, guardrails in code limit what it can change, and the AI agent explains and flags but never sets budgets directly.

- **Unit of budget:** each campaign on each platform (and location, for events) is one line with its own budget.
- **Optimizer:** a Bayesian bandit, which estimates each line's leads per dollar with uncertainty attached. It shifts money toward probable winners while still testing others. A simpler weekly rule (rank by cost per lead once there's enough data) is fine to start.

**Guardrails, enforced in code:**

- **Wait for enough data** before judging a line. B2B leads arrive days or weeks after the click.
- **Change budgets weekly, not daily.** Edits restart the platforms' learning phase; Meta says ad sets need roughly 50 conversions a week to exit learning. Capping each change at about ±20% is common practitioner advice, not a platform rule.
- **Floors and ceilings:** a minimum budget per active line, a maximum share per platform, and a 10–15% reserve for testing new campaigns.
- **A total budget cap** in code, plus spending limits inside each ad platform as a backstop.

**What the AI agent does:**

- writes a weekly report on what changed and why;
- flags problems: conversions dropping to zero (usually broken tracking), cost spikes, rejected ads, tired creative;
- proposes pauses and new creative, only through tools that pass the guardrail checks.

**Rollout:**

1. **Recommend only** for 2–4 weeks, comparing its suggestions with what a person would do.
2. **Automatic decreases and pauses,** since those only reduce spending.
3. **Increases above a threshold** need approval on an Ads page in the admin app, with a kill switch and a log of every change.

## Finding construction conventions

Event data comes from an events API first, official sources second, and no event gets budget until a second source or a person confirms it.

1. **Event data APIs, preferred.** [PredictHQ](https://docs.predicthq.com/api/events/search-events), for example, has conference and expo categories with venue coordinates, dates and predicted attendance. It's paid; results depend on the subscription.
2. **Official sources:** organizer websites, convention center calendars and trade association calendars. Keep a curated list of URLs and scrape them politely: check each site's terms and robots.txt, limit the request rate, cache results, and avoid event aggregator sites whose terms ban scraping.
3. **Extraction:** a language model turns each page into a structured record, then the venue is geocoded.

**Event record fields:**

- name and organizer
- start and end dates
- venue, address, latitude and longitude
- expected attendance
- audience (general contractors, subcontractors, architects)
- relevance score
- source URLs and the date last verified
- status (confirmed, tentative, cancelled)
- whether Tudelu is exhibiting

## Turning events into campaigns

Each confirmed event becomes a short campaign that starts a few days before the event and ends on its last day, targeted as precisely as each platform allows.

| Platform | Location precision |
| --- | --- |
| Meta | A radius around the venue's coordinates, from 0.63 to 50 miles. "Recent location" uses mobile device data, which catches visitors. Several radius locations at once can cause an error, so use one ad set per location |
| TikTok | Zip code, city or DMA, but no radius, so target the venue's zip codes |
| LinkedIn | City or county level; no radius option found. Pair the city with construction industry and job-title targeting |
| X, Pinterest | Check current location options before relying on them |

- **Budget:** a separate events budget, sized by attendance and audience fit. Events are too short for the bandit to learn from, so each event is scored afterwards from its UTM-tagged CRM leads, and that score sets next year's budget.
- **Ad copy:** event-aware wording ("In Las Vegas this week?") is fine, but don't imply affiliation with the show or use its name or logo as if partnered with it. If Tudelu is exhibiting, include the booth number from the facts sheet. Ads go through the same checks as organic posts.
- **Limit:** a venue radius also reaches staff, tourists and everyone nearby, so pair it with professional targeting where a platform allows.

## Promoting organic posts

The ad manager can turn existing organic posts into ads, because every platform accepts an existing post's ID and the pipeline already saves that ID when it publishes. Organic posting becomes a free testing ground, and ad budget goes to posts that have already performed.

| Platform | How an existing post becomes an ad | ID the pipeline stores |
| --- | --- | --- |
| Facebook | Ad creative with `object_story_id` (images under 8 MB) | Page post ID returned at publish |
| Instagram | Ad creative with `source_instagram_media_id`, `instagram_user_id` and the Page ID. Check `boost_eligibility_info` first; posts with copyrighted music or filters can't be boosted | Media ID from `media_publish` |
| LinkedIn | Creative whose `content.reference` is the post URN, created through the Advertising API app with an admin-type role on the ad account | `urn:li:share:` or `urn:li:ugcPost:` URN |
| X | `promoted_tweets` attaches the post to a line item; one post can run in several campaigns | Post ID |
| TikTok | Spark Ads using posts from the Tudelu account linked to TikTok for Business; up to 2,000 ads per account's posts | Final post ID, captured after the manual finish step (TikTok's post status check, or pasted by the person) |
| Pinterest | Ad created with the pin's `pin_id`, an ad group and a creative type | Pin ID |

**Flow:**

1. **Publish:** the pipeline publishes a post and saves its ID with the assets and facts it used.
2. **Wait for results:** after 3–7 days, the analytics step records engagement.
3. **Pick candidates:** the best performers per platform, excluding posts whose offer has expired (facts sheet valid dates) or that have no link or call to action.
4. **Run ad checks:** platform eligibility (such as Instagram's boost eligibility) and stricter ad rules, since ad review can reject claims that were fine organically.
5. **Allocate:** the allocator assigns budget and the ad is created through the ad APIs, under the same approval rules as above.
6. **Feed back:** ad results go into the next allocation round.

**Things to plan for:**

- **Shared links:** a promoted post keeps its original link, so paid and organic clicks share UTM tags. Separate them with platform conversion data, or give posts likely to be promoted a link meant for ads.
- **Event ads as ad-only posts,** so event wording never appears on Tudelu's feed: unpublished Page posts via `object_story_spec` on Meta, nullcast posts on X, direct sponsored content on LinkedIn, ad-only pins on Pinterest.
- **Comments:** boosted posts draw more comments, including questions and spam, on the original post. The pipeline doesn't engage, so route comment alerts to a person.
- **Access:** on Meta, the System User also needs the ad account assigned with `ads_management`, and the Page and Instagram account connected to the ad account.

## Workflow in detail

Data flows in every day; budgets change only once a week, and only after the guardrails and, for large increases, a person.

&#91;embedded content: ad budget workflow · daily pulls, weekly decision, 1 approval gate\]

Decreases and pauses go straight to the ad APIs; an increase over the approval limit waits in the admin app before it's written.

## API calls by stage

The pipeline makes three kinds of ad calls: a daily read of performance, a weekly write that changes budgets or pauses lines, and an occasional create when a post is promoted (see "Promoting organic posts"). Paths and versions below were current in November 2026; versions change, so the build pins them in config.

| Platform | Daily read | Weekly write | Units and limits |
| --- | --- | --- | --- |
| Meta | `GET /{adset_id}/insights` (or the ad account's insights with `level=adset`), fields `spend,impressions,clicks,actions,cost_per_action_type`, a `time_range`, and `use_unified_attribution_setting=true` | `POST /{adset_id}` with `daily_budget`, or `status=PAUSED` | Budgets in the currency's smallest unit (`2000` = $20). Spend can run up to 25% over the daily budget on a given day. With no attribution setting, Meta defaults to 7-day click |
| LinkedIn | `GET /rest/adAnalytics?q=analytics&pivot=CAMPAIGN&timeGranularity=DAILY&dateRange=(…)&campaigns=List(…)&fields=costInLocalCurrency,impressions,clicks,landingPageClicks,externalWebsiteConversions` (scope `r_ads_reporting`) | `POST /rest/adAccounts/{id}/adCampaigns/{campaignId}` with header `X-RestLi-Method: PARTIAL_UPDATE` and body `{"patch":{"$set":{"dailyBudget":{"amount":"30.0","currencyCode":"USD"}}}}`, or `status: PAUSED` | Amount is a decimal string in the account currency. Up to 20 metrics per request, no pagination, 15,000 elements max. Daily data kept 6 months. Version 202601 sunsets January 15, 2027 |
| X | `GET https://ads-api.x.com/12/stats/accounts/:account_id` with `entity=LINE_ITEM`, `entity_ids`, `metric_groups=BILLING,ENGAGEMENT,WEB_CONVERSION`, `granularity=DAY`, `placement=ALL_ON_TWITTER`, `start_time`, `end_time` | `PUT /12/accounts/:account_id/campaigns/:campaign_id` with `daily_budget_amount_local_micro`, or `entity_status=PAUSED` | Micros (1,000,000 = one currency unit). Synchronous stats: 7 days and 20 IDs per request, 250 requests per 15 minutes; backfills use asynchronous jobs |
| TikTok | `GET /open_api/v1.3/report/integrated/get/` with `report_type=BASIC`, `data_level=AUCTION_ADGROUP`, `dimensions=adgroup_id,stat_time_day`, metrics such as `spend,impressions,clicks`, `start_date`, `end_date` | Ad group update under `/open_api/v1.3/adgroup/` for budget and status; confirm the exact path in TikTok's docs | Paginated (`page`, `page_size`) |
| Pinterest | Ad group analytics for the ad account, with `start_date`, `end_date`, `columns` (for example `SPEND_IN_MICRO_DOLLAR`) and `granularity=DAY`; check the metrics-ready endpoint first | `PATCH /v5/ad_accounts/{ad_account_id}/ad_groups` with each ad group's `id` and `budget_in_micro_currency` (or status) | Micro currency. Large pulls use asynchronous reports |
| CRM | New leads since the last pull, with their UTM fields | None | Depends on which CRM Tudelu uses |

- **Re-pull the last 7 days every day** and overwrite by platform, line and date, because platforms restate recent figures as late conversions arrive.
- **Convert to one unit on the way in** (cents): Meta sends minor units, LinkedIn decimal strings, X and Pinterest micros.
- **Read back after every write,** and log the old value, new value, who approved it and the API response.
- **Separate credentials:** these calls use the ad API access above; on LinkedIn that's the Advertising API app with `r_ads_reporting` and `rw_ads`.

## How allocation is decided

Each week, every active line gets an estimate of its qualified leads per dollar, with its uncertainty. The bandit turns those estimates into budget shares, and the guardrails trim the shares before anything is written.

**1. Estimate each line's lead rate.** For each line, take the last 28 days of spend S (in $100s) and CRM-qualified leads L. Every line starts from the account's average rate, weighted as if it had $500 of spend, so a new line isn't judged on a handful of clicks:

```latex
\lambda_i \sim \mathrm{Gamma}\left(\alpha_0 + L_i,\ \beta_0 + S_i\right), \qquad \beta_0 = 5,\quad \alpha_0 = \beta_0 \times \text{account leads per \$100}
```

More spend narrows a line's estimate; few leads leave it wide.

**2. Turn estimates into shares (Thompson sampling).** Draw thousands of samples from every line's estimate and count how often each line comes out best. That share of wins becomes its share of the week's budget. Uncertain lines still win some draws, which is how they keep getting tested.

**3. Apply the guardrails, in this order:**

1. **Data threshold:** lines under the minimum spend (for example $250 in 28 days) keep their current budget.
2. **Change cap:** no line moves more than ±20% from last week.
3. **Floor:** no active line drops below its minimum budget.
4. **Platform ceiling:** no platform takes more than its maximum share.
5. **Total cap:** the sum stays within the monthly budget's weekly pace; money the caps leave unassigned goes to the testing reserve.
6. **Approval:** decreases and pauses apply automatically; increases above the approval limit wait in the admin app.

**4. Write and verify.** Convert each new budget to the platform's unit, send it, read it back and log it.

**Worked example (illustrative numbers).** A $1,000 weekly pool: $100 held as the testing reserve and $900 across four lines. The account average is 17 leads from $2,700, about 0.63 leads per $100. All four lines are past the $250 data threshold, and the approval limit is any increase over $50.

| Line | Spend, leads (28 days) | Est. cost per lead | Share of wins | Uncapped budget | Weekly budget |
| --- | --- | --- | --- | --- | --- |
| LinkedIn spotlight | $1,200, 12 | $112 | 77% | $696 | $300 → $360, needs approval |
| Meta spotlight | $800, 4 | $182 | 11% | $97 | $250 → $200, automatic |
| X spotlight | $400, 1 | $217 | 7% | $65 | $200 → $160, automatic |
| TikTok spotlight | $300, 0 | $254 | 5% | $43 | $150 → $120, automatic |

The bandit would move most of the money to LinkedIn at once, but the ±20% cap limits this week to $60 up and $120 down. The $60 left unassigned joins the reserve, making $160 for testing. TikTok's zero leads still get an estimate from the account average, so it isn't written off after $300. If LinkedIn keeps winning, its budget rises 20% a week, so the shift happens over several weeks instead of one jump.

## Experimentation agent

A weekly run of Claude Opus 5.5 at xhigh effort turns outside trends and Tudelu's own results into small, controlled experiments. Only styles that beat Tudelu's current best in those tests change what the pipeline produces.

&#91;embedded content: experiment loop · 7 steps, weekly\]

The agent plans and judges; the pipeline generates and runs each test through its normal checks; a person approves every playbook change.

## Trend signals

The agent treats outside trends as ideas to test, not instructions: a trending style changes Tudelu's posts only after it beats Tudelu's current style in Tudelu's own test.

| Source | What it shows | Access |
| --- | --- | --- |
| [TikTok Creative Center](https://ads.tiktok.com/resources/help/article/creative-center) | Top Ads (high-performing creatives) and trending hashtags | Free public website; no data API for these, so the agent reads it through web search or a person reviews it |
| [Meta Ad Library API](https://developers.facebook.com/docs/graph-api/reference/ads_archive/) | Active ads by advertiser or keyword, such as competitors | Read-only API, but ads that never reached the EU come back only if they're political or social-issue ads; for US-only commercial ads, use the Ad Library website |
| [LinkedIn Ad Library](https://zenabm.com/blog/linkedin-ads-library-api.md) | Competitors' LinkedIn ads: creative, format and dates, no spend or clicks | Gated API product requested in the Developer Portal; the website is public |
| [TikTok Commercial Content API](https://developers.tiktok.com/products/commercial-content-api) | Ads with targeting and reach | EU ads only for now; open to the public and researchers by application |
| [Pinterest trends](https://developers.pinterest.com/docs/analytics-and-reports/trends/) | Up to 50 growing keywords by region, filterable by interest, age and gender | `GET /v5/trends/keywords/{region}/top/{trend_type}`; today's data only |
| [X trends](https://docs.x.com/x-api/trends/get-trends-by-woeid.md) | Trending topics by location | X API trends endpoint, billed under pay-per-use |
| [Google Trends API](https://developers.google.com/search/blog/2025/07/trends-api) | Search interest over time | Alpha with a small group of testers since its July 2025 launch; check whether Tudelu can get access |
| Claude's [web search tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool) | Industry articles, marketing reports, competitors' sites | $10 per 1,000 searches plus tokens; cap searches and domains per run |
| Tudelu's own results | Engagement, click-through and leads by style tag | Already collected by the pipeline; this is the signal that decides |

- **Audience fit:** a format that goes viral with consumers may not move contractors. The agent judges fit for project managers, estimators and general contractors, and the test decides.
- **Borrow formats, not content:** hooks, structures and formats are fair game; another brand's creative, script, footage or logo is not.
- **Audio:** only sounds licensed for business use on each platform.
- **No news-jacking:** skip trends tied to tragedies, politics or other sensitive events.
- **Scraping:** prefer official APIs and pages; check a site's terms before any scraper reads it.

## Running experiments

Every post carries style tags, so results are credited to styles rather than single posts. The agent proposes a few variants a week, and the testing reserve pays for a fair comparison.

**Style tags on every post:**

- **Format:** single image, carousel, short video, text-only, LinkedIn document
- **Hook:** question, statistic, problem, before and after, how-to
- **Visual:** real job-site photo, product screen recording, AI illustration
- **Tone:** technical, plain, light humor
- **Length and call to action**
- **Origin:** the trend that inspired it, if any, and the experiment ID

**How each experiment runs:**

1. **One change at a time:** a variant differs from the current best style (the control) in one tag, so a win can be traced to that tag.
2. **Same message, same window:** control and variant use the same facts and run in the same week.
3. **A paid split for a clean read:** organic reach swings too much to compare small differences, so each version also gets an equal small budget from the testing reserve, on the same audience. Organic results count as a secondary signal.
4. **Stop rule:** the same Bayesian method as the allocator gives the chance the variant beats the control. For example, declare a winner above 90%, a loser below 10%, and "no difference" once the cap (2 weeks or its budget) is reached.
5. **Metric:** cost per qualified lead where volume allows; otherwise click-through rate, saves and shares, labeled as early indicators.

**Feeding results back:**

- **Style playbook:** winning tags go into a versioned playbook that the caption and creative generators read, listing what works on each platform with its evidence (experiment IDs and results).
- **Approval:** the agent drafts playbook changes; a person approves them before the generators use them.
- **Retesting:** losing styles are retired for that platform, and past winners are retested every few months, because audiences and platforms change.

**Limits per cycle:**

- 2–3 new experiments a week, so each gets enough budget to reach a result.
- Experiments spend only from the testing reserve.
- Every variant passes the normal checks: facts sheet, AI disclosure, duplicate rules and platform caps.

## Agent setup

Claude Opus 5.5 at xhigh effort runs the weekly planning and analysis; the existing caption generator, on a cheaper model, keeps writing the posts.

| Setting | Value |
| --- | --- |
| Model | `claude-opus-5-5` |
| Effort | `output_config: {"effort": "xhigh"}`. Opus 5.5 defaults to `medium`; [xhigh](https://platform.claude.com/docs/en/build-with-claude/effort) is meant for long-running agentic work |
| `max_tokens` | Large, since it caps thinking plus the reply; for example 64,000, then tune |
| Thinking | Adaptive thinking is always on for Opus 5.5; sending `thinking: {"type": "disabled"}` returns an error |
| Web search | `web_search_20260318` with `max_uses` and `allowed_domains` |
| Schedule | One run a week, plus on demand from the admin app |
| Hosting | The pipeline's worker calls the Messages API in a tool loop; [Managed Agents](https://platform.claude.com/docs/en/managed-agents/overview) is the hosted alternative, with effort set on the agent's model |

**Its tools, the only way it can act:**

| Tool | What it does | Limit the tool enforces |
| --- | --- | --- |
| `get_performance` | Metrics by post, campaign, style tag and experiment | Read only |
| `get_trend_signals` | Latest pulls from the trend sources | Read only |
| `web_search` | Outside research | Searches per run, domain list |
| `get_playbook` | The current style playbook | Read only |
| `propose_experiment` | Hypothesis, control, variant tag, platforms, budget, stop rule | Weekly count; budget only from the testing reserve |
| `request_variants` | Asks the pipeline to generate the variant posts | Every post passes the normal checks |
| `conclude_experiment` | Records the result with its numbers | Only once the stop rule is met |
| `propose_playbook_change` | Drafts a playbook update with its evidence | A person approves |
| `write_report` | The weekly report in the admin app | None |

It has no tool to publish directly, move budget outside the testing reserve, or edit the facts sheet.

- **Cost:** xhigh uses many more tokens than lower levels, so it runs weekly, not per post. Prompt caching covers the stable context (playbook, facts sheet, tool definitions), and search counts are capped.
- **System prompt:** the goal (qualified leads, not views), the audience, brand rules, the testing rules, and that trends are hypotheses until tested.

## Open questions

- [ ] What is the monthly ad budget?
- [ ] Which CRM records Tudelu's leads?
- [ ] Turn this plan into a build-prompt addendum for the ads module

## Sources

- [Basic targeting, including radius and location types (Meta Marketing API)](https://developers.facebook.com/docs/marketing-api/audiences/reference/basic-targeting)
- [LinkedIn API partner support guide (Microsoft Learn)](https://learn.microsoft.com/en-us/linkedin/shared/linkedin-api-partner-support-guide)
- [LinkedIn ads geo targeting: Bing geo migration guide (Microsoft Learn)](https://learn.microsoft.com/en-us/linkedin/marketing/integrations/ads/advertising-targeting/bing-geo-migration-guide)
- [How to get access to the X Ads API](https://docs.x.com/x-ads-api/getting-started/step-by-step-guide.md)
- [About location targeting (TikTok Ads)](https://ads.tiktok.com/help/article/location-targeting)
- [Pinterest scopes (Pinterest Developers)](https://developers.pinterest.com/docs/getting-started/scopes/)
- [Meta says ad sets under 50 weekly conversions cost 28% more (PPC Land)](https://ppc.land/meta-says-ad-sets-under-50-weekly-conversions-cost-28-more-per-purchase/)
- [New ads and the learning phase (Jon Loomer)](https://www.jonloomer.com/qvt/new-ads-learning-phase/)
- [Search events (PredictHQ API)](https://docs.predicthq.com/api/events/search-events)
- [Use posts as Instagram ads (Meta)](https://developers.facebook.com/documentation/ads-commerce/instagram/ads-api/guides/use-posts-as-ads)
- [Ad creative reference (Meta Marketing API)](https://developers.facebook.com/docs/marketing-api/reference/adcreative)
- [Ad creative object story spec (Meta Marketing API)](https://developers.facebook.com/docs/marketing-api/reference/ad-creative-object-story-spec/)
- [Create and manage creatives (LinkedIn Marketing API)](https://learn.microsoft.com/ru-ru/linkedin/marketing/integrations/ads/account-structure/create-and-manage-creatives?view=li-lms-2024-07)
- [Creatives, including promoted posts and nullcasting (X Ads API)](https://docs.x.com/x-ads-api/creatives.md)
- [About the Identity feature and Spark Ads (TikTok Ads)](https://ads.tiktok.com/resources/help/article/identity)
- [Managing ads (Pinterest Developers)](https://dev.pinterest.com/docs/work-with-ads/managing-ads)
- [Ads reporting (LinkedIn Marketing API)](https://learn.microsoft.com/en-us/linkedin/marketing/integrations/ads-reporting/ads-reporting)
- [Create and manage campaigns (LinkedIn Marketing API)](https://learn.microsoft.com/en-us/linkedin/marketing/integrations/ads/account-structure/create-and-manage-campaigns)
- [Insights API (Meta Marketing API)](https://developers.facebook.com/docs/marketing-api/insights)
- [Budgets (Meta Marketing API)](https://developers.facebook.com/documentation/ads-commerce/marketing-api/bidding/overview/budgets.md)
- [Analytics (X Ads API)](https://docs.x.com/x-ads-api/analytics.md)
- [Campaign management reference (X Ads API)](https://docs.x.com/x-ads-api/campaign-management/reference.md)
- [TikTok Reporting API (APIs.io)](https://apis.io/apis/tiktok/tiktok-reporting-api/)
- [Ads reporting (Pinterest Developers)](https://developers.pinterest.com/docs/api-features/ads-reporting/)
- [Update ad groups (Pinterest API 5.8.0, Qodex)](https://developers.qodex.ai/pinterest-collections/pinterest-rest-api-5-8-0/ad_accounts-ad_account_id-ad_groups-3/update-ad-groups-6)
- [About Creative Center (TikTok Ads)](https://ads.tiktok.com/resources/help/article/creative-center)
- [Ad Library API: ads\_archive (Meta)](https://developers.facebook.com/docs/graph-api/reference/ads_archive/)
- [LinkedIn Ad Library API (ZenABM)](https://zenabm.com/blog/linkedin-ads-library-api.md)
- [Commercial Content API (TikTok for Developers)](https://developers.tiktok.com/products/commercial-content-api)
- [Trends (Pinterest Developers)](https://developers.pinterest.com/docs/analytics-and-reports/trends/)
- [Get trends by WOEID (X API)](https://docs.x.com/x-api/trends/get-trends-by-woeid.md)
- [Introducing the Google Trends API alpha (Google)](https://developers.google.com/search/blog/2025/07/trends-api)
- [Google to begin approving the first Google Trends API applications (Search Engine Roundtable)](https://www.seroundtable.com/google-trends-api-applications-approvals-39978.html)
- [Effort (Claude API)](https://platform.claude.com/docs/en/build-with-claude/effort)
- [Web search tool (Claude API)](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool)
- [Managed Agents overview (Claude API)](https://platform.claude.com/docs/en/managed-agents/overview)
