# Connect paid advertising platforms to Ads Optimizer

These connections bring existing USD advertising campaigns into **Ads Optimizer → Reporting**. Create campaigns, targeting and ads in the provider's console. Studio imports daily performance, attributes CRM leads using the line's tracking URL, and applies approved changes to supported daily budgets. Google Ads and YouTube Ads use one authorization and share the Google network allocation ceiling.

## Developer console setup

The callback URLs below use Tudelu's documented production origin, `https://social.tudelu.com`. If your `APP_BASE_URL` differs, replace the origin and keep the path exactly as printed. Studio also shows the configured callback under each connection. Register an HTTPS web application callback and complete consent in the same browser session you used to sign in to Studio.

### Google Ads

1. Select the Google Cloud project that will own the OAuth client. In **APIs & Services → Library**, enable **Google Ads API**. On its overview page, apply for **Explorer** or higher access to production advertisers. Google moved developer-token access to Cloud projects in September 2026. [Google Cloud API Library](https://console.cloud.google.com/apis/library/googleads.googleapis.com) · [Google project setup](https://developers.google.com/google-ads/api/docs/oauth/cloud-project) · [Access levels](https://developers.google.com/google-ads/api/docs/api-policy/access-levels)
2. In **Google Auth Platform**, fill in **Branding**, choose the **Audience**, and add `https://www.googleapis.com/auth/adwords` under **Data Access**. During external testing, add the consenting advertiser as a test user. For ongoing operation, publish the OAuth app and complete any verification Google requires. External apps in testing can receive refresh tokens that expire after seven days. [Web OAuth setup](https://developers.google.com/identity/protocols/oauth2/web-server) · [Token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)
3. Under **Clients → Create client**, choose **Web application**. Add `https://social.tudelu.com/oauth/google_ads/callback` under **Authorized redirect URIs**. Save the client ID as `GOOGLE_ADS_CLIENT_ID` and the secret as `GOOGLE_ADS_CLIENT_SECRET`.
4. If the consenting user accesses the advertiser through a manager account, set `GOOGLE_ADS_LOGIN_CUSTOMER_ID` to that manager's ten digits. In Studio, authorize **Google Ads and YouTube Ads** as a user with access to the target advertiser. Use the advertiser's customer ID when registering a line. [Google Ads manager header](https://developers.google.com/google-ads/api/rest/auth)

### YouTube Ads

Use the same Google Cloud app, callback, credentials and Studio authorization as Google Ads. For an existing Google Ads **Video** campaign, select **YouTube Ads** when registering the line. Reporting covers the whole campaign, including Google video partners if enabled. Use a campaign with a dedicated daily budget. Manage its budget and pauses in Google Ads. Studio refreshes that commitment during reporting so the allocator can account for it. For a **Demand Gen** campaign that also serves on YouTube, register the whole campaign once under **Google Ads**. [Google Video campaign API support](https://developers.google.com/google-ads/api/docs/video/overview)

To link a channel you own, open **YouTube Studio → Settings → Channel → Advanced settings → Link account**. Enter the advertiser's Google Ads customer ID, select permissions and save. Have the Google Ads account owner approve the request. [Google's channel linking instructions](https://support.google.com/google-ads/answer/3063482)

### Microsoft Advertising

1. In **Microsoft Entra admin center → App registrations → New registration**, choose accounts in any organizational directory and personal Microsoft accounts. Select the **Web** platform and register `https://social.tudelu.com/oauth/microsoft_ads/callback`. Copy the **Application (client) ID** into `MICROSOFT_ADS_CLIENT_ID`. [Entra app registrations](https://go.microsoft.com/fwlink/?linkid=2083908) · [Register an Advertising application](https://learn.microsoft.com/en-us/advertising/guides/authentication-oauth-register)
2. Under **Certificates & secrets → Client secrets**, create a secret and save its **Value** as `MICROSOFT_ADS_CLIENT_SECRET`. The web flow requests delegated `https://ads.microsoft.com/msads.manage` and `offline_access`. If your tenant restricts user consent, have its administrator grant the delegated permission. [Microsoft Advertising OAuth](https://learn.microsoft.com/en-us/advertising/guides/authentication-oauth)
3. Sign in to the **Microsoft Advertising Developer Portal** as a Super Admin and request the production developer token. Set `MICROSOFT_ADS_DEVELOPER_TOKEN`. Authorize **Microsoft Advertising** in Studio with a Microsoft identity that can access the advertiser. Use the numeric account ID (`aid` in the Advertising UI URL) and a Search campaign with its own daily budget. Studio reads the parent customer ID from the account. [Developer Portal](https://developers.ads.microsoft.com/Account) · [Microsoft Advertising developer token and account IDs](https://learn.microsoft.com/en-us/advertising/guides/get-started)

### Amazon Ads

1. Apply for **Amazon Ads API** access for your own advertiser, or for partner access if you serve clients. Complete Amazon's approval process and associate your Login with Amazon (LWA) client with the approved API account. [Amazon Ads API registration](https://advertising.amazon.com/about-api)
2. In the Amazon Developer Console, open **Login with Amazon → Security Profiles**. Select or create the approved profile. Under **Web Settings**, register `https://social.tudelu.com/oauth/amazon_ads/callback` as an **Allowed Return URL**. Set `AMAZON_ADS_CLIENT_ID` and `AMAZON_ADS_CLIENT_SECRET` from that profile. [LWA console](https://developer.amazon.com/loginwithamazon/console/site/lwa/overview.html) · [LWA security profile setup](https://developer.amazon.com/docs/login-with-amazon/register-web.html)
3. In Studio, authorize **Amazon Ads** as an advertiser user and grant `advertising::campaign_management`. Choose **View Amazon advertiser profile IDs** to see the USD profiles returned by the North America Ads API. Use the **advertiser profile ID** and a **Sponsored Products** campaign ID. The optimizer currently supports USD profiles on the North America endpoint. The app's security profile and the advertiser's numeric profile ID serve different purposes. [Authorization grants](https://advertising.amazon.com/API/docs/en-us/guides/account-management/authorization/authorization-grants) · [Amazon's API examples](https://github.com/amzn/ads-advanced-tools-docs/tree/main/postman)

### ChatGPT Ads

Sign in to **OpenAI Ads Manager**, select the advertiser, and complete advertiser onboarding if needed. Under **Settings → API keys**, create an **Advertiser API key** for that account. Store it as `OPENAI_ADS_API_KEY`. This connection uses the key directly. Choose **View ChatGPT ad account ID** in Studio to read the account ID and currency from `GET /v1/ad_account`. Use an existing campaign with a daily spending limit. The optimizer validates the key's account ID and currency before using campaign data. [Ads Manager settings](https://ads.openai.com/settings) · [Advertiser API setup and key verification](https://developers.openai.com/ads/api-overview) · [Campaign budget types](https://developers.openai.com/ads/bidding-and-budgets)

### Reddit Ads

1. As a verified business administrator, open **Reddit Ads Manager → Business → Developer Portal**. Create a developer application, enter its name and web details, and register `https://social.tudelu.com/oauth/reddit_ads/callback`. Copy the app ID and secret into `REDDIT_ADS_CLIENT_ID` and `REDDIT_ADS_CLIENT_SECRET`. [Reddit developer applications](https://ads.reddit.com/business/developer-applications) · [Create a Reddit Ads developer application](https://ads-api.reddit.com/docs/v3/guides/quick-start/create-dev-app)
2. Set `REDDIT_ADS_USER_AGENT` to a descriptive value, for example `web:tudelu-social-studio:1.0 (by /u/YOUR_USERNAME)`. In Studio, authorize **Reddit Ads** with a user who can access the ad account. The app requests permanent authorization for `adsread` and `adsedit`. Register an ad group with its own daily spend goal. [Reddit authentication](https://ads-api.reddit.com/docs/v3/guides/quick-start/authenticate) · [Ads API user-agent guidance](https://ads-api.reddit.com/docs/v3/api/reddit-advertising-api)

## Register and verify a line

1. Put the listed values in the web and worker environments. The Droplet supports Google Secret Manager references for credentials. OAuth needs the existing `APP_BASE_URL` and `TOKEN_ENCRYPTION_KEY`. Apply the repository's Alembic migration during your normal release. For a first read-only sync, set `ADS_ENABLED=true`, keep `ADS_WRITES_ENABLED=false` and use **Recommend only**. [Configuration reference](configuration.md)
2. In **Ads Optimizer → Reporting**, open the connections section, authorize the relevant apps, then open **Register an advertising line**. Choose the Studio campaign, enter the current daily budget in dollars and use the IDs below. Start with an active line in the core pool.

   | Studio platform | Ad account ID | Reporting object ID and budget object ID |
   | --- | --- | --- |
   | Google Ads | Advertiser customer ID | Same campaign ID in both fields. Budget management requires a dedicated daily budget. |
   | YouTube Ads | Google Ads advertiser customer ID | Same Video campaign ID in both fields. Core reporting only. |
   | Microsoft Advertising | Numeric advertising account ID | Same Search campaign ID in both fields. |
   | Amazon Ads | Numeric advertiser profile ID | Same Sponsored Products campaign ID in both fields. |
   | ChatGPT Ads | Ad account ID returned by `/v1/ad_account` | Same campaign ID in both fields. |
   | Reddit Ads | Full Reddit ad account ID, including its prefix | Same ad group ID in both fields. |

3. Choose **Refresh provider metrics**. Microsoft and Amazon prepare downloadable reports. Studio shows **Provider report pending** and the worker checks every five minutes. Wait for **Synced through** to reach yesterday, then compare a completed day's spend, impressions and clicks with the provider console. Reddit uses UTC days. Amazon's conversion count is seven-day attributed purchases. Reddit counts click- and view-attributed leads. The optimizer calculates qualified leads from the separate CRM import. [OpenAI reporting](https://developers.openai.com/ads/reporting) · [Microsoft reporting](https://learn.microsoft.com/en-us/advertising/reporting-service/submitgeneratereport) · [Reddit reporting](https://ads-api.reddit.com/docs/v3/api/get-a-report)
4. For ad formats that accept an external destination, copy the UTM campaign ID shown on the line. While signed into Studio, open `/api/ads/lines/LINE_ID/tracking?url=ENCODED_HTTPS_DESTINATION` with that ID and a URL-encoded landing page. Use the returned tagged URL in the native ad. Amazon Sponsored Products typically sends shoppers to Amazon, so Studio CRM attribution depends on whether your sales flow actually captures a matching touch.
