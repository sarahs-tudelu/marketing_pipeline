# Set up Tudelu website conversions in GTM-TZN3BPFQ

Open the [Tudelu web workspace](https://tagmanager.google.com/#/container/accounts/6406209871/containers/287623457/workspaces/2). Check **GTM-TZN3BPFQ** in the banner. [Website PR 3505](https://github.com/tudelu-system/tudelu-frontend/pull/3505) switches the public website to this single container. The website release and GTM publication are separate steps.

The initial draft contains **seven custom-event triggers, five data layer variables, one consent template and one listener tag**. The listener reads decisions from Google Consent Mode and calls the website. It does not collect consent or send a pixel. Add the consent manager and the advertising tags you want before the switch. Leave the other containers and historical reporting intact.

## 1. Preserve the destinations you need

The website change removes the embedded loaders for **GTM-5FRTR999**, **GTM-KF7R9678**, direct Google Ads and GA4 configuration, and LinkedIn Insight including its fallback image. Check each destination in its owner account. Anything you leave out can stop collecting on release.

| Previous destination | Decision before release |
| --- | --- |
| Google Ads | Confirm which account owns the campaigns and conversion actions. The previous setup referenced `AW-18612100152` and `AW-693480068`. Use only approved destinations. A GTM ID cannot substitute for an Ads conversion ID or label. |
| Google Analytics | Confirm the web stream previously identified as `G-G4WYWQFMQ8` in GA4 Admin > Data streams. Restore it in GTM if wanted, including any custom events you still use. |
| LinkedIn | Check partner ID `10548204` in Campaign Manager. The old website quote rule used a broad URL match. Preserve historical data and switch campaign associations to a tested event-specific conversion. |
| Other vendors | Reuse existing pixels attached to the correct advertiser. Check for integrations added directly by an ad platform, site builder or second tag manager before adding another base tag. |

## 2. Connect consent first

1. In **Tags > New**, select the template for your consent management platform (CMP). If no CMP is in use, choose and configure one that supports Google Consent Mode v2. Connect the correct site configuration. Set its trigger to **Consent Initialization - All Pages**. Keep the advertising and analytics defaults denied. Have it restore saved decisions and send updates for each choice, including withdrawal. Leave marketing tags off until this works.
2. Leave **Tudelu - Sync consent to website** on **Tudelu - Consent bridge** only, once per page. The website queues denied defaults before Google starts. On `tudelu_consent_ready` the listener checks `ad_storage` and `ad_user_data` and subscribes to changes. When both are granted it calls `window.tudeluSetLeadAdsConsent`. Withdrawing either after a grant clears pending attribution and stops new website outcomes. Avoid adding a second callback or a hard-coded grant.
3. In every advertising base and event tag, open **Advanced Settings > Consent Settings**. Require both `ad_storage` and `ad_user_data`, plus any applicable vendor or personalization consent. Apply the CMP's vendor-specific opt-out controls to already loaded scripts. GTM firing rules alone cannot unload a library. Verify withdrawal in the browser. For GA4, use the visitor's **analytics** choice and the CMP's analytics-ready event, so analytics-only visitors can be counted separately.
4. Keep private query strings, URLs with tokens, names, contact fields, form contents, drawings, and server credentials out of tag fields. Disable unnecessary automatic form capture, automatic event detection and advanced matching. Use explicit success events. If an integration creates an **All Pages** base or extra event tags, review and replace those triggers before publishing.

[Google consent setup](https://developers.google.com/tag-platform/security/guides/consent) · [Tag Assistant consent checks](https://developers.google.com/tag-platform/security/guides/consent-debugging) · [Consent APIs](https://developers.google.com/tag-platform/tag-manager/templates/api)

## 3. Reuse the prepared GTM triggers

In **Tags > New**, choose a tag type, set the destination ID, then open **Triggering**. Pick the existing named trigger. If navigation is collapsed, select **Show more** to see Triggers and Variables. All seven triggers use an exact event name and the Page Hostname filter `^(www\.)?tudelu\.com$`. The www site redirects to the bare domain.

| Existing trigger | Data layer event | When to use it |
| --- | --- | --- |
| Tudelu - Consent bridge | `tudelu_consent_ready` | The listener only. Advertising permission is still unknown at startup. |
| Tudelu - Base pixels | `tudelu_ads_ready` | Initialize each vendor and count one eligible landing per browser document after both grants. This event does not repeat on client-side navigation. |
| Tudelu - Plan quote | `tudelu_plan_quote` | Lead when a plan-derived canopy group produces a quote. Uploads and review requests alone do not count. |
| Tudelu - Project inquiry | `tudelu_project_inquiry` | Lead after a successful direct contact or project inquiry returns an accepted lead ID. |
| Tudelu - Consultation | `tudelu_consultation` | Lead after a saved booking or accepted time request. Some requests still await scheduling. |
| Tudelu - Shop purchase | `tudelu_shop_purchase` | Purchase after server verification of a fully paid USD Shop Designs order. The total includes other items in a mixed cart. |
| Tudelu - Email click | `tudelu_email_click` | Optional secondary metric for a click on the public info email link. Keep it out of lead and purchase goals. |

Use **Once per page** on base tags and **Once per event** on conversion tags. For a single Lead event attach the three lead triggers to the same tag as alternatives. For three distinct actions use one trigger per action. Avoid counting both versions. Exclude `accepted_lead`, `contact_submit`, submit buttons, URL visits, checkout starts and invoice views from these same goals.

| Existing GTM variable | Map it to |
| --- | --- |
| `{{event_id}}` | The unique event or deduplication ID where supported. Reuse it for a server copy of the same event. |
| `{{transaction_id}}` | The order or transaction identifier. Purchases use an opaque receipt. |
| `{{value}}`, `{{currency}}` | Purchase amount in dollars and currency, e.g. 129.95 and USD. |
| `{{amount_cents}}` | Purchase amount in minor units, e.g. 12995 for the same sale in ChatGPT Ads. |

The five variables use version 2 and the same data layer keys as their names. Money is cleared on nonpurchase outcomes. A vendor's fixed conversion label or event code identifies what to count. The website's event ID identifies a single occurrence.

## 4. Set up the destinations

### Google Ads and YouTube

1. In **Google Ads > Goals > Conversions > Summary**, create manual website actions for the three lead types and a purchase. Use **One** for leads and **Every** with variable value for purchases. Select **Use Google Tag Manager** and copy each conversion ID and label.
2. In GTM add one **Google tag** for the approved Ads destination on **Tudelu - Base pixels**. Check Conversion Linker coverage and add it on that trigger if required. Check any existing linked destinations before creating another Google tag.
3. Add a **Google Ads Conversion Tracking** tag per action. Enter the ID and label and map `{{transaction_id}}`. On purchases map `{{value}}` and `{{currency}}`. Assign only the matching trigger. YouTube campaigns managed in the same account share these conversions.
4. Check Tag Assistant and the conversion diagnostics. Avoid a second primary GA4 import of the same goal. A visit to `/design/studio/new` alone does not verify a quote.

[Google Ads conversions in GTM](https://support.google.com/tagmanager/answer/6105160?hl=en)

### Google Analytics 4, if retained

1. Use the verified stream ID in a Google tag or link it to an existing Google tag. Use analytics consent for the analytics destination. Check that only one page view is sent, including after delayed consent.
2. Add GA4 Event tags for `generate_lead` and `purchase` with their matching triggers and purchase fields. Check **DebugView**. Recreate other useful events such as `resource_download` individually. The website helper now only pushes to the data layer.

[GA4 setup](https://support.google.com/tagmanager/answer/9442095) · [GA4 event tags](https://support.google.com/tagmanager/answer/13034206)

### Facebook and Instagram

1. In **Meta Events Manager > Data sources**, select the web dataset and check the ad account connection. If needed, use **Connect data > Web** to create the business's pixel. Use one dataset for both placements when they share that advertiser.
2. Put the Meta Pixel base code in a GTM Custom HTML tag or use a trusted integration. Fire it on **Base pixels** and check whether the supplied code already sends `PageView`. Send it only once.
3. Add `Lead` on the three lead triggers and `Purchase` on the payment trigger with value, currency and event ID. Distinguish lead types with a fixed type parameter if needed. Verify in **Test Events**.

[Meta Pixel events](https://developers.facebook.com/docs/meta-pixel/implementation/conversion-tracking/)

### LinkedIn

1. In **Campaign Manager > Signals Manager**, confirm the Insight Tag partner ID. In GTM add **LinkedIn Insight Tag 2.0** with that partner ID on **Base pixels**.
2. Under **Measurement > Conversion tracking**, create event-specific Insight Tag conversions. Copy the numeric conversion ID for each. Create a separate GTM event tag with the matching partner ID, conversion ID and exact success trigger.
3. Verify the base and event requests, then associate the conversions with the intended campaigns or ad sets. Remove the broad website-visit rule from lead optimization after the replacement is verified. Keep past results available.

[LinkedIn event-specific conversions in GTM](https://www.linkedin.com/help/lms/answer/a417886)

### Reddit

1. In **Events Manager**, select the Reddit Pixel and choose Google Tag Manager setup. Use the existing pixel ID. In GTM send `PageVisit` once on **Base pixels**.
2. Add `Lead` and `Purchase` on their matching triggers. Map value, currency and the conversion identifier where supported.
3. In **Event Testing**, use a test ID where available. Verify the payload and remove the test ID before publishing.

[Reddit GTM setup](https://business.reddithelp.com/articles/Knowledge/capi-pixel-gtm) · [Event testing](https://business.reddithelp.com/s/article/verify-events-in-the-events-manager)

### ChatGPT Ads

1. In [Conversions](https://ads.openai.com/settings/conversions) select the **Tudelu website clicks** Web Pixel source. Copy the current browser snippet into a GTM Custom HTML tag on **Base pixels**. Preserve `oppref` through redirects. Initialize the pixel once. If the snippet omits a page measurement, add `oaiq("measure", "page_viewed", {type: "contents"})` after initialization inside the script.
2. Create separate Custom HTML tags for the lead and purchase calls below. Fire only after the base initializes. Keep consultations under leads because they can be requests awaiting confirmation.
3. Check the event stream for **Page Viewed**, lead and purchase separately. Choose the desired conversion in the campaign once validated.

[Measurement Pixel](https://developers.openai.com/ads/measurement-pixel) · [Event names and amounts](https://developers.openai.com/ads/supported-events)

Use this tag on all three lead triggers.

```html
<script>
  oaiq("measure", "lead_created", {type: "customer_action"},
    {event_id: "{{event_id}}"});
</script>
```

Use this tag only on **Shop purchase**.

```html
<script>
  oaiq("measure", "order_created", {
    type: "contents", amount: Number("{{amount_cents}}"), currency: "USD"
  }, {event_id: "{{event_id}}"});
</script>
```

### TikTok

1. In **Events Manager > Web**, select the account's pixel or connect a web data source. Choose GTM setup. Configure one TikTok base pixel on **Base pixels**. Check for an automatic page view.
2. Use TikTok event tags for `Lead` and `Purchase` with the lead and sale triggers. Include value and currency only on purchases. Map the event ID where available.
3. Check **Test Events**. Avoid parallel legacy `SubmitForm` or `CompletePayment` tags for those same actions.

[TikTok Pixel and GTM](https://ads.tiktok.com/resources/help/article/how-to-set-up-tiktok-pixel-in-google-tag-manager) · [Updated event names](https://ads.tiktok.com/resources/help/article/how-to-adopt-tiktoks-updated-standard-events)

### Pinterest

1. In **Business > Conversions**, select the Pinterest tag ID and GTM connection. Configure the Pinterest base tag on **Base pixels**. Confirm one page visit.
2. Add `Lead` and `Checkout` tags. Pinterest Checkout means completed payment. Use **Shop purchase**, mapping order ID, value and currency.
3. Verify the events in **Event history** or Pinterest Tag Helper.

[Pinterest GTM setup](https://help.pinterest.com/en-gb/business/article/google-tag-manager-and-pinterest-tag) · [Event definitions](https://help.pinterest.com/en/business/article/track-conversions-with-pinterest-tag)

### X

1. In **X Ads > Tools > Events Manager**, select or create the X Pixel. Install its base code in GTM on **Base pixels**.
2. Create lead and purchase events in X. Paste each generated event ID or snippet into its own GTM event tag. Fire after the base on the matching success trigger. Pass purchase amount and currency when supported.
3. Check **X Pixel Helper** and the event status in Events Manager.

[X website conversions](https://business.x.com/en/advertising/campaign-types/website-conversions) · [Pixel Helper](https://business.x.com/en/help/troubleshooting/faqs-about-pixels)

### Microsoft Advertising

1. In **Conversions > UET tags**, select the site's UET tag ID. Use the Microsoft Advertising UET tag in GTM to send one page load on **Base pixels**.
2. Create an event conversion goal per action and a matching UET custom event tag. Use the exact website event name as the event action on both sides, for example `tudelu_plan_quote`. Match the corresponding trigger.
3. For the purchase goal choose variable revenue and map `{{value}}` to revenue and `{{currency}}` to currency. Check with UET Tag Helper and the goal status.

[UET installation](https://help.ads.microsoft.com/apex/index/3/en/56688) · [Variable revenue](https://help.ads.microsoft.com/apex/index/3/en/56687)

## 5. Coordinate release and verification

1. Prepare the consent manager and chosen destinations in the draft. Review **Workspace Changes** and keep a rollback version. Do not import another container or enable automatic publishing by an integration.
2. Follow the [Studio release steps](ad-platform-setup.md#release-setup) for the server token and reporting. The website release must include the new container before GTM Preview can test the new events on the public domain. Coordinate Preview and publication with deployment to minimize the gap. The owner handles release.
3. Use **Preview** and connect to the final public URL. Test with vendor test modes or test destinations. Preview can still send real conversion events. Check that only GTM-TZN3BPFQ loads, denied choices suppress ad pixels, both grants send one landing, repeated consent sends no duplicate, and withdrawal blocks later outcomes.
4. Check one accepted inquiry, quote, consultation and verified test sale. Inspect values and transaction IDs in both GTM and the platform. Failed forms, upload-only quotes, cancelled payments and repeat receipts must produce no additional conversions. Check private links with synthetic tokens only. A late payment may need a return to a public page in the same tab before the event can be verified.
5. After validation, remove test IDs, review all changes and use **Submit > Publish**. Confirm live receipt in each destination before moving campaign goals. Recheck a real tagged landing and the correct report dates. If measurement breaks, inspect the container version and website release together.

## How the numbers relate to Studio

Studio imports ad clicks from platform reports. Reddit and ChatGPT currently supply total clicks to Studio without a separate website-click breakdown. A pixel measures arrivals and later actions. It cannot recreate a missing click breakdown. The same purchase can receive credit from several advertisers.

Eligible website actions can reach GTM without Studio attribution. For a post or paid creative to receive credit in Studio, preserve its `td_post` or Studio campaign parameters and complete the server setup. An email link click is only intent. Confirm a received email with the subject reference under **Studio > Analytics > Confirm a received email**.
