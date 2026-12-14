# Connect paid advertising platforms to Ads Optimizer

These connections bring existing USD advertising campaigns into **Ads Optimizer → Advertising lines**. Set up the campaign, ad group, targeting and daily budget in the advertiser console. Studio can then launch ads from eligible posts, import daily performance and attribute CRM leads using the line's tracking URL. Google Ads and YouTube Ads use one authorization and share the Google network allocation ceiling.

For separate LinkedIn image and video campaigns, select the video campaign as the primary LinkedIn destination under **Automatic promotion** and select the image campaign in the second field. Both must belong to the same advertiser, and each uses its own verified daily budget.

## Automatically launch ads from Studio posts

1. Apply the release migration during deployment. Set `POST_PROMOTIONS_ENABLED=true` and `AI_MODE=live` on the authenticated web and worker services. Register an active core advertising line under **Advertising lines** and fund the monthly core budget under **Monthly budget**.
2. Under **Ads Optimizer → Automatic promotion → Launch ads from Studio posts**, expand the destination. Select its line and enter the placement details below. The line’s Studio campaign selection determines which posts can qualify.

   | Destination | Placement details |
   | --- | --- |
   | Google Ads | Enter the ID of an enabled ad group inside the registered campaign. For standard Search, leave the logo field empty. For Demand Gen, enter the square brand logo asset ID. Studio sends the reviewed copy and a compatible source image or video to that group. [Responsive search ads](https://developers.google.com/google-ads/api/docs/responsive-search-ads/create-responsive-search-ads) · [Demand Gen image assets](https://developers.google.com/google-ads/api/reference/rpc/v26/DemandGenMultiAssetAdInfo) · [Demand Gen video assets](https://developers.google.com/google-ads/api/reference/rpc/v26/DemandGenVideoResponsiveAdInfo) |
   | Microsoft Advertising | Use an active Search ad group ID from the registered campaign. Studio sends the reviewed headlines and descriptions. [Microsoft responsive search ads](https://learn.microsoft.com/en-us/advertising/guides/responsive-search-ads) |
   | ChatGPT Ads | Enter the ad group ID from an active standard campaign. Studio uploads the reviewed square images and creates a chat card. Multi-image cards require an enabled advertiser account. [ChatGPT ad creation](https://developers.openai.com/ads/reference/resources/ads/methods/create_ad) |
   | Reddit Ads | Use an active ad group in a Standard campaign. With campaign budget optimization, enter the campaign’s shared daily budget. Otherwise enter the ad group’s daily budget. Enter the **ad group ID** in both line ID fields. Studio verifies the group, parent campaign, budget and posting profile when you save the promotion rule. The reviewed image or video must be available at Studio’s public HTTPS media origin. Max campaigns use a shared creative template. [Standard campaign setup](https://ads-api.reddit.com/docs/v3/guides/programs/campaign/campaign-setup) · [Max campaign setup](https://ads-api.reddit.com/docs/v3/guides/programs/campaign/max-campaign-setup) |
   | YouTube Ads | Register a Demand Gen campaign under **YouTube Ads**. Enter an enabled ad group restricted to YouTube channels and the ID of a square logo image asset in the same Google Ads account. Studio uploads each eligible video as unlisted to the Google-managed channel and waits for it to process. [Google video uploads](https://developers.google.com/google-ads/api/docs/assets/upload-videos) · [YouTube channel controls](https://developers.google.com/google-ads/api/docs/demand-gen/channel-controls) |

3. Choose all Studio source platforms or a specific one, then select new posts, measured candidates, or the eligible published library. Add any copy direction and choose **Enable or update automatic launch**. The worker writes destination-specific copy, runs live content and rights checks, and verifies the advertiser’s current budget and ad group before creating an active ad.
4. Follow **Pending promotions** for the paid draft, delivery status and advertiser ad ID. A launched ad can still be in the advertiser’s editorial review. To correct a Reddit line, register the intended ad group, save the rule for that line, then choose **Move unsent promotion** for each eligible placement in the queue. **Stop future promotions** disables the rule. Manage ads already launched in the advertiser console.

Studio shows one promotion candidate per piece of content. Expand its source posts to see their engagement rates. Deleted or unavailable source posts leave the pending queue. Studio groups source posts from a shared campaign idea and its visual revisions, including their platform-specific captions and media sizes. It also matches copies with the same ordered source media in the same Studio campaign and product. Each advertiser destination uses one representative source. Google Search and YouTube can each run their own ad. Facebook and Instagram rules using the same Meta advertiser share one placement for that content. An explicitly selected caption comparison can run its two versions from the representative source.

The worker checks existing Studio placements and imported ads linked to a Studio post before submitting. It also compares the final creative and landing page. For search ads, matching headlines and descriptions count as the same ad even when the reference media or headline order differs. Previous submissions awaiting advertiser confirmation reserve their placement while Studio reconciles them. When several unsent jobs exist for one placement, **Pending promotions** shows which one represents the group and retains the other jobs’ history.

## Prepare an ad from a Studio post

To prepare content for these platforms, open a post in **Social Studio → All posts**, select its **Ad destination**, and choose **Create ad from post**. For a post with multiple assets, you can select one attachment. Review the new draft’s copy and media, then choose **Approve ad creative**. The approved draft provides the individual text fields, downloadable media and a link to the advertiser’s console. You can prepare it before registering an advertising line.

Google Ads and Microsoft Advertising drafts use the responsive search format. YouTube Ads uses a source video. ChatGPT Ads uses one image or four to six images and fits them to a square. Reddit Ads uses one image or video. The source post retains its own media, caption and publication history. To attribute a placed ad to a registered core line, propose the approved draft for that line under **Ads Optimizer → Ad drafts**, complete paid review and use the delivery packet’s tracked final URL.

## Developer console setup

The callback URLs below use Tudelu's documented production origin, `https://social.tudelu.com`. If your `APP_BASE_URL` differs, replace the origin and keep the path exactly as printed. Studio also shows the configured callback under each connection. Register an HTTPS web application callback and complete consent in the same browser session you used to sign in to Studio.

### Google Ads

1. Select the Google Cloud project that will own the OAuth client. In **APIs & Services → Library**, enable **Google Ads API**. On its overview page, apply for **Explorer** or higher access to production advertisers. Google moved developer-token access to Cloud projects in September 2026. [Google Cloud API Library](https://console.cloud.google.com/apis/library/googleads.googleapis.com) · [Google project setup](https://developers.google.com/google-ads/api/docs/oauth/cloud-project) · [Access levels](https://developers.google.com/google-ads/api/docs/api-policy/access-levels)
2. In **Google Auth Platform**, fill in **Branding**, choose the **Audience**, and add `https://www.googleapis.com/auth/adwords` under **Data Access**. During external testing, add the consenting advertiser as a test user. For ongoing operation, publish the OAuth app and complete any verification Google requires. External apps in testing can receive refresh tokens that expire after seven days. [Web OAuth setup](https://developers.google.com/identity/protocols/oauth2/web-server) · [Token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)
3. Under **Clients → Create client**, choose **Web application**. Add `https://social.tudelu.com/oauth/google_ads/callback` under **Authorized redirect URIs**. Save the client ID as `GOOGLE_ADS_CLIENT_ID` and the secret as `GOOGLE_ADS_CLIENT_SECRET`.
4. If the consenting user accesses the advertiser through a manager account, set `GOOGLE_ADS_LOGIN_CUSTOMER_ID` to that manager's ten digits. In Studio, authorize **Google Ads and YouTube Ads** as a user with access to the target advertiser. Use the advertiser's customer ID when registering a line. [Google Ads manager header](https://developers.google.com/google-ads/api/rest/auth)

### YouTube Ads

Use the same Google Cloud app, callback, credentials and Studio authorization as Google Ads. Select **YouTube Ads** for a Demand Gen campaign that will run automatic YouTube ads, or for reporting on a standard **Video** campaign. Google supports reporting on standard Video campaigns. Reporting covers the whole registered campaign, including its other placements. Register each campaign once, use a dedicated daily budget and manage its budget and pauses in Google Ads. [Google Video campaign API support](https://developers.google.com/google-ads/api/docs/video/overview)

To link a channel you own, open **YouTube Studio → Settings → Channel → Advanced settings → Link account**. Enter the advertiser's Google Ads customer ID, select permissions and save. Have the Google Ads account owner approve the request. [Google's channel linking instructions](https://support.google.com/google-ads/answer/3063482)

### Microsoft Advertising

1. In **Microsoft Entra admin center → App registrations → New registration**, choose accounts in any organizational directory and personal Microsoft accounts. Select the **Web** platform and register `https://social.tudelu.com/oauth/microsoft_ads/callback`. Copy the **Application (client) ID** into `MICROSOFT_ADS_CLIENT_ID`. [Entra app registrations](https://go.microsoft.com/fwlink/?linkid=2083908) · [Register an Advertising application](https://learn.microsoft.com/en-us/advertising/guides/authentication-oauth-register)
2. Under **Certificates & secrets → Client secrets**, create a secret and save its **Value** as `MICROSOFT_ADS_CLIENT_SECRET`. The web flow requests delegated `https://ads.microsoft.com/msads.manage` and `offline_access`. If your tenant restricts user consent, have its administrator grant the delegated permission. [Microsoft Advertising OAuth](https://learn.microsoft.com/en-us/advertising/guides/authentication-oauth)
3. Sign in to the **Microsoft Advertising Developer Portal** as a Super Admin and request the production developer token. Set `MICROSOFT_ADS_DEVELOPER_TOKEN`. Authorize **Microsoft Advertising** in Studio with a Microsoft identity that can access the advertiser. Use the numeric account ID (`aid` in the Advertising UI URL) and a Search campaign with its own daily budget. Studio reads the parent customer ID from the account. [Developer Portal](https://developers.ads.microsoft.com/Account) · [Microsoft Advertising developer token and account IDs](https://learn.microsoft.com/en-us/advertising/guides/get-started)

### ChatGPT Ads

Sign in to **OpenAI Ads Manager**, select the advertiser, and complete advertiser onboarding if needed. Under **Settings → API keys**, create an **Advertiser API key** for that account. Store it as `OPENAI_ADS_API_KEY`. This connection uses the key directly. Choose **View ChatGPT ad account ID** in Studio to read the account ID and currency from `GET /v1/ad_account`. Use an existing campaign with a daily spending limit. The optimizer validates the key's account ID and currency before using campaign data. [Ads Manager settings](https://ads.openai.com/settings) · [Advertiser API setup and key verification](https://developers.openai.com/ads/api-overview) · [Campaign budget types](https://developers.openai.com/ads/bidding-and-budgets)

### Reddit Ads

1. As a verified business administrator, open **Reddit Ads Manager → Business → Developer Portal**. Create a developer application, enter its name and web details, and register `https://social.tudelu.com/oauth/reddit_ads/callback`. Copy the app ID and secret into `REDDIT_ADS_CLIENT_ID` and `REDDIT_ADS_CLIENT_SECRET`. [Reddit developer applications](https://ads.reddit.com/business/developer-applications) · [Create a Reddit Ads developer application](https://ads-api.reddit.com/docs/v3/guides/quick-start/create-dev-app)
2. Set `REDDIT_ADS_USER_AGENT` to a descriptive value, for example `web:tudelu-social-studio:1.0 (by /u/YOUR_USERNAME)`. In Studio, authorize **Reddit Ads** with a user who can access the ad account. The app requests permanent authorization for `adsread` and `adsedit`. Register the receiving ad group. Studio checks the campaign’s daily budget for promotions when campaign budget optimization is on. Manage that shared budget in Reddit Ads Manager. [Reddit campaign and ad group budgets](https://business.reddithelp.com/articles/Knowledge/How-much-do-Reddit-Ads-cost) [Reddit authentication](https://ads-api.reddit.com/docs/v3/guides/quick-start/authenticate) · [Ads API user-agent guidance](https://ads-api.reddit.com/docs/v3/api/reddit-advertising-api)
3. In **Business Manager → Assets → Ad Accounts**, copy the full ad account ID (for example, `a2_…`) for the advertising line. Under **Business → Profiles**, find the username that will appear on the ad and check its assignment to that account. Use this username in Studio’s automatic launch form. The account’s profiles API also provides the username in `name` and the posting ID in `reddit_user_id`. [Reddit Business Manager](https://business.reddithelp.com/articles/Knowledge/business-manager) · [List profiles by ad account](https://ads-api.reddit.com/docs/v3/api/list-profiles-by-ad-account)

### X Ads

Use the same developer app, `X_CLIENT_ID`, `X_CLIENT_SECRET`, and `https://social.tudelu.com/oauth/x/callback` as Social Studio. With Ads API Standard Access approved for that app, open **Ads Optimizer → Connections & CRM → Authorize X Ads**. Sign in as the X user already connected to Studio who has access to the advertiser. Consent adds `ads.read` and `ads.write` to the existing publishing permissions. Both workflows then use the same encrypted, automatically renewed user token. [X Ads access](https://docs.x.com/x-ads-api/getting-started/step-by-step-guide) · [X Ads authentication](https://docs.x.com/x-ads-api/fundamentals/making-authenticated-requests)

## Register and verify a line

1. Put the listed values in the web and worker environments. The Droplet supports Google Secret Manager references for credentials. OAuth needs the existing `APP_BASE_URL` and `TOKEN_ENCRYPTION_KEY`. Apply the repository's Alembic migration during your normal release. For a first read-only sync, set `ADS_ENABLED=true`, keep `ADS_WRITES_ENABLED=false` and use **Recommend only**. [Configuration reference](configuration.md)
2. In **Ads Optimizer → Connections & CRM**, authorize the relevant apps, then open **Advertising lines → Register an advertising line**. Register each provider object once. Leave **All Studio campaigns** ticked, or untick it and choose the campaigns whose ads the line runs; change them later under **Change campaigns** on the line. Enter the current daily budget in dollars and use the IDs below. Choose the **audience** the line's targeting reaches and, when it targets a place, enter the **location**. Studio never changes a registered line's targeting: it uses these labels to write each ad for its audience, to compare results by audience and location, and to match experiment arms to lines. Change them later under **Change audience or location**. **Targeting on** the platform, under the label, shows what the platform itself reports, so you can check the label against it. With ad writes on and the Managed rollout, the weekly review can also create paused test lines on Meta, LinkedIn, X, TikTok and Pinterest for experiments; each one waits under **Advertising lines** for you to check its targeting and select **Turn on**, unless administrators let Studio turn it on under **Automation**. A new LinkedIn campaign copies the settings of the campaign it is modelled on, so model test lines on a campaign made in the current Campaign Manager. Start with an active line in the core pool.

   | Studio platform | Ad account ID | Reporting object ID and budget object ID |
   | --- | --- | --- |
   | Facebook or Instagram | Meta ad account ID, with or without `act_` | Same ad set ID in both fields. It differs from the ad account ID: in Ads Manager, open **Ad sets** and add the **Ad set ID** column. The ad set needs its own daily budget. |
   | Google Ads | Advertiser customer ID | Same campaign ID in both fields. Budget management requires a dedicated daily budget. |
   | YouTube Ads | Google Ads advertiser customer ID | Same campaign ID in both fields. Use Demand Gen for automatic launch or a standard Video campaign for reporting. |
   | Microsoft Advertising | Numeric advertising account ID | Same Search campaign ID in both fields. |
   | X | X Ads account ID | Line item ID for reporting and its dedicated campaign ID for budgeting. |
   | ChatGPT Ads | Ad account ID returned by `/v1/ad_account` | Same campaign ID in both fields. |
   | Reddit Ads | Full Reddit ad account ID, including its prefix | Same ad group ID in both fields. Enter the daily budget from the campaign when campaign budget optimization is on, or from the group when it is off. |

3. Choose **Refresh provider metrics**. Microsoft prepares downloadable reports. Studio shows **Provider report pending** and the worker checks every five minutes. Wait for **Synced through** to reach yesterday, then compare a completed day's spend, impressions and clicks with the provider console. Reddit uses UTC days. Reddit counts click- and view-attributed leads. The optimizer calculates qualified leads from the separate CRM import. Google, YouTube and Reddit also report each ad in the account, which appears under **Promotions → Content by platform**; Microsoft and ChatGPT report whole campaigns. Studio reads every ad in an ad account with a registered line, including ads made in the console. It also lists the account's current ads with their text and, on Meta, X and Pinterest, their image. Pinterest images need the token's `pins:read` and `boards:read` scopes; without them the list still appears, without images. When you place a Studio ad in a console by hand, use the final URL from its packet, which carries the Studio ad ID, or include that ID in the ad's name so Studio can match the ad's results to its post. [OpenAI reporting](https://developers.openai.com/ads/reporting) · [Microsoft reporting](https://learn.microsoft.com/en-us/advertising/reporting-service/submitgeneratereport) · [Reddit reporting](https://ads-api.reddit.com/docs/v3/api/get-a-report)
4. For ad formats that accept an external destination, copy the UTM campaign ID shown on the line. While signed into Studio, open `/api/ads/lines/LINE_ID/tracking?url=ENCODED_HTTPS_DESTINATION` with that ID and a URL-encoded landing page. Use the returned tagged URL in the native ad.

To disconnect a line, choose **Delete line** beside it in **Ads Optimizer → Advertising lines** and confirm. Studio stops collecting metrics and promoting posts on that line. Its recorded spend stays in the spending report. Deleting a line doesn't stop its ads: turn the line off first.

## Turn a line off or on from Studio

Each registered line shows **On** or **Off** under its pool, with **Turn off** or **Turn on** beside it.

- **Turn off** pauses the line on its platform: the ad set, campaign, ad group or line item it is registered with. Its ads stop spending. Its ads, budget and targeting are kept. It works on every platform Studio can set a budget on, which leaves out YouTube Video campaigns.
- **Turn on** resumes the line at the same daily budget, and the ads it holds spend again. It works on Facebook, Instagram, LinkedIn, X, TikTok, Pinterest, Google Ads, ChatGPT Ads and Reddit. On Microsoft Advertising, turn the line on in its console, then choose **Turn on** in Studio: Studio reads the line and records it as on. It does the same for any line someone already turned on in its platform.
- Both need `ADS_WRITES_ENABLED=true` and ad changes not stopped. They don't need the Managed rollout: a person chose the change. Studio records the request before sending it and reads the line back afterwards. If the platform doesn't confirm, the line keeps its previous state in Studio and the page tells you to check the ad account.
- Studio refuses to turn a line on when its budget in the ad account differs from Studio's, when the platform is paused in Studio, or when the line's experiment or event has ended, because the daily limit check would turn it off again.

A paused test line that Studio created keeps its own **Turn on**, which also checks that the line holds no ads.

## What Studio reads about targeting

Once a day, and from **Advertising lines → Read targeting and audiences from the ad platforms**, Studio reads every ad account that has a registered line. For each line it records who and where it reaches, where its ads show and when they run, as the platform reports it, and shows it under the line as **Targeting on** the platform. It also lists the account's saved and custom audiences by name and size. Reading changes nothing on the platform. The weekly review compares each line's labels with this, and plans experiments and recommendations from it.

| Platform | A line is | Studio reads | Access it needs |
|---|---|---|---|
| Meta | Ad set | Places, ages, genders, interests, saved and custom audiences, placements, dates and day-and-hour schedule | `META_ADS_TOKEN` with `ads_management` |
| LinkedIn | Campaign | Places, member attributes, saved and matched audiences, LinkedIn Audience Network, dates | `r_ads`; matched audiences need `rw_dmp_segments` |
| X | Line item | Places, ages, genders, languages, interests, keywords, followers, custom audiences, placements, devices, dates | `ads.read`; custom audiences need the app's Custom Audiences access |
| TikTok | Ad group | Places, ages, genders, languages, interests, custom audiences, placements, operating systems, dates and day-and-hour schedule | Ad group and campaign read, and Audience Management → Read Custom Audiences |
| Pinterest | Ad group | Places, ages, genders, languages, interests, keywords, audiences, placements, devices, dates | `ads:read` |
| Google Ads and YouTube | Campaign | Places, languages, keywords, ages, audiences (targeted or observed), networks or Demand Gen channels, devices, dates and ad schedule | The existing Google Ads connection |
| Microsoft Advertising | Search campaign | Places, ages, genders, languages, audiences (from up to 10 ad groups), search networks, devices, ad group dates and ad schedule. Keywords aren't listed | The existing Microsoft connection |
| Reddit | Ad group | Places, communities, interests, keywords, custom audiences, feed or conversation placement, devices, dates and day-and-hour schedule | `adsread` |
| ChatGPT Ads | Campaign | Places, customer lists, apps and sites, dates | The advertiser API key |

A part the platform won't share, such as custom audiences without the access above, is named under **Audiences in your ad accounts**. Everything else is still read. Studio creates test lines on Meta, LinkedIn, X, TikTok, Pinterest, Google Ads, ChatGPT Ads and Reddit. On Microsoft Advertising and YouTube, and wherever a test needs targeting Studio can't set, the weekly review recommends the targeting to set up, as described below.

## What experiments need on each platform

An experiment changes one thing: who sees the ad (audience), where they are (location), where on the platform the ad shows (placement), when it runs (days and hours), or what it says (wording, emphasis, format or media). Wording needs nothing on the platform beyond what placing ads needs. The others are a line's targeting, so each arm runs on its own test line.

For a placement or days-and-hours test, the two lines reach the same people in the same places and differ only in that setting. Studio checks this against what each platform reports for its line, and records both when the split starts. The weekly review can create such lines on the platforms below: placements on all of them, and days and hours on TikTok, Google Ads and Reddit. Meta allows a day-and-hour schedule only with a lifetime budget, and X, LinkedIn, Pinterest and ChatGPT Ads have none, so a schedule test elsewhere needs two lines you create and register.

### In Studio

- `ADS_ENABLED=true` and `ADS_WRITES_ENABLED=true` in the web and worker environments, the **Managed** rollout, and 14 days since the rollout started.
- `ADS_AGENT_ENABLED=true` and `AI_MODE=live`, so the weekly review plans experiments and each ad gets its live paid-use checks.
- A monthly budget with a testing reserve under **Monthly budget**. A test line's daily budget is at most the monthly budget × the reserve ÷ 28, so two arms can run 14 days. With $4,000 a month and the default 12% reserve, that is $17.14 a day for each arm.
- An audience and, where it applies, a location label on every registered line.

### Facebook and Instagram

Studio reads the ad account's saved and custom audiences, searches Meta's places, interests, behaviors and job titles, creates paused ad sets, places each arm's ad and starts it.

- `META_ADS_TOKEN` holds a system-user token with `ads_management`. In Meta Business settings, assign that system user the ad account with permission to manage campaigns, and the Facebook Page (and its linked Instagram account) with permission to create ads.
- Register one ad set to copy. It needs its own daily budget, so its campaign must not use a campaign-level budget. A new test ad set copies its campaign, bidding, placements and conversion event, and replaces only who it reaches or where.
- If that campaign declares a special ad category, Meta limits location, age and detailed targeting, and refuses an ad set that goes beyond those limits. Use a campaign without one for audience and location tests.
- A saved or custom audience must belong to, or be shared with, that ad account. Studio uses a custom audience only when Meta reports it ready.
- Meta refuses an ad set below its minimum daily budget. Studio shows Meta's reason on the request.

### LinkedIn

Studio reads the ad account's saved audiences, searches LinkedIn's locations, industries, job functions, seniorities, titles, company sizes and skills, creates paused campaigns, places each arm's ad and starts it.

- Studio sends the ad's image or video to LinkedIn itself, once for an ad account, as media of the Page. LinkedIn allows that for a Page admin or Direct Sponsored Content Poster, the same role sponsored posts need. A video takes LinkedIn a few minutes to prepare; Studio places the ad when it is ready.
- A LinkedIn campaign takes one ad format. A test line copies the format of the campaign it copies, so register a **Single image** campaign to copy for ads with a still and a **Video** campaign for ads with a video. Studio refuses to place a video in an image campaign, and says so.
- The Advertising app has the **Advertising API** product, and `LINKEDIN_ADS_CLIENT_ID` and `LINKEDIN_ADS_CLIENT_SECRET` are set. The member who chooses **Authorize LinkedIn Advertising** grants `r_ads`, `r_ads_reporting` and `rw_ads`, and needs a Campaign Manager role on the ad account that can create campaigns: account manager or campaign manager.
- Each arm's ad is a sponsored post with its own wording. Choose **Authorize sponsored posts** to add `w_organization_social`. LinkedIn also requires that member to hold a Page role that allows sponsored content.
- Matched audiences (company and contact lists, website visitors) need `rw_dmp_segments`, which LinkedIn grants only to apps in its Audiences program. Studio's sign-in doesn't ask for it. Put a token that carries it in `ADS_LINKEDIN_TOKEN` to read and use them. Saved audiences and LinkedIn's own targeting options work without it.
- Register one campaign to copy. It needs a daily budget in USD, and it must have been made in the current Campaign Manager so the copy carries every field LinkedIn now requires.
- LinkedIn's minimum daily budget is $10 a campaign, so the testing reserve must allow at least that for each arm. A campaign whose audience is under 300 members doesn't deliver.

### X, TikTok and Pinterest

With ad writes on and the Managed rollout, the weekly review creates the test lines here too, each a paused copy of a registered line with who or where replaced:

- **X:** a new paused campaign with the test line's daily budget, paid by the copied campaign's funding source, holding one line item that copies the registered line item's objective, bidding, placements and targeting. Register a line item that has a campaign of its own to copy. X adds a line's audiences, interests and keywords together, so the review gives one group of them. The connection needs `ads.write`.
- **TikTok:** a paused ad group with its own daily budget, of at least $20, in the copied ad group's campaign. A campaign using budget optimization holds the budget, so copy an ad group with a daily budget of its own.
- **Pinterest:** a paused ad group with its own daily budget in the copied ad group's campaign, with Performance+ targeting off. Copy an ad group with a daily budget. Keywords aren't copied; the line says so.

A new line can also replace the copied line's placements: Meta positions within the line's own app (Facebook or Instagram), LinkedIn with or without its Audience Network, X timelines, search, profiles, replies or publisher network, TikTok or its partner apps, and Pinterest browse or search. On TikTok it can also replace the days and hours the line runs, in the ad account's time zone.

### Google Ads, ChatGPT Ads and Reddit

The weekly review creates test lines here too, each a paused copy of a registered line with who, where, where its ads show or when they run replaced. The connections Studio already uses to read results and change budgets are enough.

- **Google Ads:** a new paused campaign with its own daily budget, copying a registered **Search** or **Demand Gen** campaign: its bidding (a portfolio strategy is shared, not copied), networks, location options, enabled ad groups (at most 20) with their keywords, audiences and bids, and its negative keyword lists. Google creates all of it in one request, or none of it. Audiences given to a line narrow who sees its ads rather than only being observed. On Demand Gen, Studio changes only where a line runs and when; ask for an audience line there through a recommendation. A line's placement is Google Search only, with search partners, or with search partners and the Display Network, on Search campaigns. Its days and hours become the campaign's ad schedule, at most six spans a day. Age and gender bid adjustments and device bid adjustments aren't copied; the line says so. Video campaigns (YouTube) aren't copied.
- **ChatGPT Ads:** a new paused campaign with its own daily spending limit, copying a registered campaign's objective, bidding and targeting, and its ad groups (at most 20) with their bids and context hints. Copy a campaign with a daily spending limit. If ChatGPT Ads refuses an ad group, Studio archives the new campaign. A line reaches one group of customer lists and can replace the apps and sites its ads show on.
- **Reddit:** a paused ad group with its own daily budget in the copied ad group's campaign, with its bidding, schedule and conversion pixel. When that campaign shares one budget across its ad groups, the line is an ad group in a new campaign of its own with the same objective and funding, because Reddit doesn't let an ad group in a shared-budget campaign hold its own budget. Targeting expansion is turned off on the line. A line reaches one group of communities, interests and custom audiences, can exclude communities and custom audiences, can show in feeds, on conversation pages or both, and runs in whole hours. Copy an ad group from a Standard campaign.

An experiment on these three starts from the content made for the social platforms. Propose it from a social post with **Platform** set under **Experiments**, or let the weekly review do so. Each arm's ad is made from that post for the platform, as **Create ad draft** makes one, and goes through Studio's checks and review. The experiment tests the ad's wording (emphasis, angle, hook, tone, length or call to action) or who sees it, where, and where and when it shows. The ad's media is the social post's, so test format and visuals on the social platforms.

With **Place experiment ads on their lines** and **Start experiment ads** on, Studio places and starts the arms' ads itself:

- It creates each arm's ad, paused, in every enabled ad group of its test line (at most 20): standard ad groups in a Google Search campaign, every ad group in a Demand Gen campaign, active chat-card ad groups on ChatGPT Ads, and the line's ad group on Reddit. Once both arms' ads are placed, it starts them together.
- On Reddit it posts as the profile in `REDDIT_ADS_PROFILE`, `u/tudelu_ny` unless you change it. Business Manager must list that profile under the ad account's **Profiles**.
- Google Demand Gen ads carry a square Tudelu logo. Studio uses the square logo in the Studio library, uploaded as **This is the square Tudelu logo for ads** or tagged as the Tudelu logo, and adds it to the Google Ads account. **Ads Optimizer → Experiments** shows the logo it uses, or **Upload the square logo** when there is none: a PNG or JPEG of at least 128 × 128 pixels, ideally 1200 × 1200. Search ads don't need one.
- Each ad group's ad is recorded before it is sent. If a platform doesn't answer, Studio looks for the ad there at the next daily sync and never sends it again blindly.
- An ad a person already created in the line, from its packet under **Ad drafts**, counts as the arm's ad, and Studio adds no other.

With those switches off, add each arm's reviewed ad to its test line under **Ad drafts** once the split starts, then create and start it in the line's campaign or ad group in the platform's console from its packet.

To create the lines yourself instead, create an ad group (on X, a line item with its own campaign) with the targeting you want to test, both with the same daily budget, and register each one in the **Test** pool with its audience and location. Studio then writes each arm's ad for its line. On X, TikTok and Pinterest, create and start the two ads in the platform's console; Studio places a paused ad itself only for a Pinterest image. On Google Ads, ChatGPT Ads and Reddit, Studio places and starts them as described above. The weekly review lists the targeting it wants for each line under **Advertising lines**, as described below. The connection needs the same write access as budget changes: `ads.read` and `ads.write` on X, a TikTok Business API token for the advertiser with its creative identity ID, and a Pinterest token with ads scopes.

## Promoting winning experiments to core lines

When an experiment's variant wins, **Promote to core lines** under **Experiments** carries it into the lines the weekly budget follows. With **Promote winning experiments to core lines** on (Automation → Weekly review agent), Studio does this itself as soon as the result is in, and up to four weeks after; the weekly review can promote a winner later.

- **A winning audience, location, placement or schedule.** The winning arm's test line becomes a core line and keeps running with its ad, so the weekly allocation funds it on its qualified leads. It needs room for its daily budget in the core pool and in its platform's share, and no core line on the platform may reach the same people the same way. If the daily limits already paused the line, Studio turns it back on.
- **A winning ad.** The variant's ad is added to the platform's active core lines whose audience it was written for, beside the ads they run. Studio reviews it for paid use, places it and starts it: on Facebook, Instagram and LinkedIn as a paused ad it then starts, and on Google Ads, ChatGPT Ads and Reddit in every enabled ad group of the line. A winning style is also proposed as guidance for later ads.

Only a variant that won is promoted. When the control wins, the core lines already run what it tested.

## Targeting the weekly review recommends

Studio sets targeting only where the platform lets it and only from what the platform lists. It can't create a custom audience on any platform: a customer or company list, website visitors, people who engaged, or a lookalike. It creates lines only on Meta, LinkedIn, X, TikTok, Pinterest, Google Ads, ChatGPT Ads and Reddit, only in the Managed rollout with ad writes on, and only from targeting the platform lists. When the weekly review wants one of these tried, it writes down what to set up and why. Open **Ads Optimizer → Advertising lines → Targeting the weekly review recommends**.

- **Audience to create.** Create the audience in the ad account under exactly the name shown, from the source shown. Studio finds it by name the next time it reads the ad account (daily, or **Read targeting and audiences from the ad platforms**) and marks it **In the ad account**. The next weekly review then builds a test line from it. If Studio can't read the account's audiences, choose **I've created it**.
- **Test line to create.** Create the ad set, campaign, ad group or line item with the targeting and daily budget shown, copying the campaign, bidding and placements of the line named. Register it under **Register an advertising line** in the **Test** pool with the audience and location shown, then choose it on the recommendation and select **This is the line**. A test needs two lines, so the review usually asks for both arms.
- **Dismiss** declines a recommendation. The review doesn't ask for it again for 90 days.
- The next weekly review plans an experiment on what is ready. Run it sooner with **Run weekly analysis** under **Weekly budgets**. One platform has at most eight recommendations waiting.
- **Recommend targeting to set up** under **Automation** turns this off.

## Let Studio take steps without a person

Open **Ads Optimizer → Automation**. Each switch allows one kind of action. Off, Studio prepares the step and waits for a person. On, Studio takes it and the activity log names **automation** as who acted. A switch only removes the wait: every check, budget limit and stop still applies. **Stop ad changes** under **Monthly budget** halts every step that touches an ad platform, and **Stop all publishing** halts the reviews as well.

| Switch | What Studio does when it is on | Starts |
| --- | --- | --- |
| Plan experiments | The weekly review proposes experiments and has both arms' ads written and checked | On |
| Create test lines | The weekly review creates paused test lines on Meta, LinkedIn, X, TikTok, Pinterest, Google Ads, ChatGPT Ads and Reddit | On |
| Recommend targeting to set up | The weekly review lists an audience or a test line for you to create, where Studio can't create it | On |
| Commission media from trends | The weekly review orders new paid-only media from a trend and directs a campaign's next batch | On |
| Propose style guidance | The weekly review proposes a winning style as guidance | On |
| Promote winning experiments to core lines | A winning audience, location, placement or schedule keeps its test line running as a core line, within the core budget and the approval threshold; a winning ad is reviewed, placed and started on the platform's core lines for its audience. Within four weeks of the result; the weekly review can promote one later | On |
| Approve ads that pass every check | An ad waiting for a person's review is approved once every automated check passes | Off |
| Approve social posts that pass every check | A social post waiting for a person's review is approved and scheduled once every automated check passes | Off |
| Ask for a new caption when checks hold one | A caption the checks hold is written again to answer them, up to twice for one post | Off |
| Write a proposed experiment's ads | Each arm's ad is drafted and checked as soon as an experiment is proposed | Off |
| Turn on test lines Studio created | A paused test line planned for an experiment is turned on while it holds no ads | Off |
| Start experiments on their planned lines | The experiment starts once both arms' ads are approved and both planned lines are on | Off |
| Place experiment ads on their lines | Each arm's ad gets its paid-use review and is created paused on its line, on Meta, LinkedIn, Google Ads, ChatGPT Ads and Reddit | Off |
| Start experiment ads | Both arms' ads are started together, on Meta, LinkedIn, Google Ads, ChatGPT Ads and Reddit, once they are on their lines. From then the lines spend | Off |
| Adopt winning style guidance | A winning style becomes guidance for later ads to that audience | Off |

The first six are the weekly review's own abilities, so they start on. Everything a person did until now starts off.

- The two approval switches cover what is checked after the switch is turned on, so turning one on doesn't release a backlog. A post or ad a person stopped stays stopped.
- Studio takes the experiment steps every five minutes. A step an ad platform or a check refuses is shown on the experiment under **Experiments** and tried again after six hours. **Run experiment steps now** tries at once.
- Studio leaves a test line off when the platform saved different targeting than Studio sent. Check it and turn it on yourself.
- Budgets have no switch. In the Managed rollout Studio already applies weekly changes up to the approval threshold under **Monthly budget**. Raise the threshold to approve fewer changes by hand.
- With every switch on, an experiment runs from proposal to running ads without a person on Facebook, Instagram, LinkedIn, Google Ads, ChatGPT Ads and Reddit, and its winner is promoted to core lines.
- Studio moves a winning test line into the core budget on its own only in the Managed rollout and when the line's weekly amount is within the approval threshold. Otherwise choose **Promote to core lines** under **Experiments**.
- Convention flights, automatic promotion and the **Automatic posts** switch under **Connections** keep their own controls.

## Website outcomes

For GTM triggers, consent, platform settings and testing, see [Set up Tudelu website conversions](conversion-tags.md).

Use **Analytics** to see the results of both posts and ads. **Ads > Overview** limits the same table to paid placements and uses the ads date range. The table uses the UTC completion date. It records separate actions, so one customer can request a quote and later buy. These counts do not change platform metrics or budget decisions.

### Release setup

1. Include migration `e3170eac189d` in the normal Studio release. Set the same dedicated random `WEBSITE_EVENTS_TOKEN` of at least 32 characters on the Studio web service and the tudelu.com Next.js server. Keep it out of client code, tag managers and URLs. The website server needs HTTPS access to `https://social.tudelu.com/api/website/outcomes` through the regular ingress rules.
2. Release the website changes for `/api/website-outcomes` and the form, quote and checkout handlers. Connect the consent manager to Google Consent Mode in **GTM-TZN3BPFQ**. The [GTM listener](conversion-tags.md#2-connect-consent-first) handles `window.tudeluSetLeadAdsConsent` for the site. Both `adStorage` and `adUserData` must be granted. Revoking either clears the tab's pending data.
3. Studio adds `td_post=<platform>.<post UUID>` to supported published Tudelu links. For a manually placed link, copy **Website link for this post** from the published post. Existing posts are unchanged. Studio's paid destinations use `utm_source=<platform>&utm_medium=paid_social&utm_campaign=<line UUID>&utm_content=<creative UUID>`. Preserve the query on redirects. Paid tags take priority. A boost that reuses only the original post URL can be attributed only to that post.
4. Verify with a consented tagged visit. Complete the action and check the matching report period. Replaying a successful receipt should leave its count unchanged. Check that a failed form, incomplete quote, cancelled payment and an untagged new tab produce no new results.

### What counts

- The website associates the latest eligible link with completed actions for up to 30 days in the same browser tab. A tagged visit is evidence of a link being opened. A shared URL can also be opened by another person. Studio does not match users across devices.
- Count a plan quote after an issued receipt matches a plan-derived project group. Exclude review-only requests. Count a project inquiry after a successful contact receipt and a consultation after a saved booking or accepted time request. These are website success signals.
- A click on the team's email link opens a draft with a reference. When the message arrives, use **Analytics > Confirm a received email** and enter just the UUID after **Tudelu ref**. Confirmation time is the recorded time. Each reference works once. Unreferenced messages cannot be matched.
- Count a storefront order containing a Shop Designs item once the customer order API confirms full payment in USD. Revenue is the entire order total, including other items. A payment that redirects away or settles later can be recovered on a subsequent consented visit in that tab. Closing the tab before verification can lose that result. Refunds after recording do not automatically adjust totals.
- Studio stores a receipt digest, visit ID, source, timestamps and any paid total. The site never sends form text, customer details, drawings, payment tokens or private URLs to Studio.
