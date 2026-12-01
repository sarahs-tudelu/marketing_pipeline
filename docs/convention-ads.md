# Convention ads

Open **Convention ads** at `/admin/conventions` and select **Scan official calendars**. The finder reads the NAHB and AGC meeting calendars, the International Home Furnishings Representatives Association’s market calendar, Emerald’s Design & Construction directory, and the World of Concrete, International Surface Event, HD Expo and ICFF show pages. The initial sources cover US events. Source links accompany every listing.

Filter by industry, select a convention, and check the dates and venue against the organizer listing. Some organizers include education days. Confirm the venue coordinates and IANA time zone. For an unfamiliar venue, **Find the venue on a map** opens a search using its name and city. The starting defaults are a five-mile radius and the full show dates. Set the lead days and local start and end times as needed. Delivery runs continuously. A midnight end includes the entire final show day.

Choose a Facebook or Instagram Studio post to plan a flight. Before scheduling, select the staged Meta creative for that post, cleared for paid use through the event. The **Ad creative** tab in Ads Optimizer lists paid reviews and staging actions. Previously saved drafts can be linked by selecting their Studio creative and saving again. Enter the total USD budget and choose **Save flight for review**. The review shows the pin, radius, dates, time zone, budget and creative. **Schedule up to … in Meta** authorizes Meta to spend up to that lifetime budget. Facebook and Instagram can reach people near the venue, including local residents. Meta controls ad review, delivery and actual spend.

## Configuration

Use the project's normal migration workflow to upgrade to head. Local discovery and flight planning work with an empty ad configuration. The Ads optimizer reads this same calendar for its 14-day seasonality review. Each matching flight carries its saved state, local delivery window and lifetime budget. [Budget allocation guide](../ad_optimizer/README.md)

| Setting | Purpose |
| --- | --- |
| `CONVENTION_DAILY_SCAN` | Set to `true` to scan at worker startup and every 24 hours. The scan button is also available. |
| `CONVENTION_META_ACCOUNT_ID` | Numeric ID of an active Meta ad account billed in USD. |
| `CONVENTION_META_CAMPAIGN_ID` | Active awareness campaign in that account. Use ad-set budgets and disable budget sharing. |
| `META_PAGE_ID` | Numeric ID of the business Page for the local awareness ad. |
| `META_ADS_TOKEN` | Dedicated Marketing API access token with `ads_management` access to the account and Page. Studio also accepts the earlier `CONVENTION_META_TOKEN` when this field is empty. |
| `META_API_VERSION` | The Studio Graph API version. |

Paid scheduling requires authenticated Studio admin access. Paused Meta platforms and the global publishing stop block new submissions. To stop an accepted Meta schedule, use **Pause ad set in Meta** on the flight or pause it in Ads Manager. Meta enforces its stored end time even while Studio is offline. [Meta local ads guide](https://developers.facebook.com/docs/marketing-api/guides/event-ads/v2.6/)

## Calendar updates and delivery history

Construction Super Conference uses its own venue page for dates and location. Studio gives a dedicated organizer page precedence over a directory card for the same show series and flags directory-only locations for verification. [Construction Super Conference venue](https://constructionsuperconference.com/hotel/hotel-accommodations/)

Successful source reads are cached for six hours. The finder respects robots rules, limits response sizes and reports failures for each source separately. A failed scan retains the previous listings for inspection. New flight submissions need a successful source check within the last 36 hours and a matching reviewed listing.

If a successful scan sees a changed or withdrawn listing, Studio requests a pause on its scheduled ad set and records the outcome. If a source becomes unavailable, Studio alerts the operator. Check active placements in Ads Manager during an outage. To replace a paused placement, review the updated plan and enter a new budget that accounts for prior spend.

Studio creates a paused ad set, attaches the creative and reads back the radius, schedule, budget and creative before activating the placement. An interrupted or uncertain submission keeps its event identifier and known Meta IDs. Search Ads Manager for that event identifier to reconcile the result. Studio displays the last confirmed action. Ads Manager shows current delivery and billing.
