# Set up Tudelu website conversions

Use [**GTM-TZN3BPFQ**](https://tagmanager.google.com/#/container/accounts/6406209871/containers/287623457/workspaces/2/tags) for the new tags after [the website change](https://github.com/tudelu-system/tudelu-frontend/pull/3505) is deployed. The public website shares one data layer with **GTM-5FRTR999** and **GTM-KF7R9678**. The latter is also accessible from Tudelu's Google Ads Data Manager. Check existing Google destinations **AW-693480068** and **AW-18612100152** and LinkedIn Insight partner **10548204** before adding any tags. Install each base pixel once and send each event once per destination.

## Check ad clicks and website visits separately

Studio imports **Website clicks** from ad reports. For Reddit and ChatGPT, the current integrations import total ad clicks without a separate website click field. The campaign table shows those totals for context. A missing breakdown does not establish whether a website tag works. A click can happen even if the page never loads.

To measure arrivals, configure the relevant website pixels in the container. Installing an empty container sends no platform events.

1. Check the live website in GTM Preview after release. Use the consent settings below. Limit page events to eligible public pages on `tudelu.com` and `www.tudelu.com`. The site redirects www to the bare domain. For URL rules such as `/design/studio/new`, match the final hostname and path. Avoid sending query strings as custom event fields.
2. For [ChatGPT Ads](https://ads.openai.com/settings/conversions), select the existing **Tudelu website clicks** source. Install its [Web Pixel](https://developers.openai.com/ads/measurement-pixel) and initialize it before the event tag. On a consented landing page send `oaiq("measure", "page_viewed", {type: "contents"})` once. Verify **Page Viewed** in the event stream. Keep `oppref` intact on landing. Page views are separate from leads and sales.
3. In Reddit Events Manager, finish **Set up your pixel** with the Google Tag Manager option. Use the account's pixel, enable PageVisit once and check Event testing. For Meta, first confirm the website dataset and ad account in Events Manager, then check the Pixel's PageView event in Test Events. Avoid creating a duplicate dataset if one is already managed by a different business.
4. For LinkedIn, check **Signals manager > Insight Tag** for recent data, then check each conversion's associated ad sets. For other platforms, use the matching web pixel from the accounts below and verify receipt in that platform's diagnostics.
5. Test both denial and consent. If consent arrives after page load, use the consent manager's update event to fire eligible tags once. Check that refreshing consent cannot send the same page event twice. Publish the verified workspace version and confirm that the live container includes the tags.

## 1. Choose the events

In [Google Tag Manager](https://tagmanager.google.com/), open the public website workspace. Under **Triggers > New > Custom Event**, make one trigger per row. Paste the exact event name without a regular expression. Use the built-in hostname variable to limit firing to `^(www\.)?tudelu\.com$`. A conversion tag must also pass the consent checks below.

| Custom event | What has happened | Recommended use |
| --- | --- | --- |
| `tudelu_plan_quote` | The website produced a quote tied to a plan-derived canopy group. A plan upload or a review request alone does not count. | Quote lead |
| `tudelu_project_inquiry` | The contact form returned an accepted lead ID for a direct contact or project inquiry. | Inquiry lead |
| `tudelu_consultation` | The website saved a booking or accepted a request for a time. | Consultation lead, including requests awaiting scheduling |
| `tudelu_shop_purchase` | The customer order API verified full payment for a USD storefront order containing a Shop Designs item. | Purchase, once per order |
| `tudelu_email_click` | A visitor clicked the public info mailbox link. | Optional secondary metric only |

Do not also count `accepted_lead`, `contact_submit`, `lead_submit`, a thank-you page, or a button click for the same inquiry. Do not count an invoice URL, order preparation or payment start as a purchase. Do not count an email click as an email received. To confirm a received email with a Studio reference, paste the UUID from the subject in **Studio > Analytics > Confirm a received email**.

## 2. Connect consent and values

1. In **Variables > New > Data Layer Variable**, create version 2 variables named `event_id`, `transaction_id`, `value`, `amount_cents`, and `currency`. Use the same spelling for each Data Layer Variable Name. The two IDs are opaque. Map the one the platform requests. Reuse the same event ID if you add a server event for that action later.
2. Only purchase tags use money. A $129.95 sale has `value` 129.95, `amount_cents` 12995 and `currency` USD. The total includes other items in a mixed cart. Use dollars unless the destination requires cents. Never forward contact text, customer information, full page URLs with private queries, drawings, or authentication parameters as event fields.
3. Configure the site's consent manager to default to denied, set GTM consent before advertising tags run, and update it when the visitor changes choices. Require both `ad_storage` and `ad_user_data` plus any vendor-specific consent on new advertising tags. Do not assume the existing base scripts already enforce those choices. Check all containers and any scripts outside GTM.
4. The website has a separate consent callback. Your consent manager must call it with the **actual current decisions** when the site reports `tudelu:lead-ads-ready`, on initialization if already available, and again for every change, including withdrawal. Setting Google consent alone does not call this function. Wire this example to the consent manager's real decision fields. Do not hard-code a grant.

```js
function syncTudeluConsent(storageAllowed, userDataAllowed) {
  window.tudeluSetLeadAdsConsent?.({
    adStorage: storageAllowed === true ? "granted" : "denied",
    adUserData: userDataAllowed === true ? "granted" : "denied",
  });
}
```

The website emits these events for eligible consented visitors even if the URL has no Studio tags. Only a tagged Studio visit can enter the post or creative report. Keep that distinction when comparing the platforms' attributed numbers with Studio's tracked clicks.

## 3. Connect the ad accounts

In GTM choose **Tags > New**, enter the account's pixel or conversion settings, and attach the matching trigger from step 1. When a platform supports only a single Lead event, attach the three lead triggers to one tag, firing once per event. Retain the three separate actions in Studio. Choose the relevant conversion in each campaign after verifying delivery.

| Destination | Setup |
| --- | --- |
| [Google Ads and YouTube](https://support.google.com/tagmanager/answer/6105160?hl=en) | In Goals > Conversions > Summary create manual website actions for each of the three lead types and Purchase. Select Use Google Tag Manager. Copy each conversion ID and label into a Google Ads Conversion Tracking tag. Use the account's ID, verifying the existing Google tag matches it. Map transaction_id. For leads choose One and for purchases choose Every with dynamic value and currency. Check Conversion Linker coverage. Avoid importing a second copy of the same action from GA4. |
| [Facebook and Instagram](https://www.facebook.com/business/tools/meta-pixel) | In Events Manager > Data sources select the web dataset connected to the ad account. Use its Meta Pixel in GTM. Map the three lead triggers to Lead and the sale to Purchase with value, currency and event ID. If you need separate custom conversions, send a fixed parameter such as lead_type with plan_quote, project_inquiry or consultation and filter on it. Avoid URL rules for these actions. Check Test Events. |
| [LinkedIn](https://www.linkedin.com/help/lms/answer/a417886) | In Campaign Manager > Measurement > Conversion tracking create event-specific website conversions. Copy each conversion ID into the corresponding LinkedIn Insight Tag 2.0 event tag with partner 10548204, after verifying account ownership. Check that the existing base Insight Tag fires once. Associate the conversions with the intended campaigns. |
| [Reddit](https://business.reddithelp.com/s/article/share-conversions-with-gtm) | In Events Manager connect the Reddit Pixel to the web container. Choose event setup in GTM. Use Lead and Purchase. Pass the purchase value and currency, and map the conversion identifier if offered. Check Event Testing. |
| [ChatGPT Ads](https://developers.openai.com/ads/measurement-pixel) | In Conversions > Data Source create or select the Web Pixel. Use the supplied web snippet once and preserve oppref through redirects. Set up lead_created and order_created conversion events and attach them to campaigns. Use the examples below. |
| [TikTok](https://ads.tiktok.com/resources/help/article/how-to-create-tiktok-event-tags-with-google-tag-manager) | In Events Manager select the web Pixel and GTM integration. Use Lead and Purchase with value, currency and event ID. Check Test Events. Avoid duplicate legacy SubmitForm or CompletePayment tags. |
| [Pinterest](https://help.pinterest.com/en/business/article/google-tag-manager-and-pinterest-tag) | In Business > Conversions select the Pinterest tag and GTM connection. Use Lead for the lead triggers and Checkout for a completed purchase. Map order ID to transaction_id, plus value and currency. Verify in Event history. |
| [X](https://business.x.com/en/help/troubleshooting/faqs-about-pixels) | Under Tools > Events Manager choose the X Pixel. Create separate website events for leads and purchase. Use the generated event IDs or snippets in GTM after the base pixel, and check them with X Pixel Helper. |

### ChatGPT Ads example

Use separate Custom HTML tags after the base pixel has initialized. These examples assume the GTM variable names in step 2. The [OpenAI event reference](https://developers.openai.com/ads/supported-events) uses minor units. Keep the consultation request under leads because it can be awaiting scheduling.

For the three lead triggers use this tag.

```html
<script>
  oaiq("measure", "lead_created", {type: "customer_action"},
    {event_id: "{{event_id}}"});
</script>
```

For the verified purchase trigger use this tag.

```html
<script>
  oaiq("measure", "order_created", {
    type: "contents", amount: Number("{{amount_cents}}"), currency: "USD"
  }, {event_id: "{{event_id}}"});
</script>
```

## 4. Verify before publishing

1. Follow [the website release steps](ad-platform-setup.md#website-outcomes) for Studio reporting. The frontend release is required for the new events. The shared server token belongs on the two servers only. Never put it in GTM.
2. Connect GTM Preview to the public website. Start with consent denied. Confirm that no new conversion tag fires. Grant consent, then check the data layer and Tags Fired for a successful action. Check each destination's diagnostics. Test events can count in reporting. Use test destinations or pause the live conversion tags during QA.
3. Verify a rejected form, a review-only quote, a cancelled payment and a repeated receipt produce no extra conversions. Check that a private invoice or quote link loads no advertising tags. For an order, compare the verified total and currency to the receipt. A redirect or late settlement may need a return to a public page in the same tab. Closing that tab first can lose the event.
4. Use **Submit > Publish** after the checks pass. Keep email clicks out of bidding goals. Compare each platform separately. The same sale can be attributed by more than one platform.
