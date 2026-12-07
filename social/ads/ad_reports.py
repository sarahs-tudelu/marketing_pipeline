"""Daily results for each ad on a registered line, read from the platform's ad-level reporting.

Each row names the ad by the platform's ID. Interaction counts the platform doesn't report stay None,
so the page can tell "none" from "not reported". Microsoft Advertising and ChatGPT Ads report whole
lines only.
"""

import json
from datetime import date, datetime, time, timedelta, timezone

from .campaign_providers import GoogleAds, RedditAds, match_id
from .providers import SocialAdsAPI, cents, li_date

PAGES = 100
SUPPORTED = {"meta", "linkedin", "x", "tiktok", "pinterest", "google", "reddit"}


def row(remote_id, day, spend, impressions, clicks, conversions, *, name="", url="", engagements=None,
        reactions=None, comments=None, shares=None, saves=None, video_views=None):
    if not str(remote_id or "").strip():
        raise ValueError("The platform returned an ad without an ID.")

    def count(value):
        return None if value is None else int(float(value))

    return dict(
        remote_id=str(remote_id), name=str(name or "")[:300], url=str(url or ""), day=day, spend=spend,
        impressions=int(impressions or 0), clicks=int(clicks or 0), conversions=float(conversions or 0),
        engagements=count(engagements), reactions=count(reactions), comments=count(comments),
        shares=count(shares), saves=count(saves), video_views=count(video_views),
    )


def supported(line):
    return line.network in SUPPORTED


def ad_report(api, start, end):
    """Rows for every ad that delivered on the line between start and end, inclusive."""
    network = api.line.network
    if isinstance(api, GoogleAds):
        return _google(api, start, end)
    if isinstance(api, RedditAds):
        return _reddit(api, start, end)
    if not isinstance(api, SocialAdsAPI) or network not in SUPPORTED:
        raise ValueError(f"{api.line.platform} reports this line as a whole.")
    api.check_currency()
    return {"meta": _meta, "linkedin": _linkedin, "x": _x, "tiktok": _tiktok, "pinterest": _pinterest}[network](
        api, start, end
    )


def _meta(api, start, end):
    line, result, after = api.line, [], None
    for _ in range(PAGES):
        params = {
            "level": "ad",
            "fields": "account_id,account_currency,ad_id,ad_name,spend,impressions,clicks,actions",
            "time_increment": 1,
            "use_unified_attribution_setting": "true",
            "limit": 500,
            "time_range": json.dumps({"since": str(start), "until": str(end)}),
        }
        if after:
            params["after"] = after
        data = api.request("GET", f"/{line.report_id}/insights", params=params)
        for r in data["data"]:
            if r["account_currency"] != "USD" or str(r["account_id"]) != line.account.removeprefix("act_"):
                raise ValueError("Meta reporting account mismatch.")
            # Meta lists only the actions that happened, so a missing action is zero.
            actions = {a["action_type"]: a["value"] for a in r.get("actions", [])}

            def action(key):
                return actions.get(key, 0)

            result.append(row(
                r["ad_id"], r["date_start"], cents(r["spend"]), r["impressions"], r["clicks"],
                actions.get("lead", actions.get("offsite_conversion.fb_pixel_lead", 0)),
                name=r.get("ad_name", ""), engagements=action("post_engagement"),
                reactions=action("post_reaction"), comments=action("comment"), shares=action("post"),
                saves=action("onsite_conversion.post_save"), video_views=action("video_view"),
            ))
        paging = data.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not after:
            return result
    raise ValueError("Meta ad reporting pagination limit reached.")


def _linkedin(api, start, end):
    line = api.line
    api.request("GET", api.path)  # An unauthorized analytics read can look like an empty report.
    data = api.request(
        "GET",
        "/adAnalytics",
        params={
            "q": "analytics",
            "pivot": "CREATIVE",
            "timeGranularity": "DAILY",
            "dateRange": f"(start:{li_date(start)},end:{li_date(end)})",
            "campaigns": f"List(urn:li:sponsoredCampaign:{line.report_id})",
            "fields": "dateRange,pivotValues,costInLocalCurrency,impressions,clicks,externalWebsiteConversions,"
                      "totalEngagements,likes,comments,shares,videoViews",
        },
    )
    result = []
    for r in data["elements"]:
        [creative] = r["pivotValues"]
        result.append(row(
            creative, date(**r["dateRange"]["start"]), cents(r["costInLocalCurrency"]), r.get("impressions", 0),
            r.get("clicks", 0), r.get("externalWebsiteConversions", 0),
            engagements=r.get("totalEngagements", 0), reactions=r.get("likes", 0), comments=r.get("comments", 0),
            shares=r.get("shares", 0), video_views=r.get("videoViews", 0),
        ))
    return result


def x_values(metrics, day_count):
    """Read X's per-day metric arrays. Conversion metrics split into engagement and view attribution."""

    def value(key, i):
        values = metrics.get(key)
        if isinstance(values, dict):
            return sum((part[i] or 0) for k in ("post_engagement", "post_view") if (part := values.get(k)))
        return (values[i] or 0) if values else 0

    return [lambda key, i=i: value(key, i) for i in range(day_count)]


def _x(api, start, end):
    line = api.line
    promoted = getattr(api, "promoted_tweets", None)
    if promoted is None:
        promoted, cursor = {}, None
        for _ in range(PAGES):
            params = {"line_item_ids": line.report_id, "count": 1000, "with_deleted": "true"}
            if cursor:
                params["cursor"] = cursor
            data = api.request("GET", f"/accounts/{line.account}/promoted_tweets", params=params)
            for r in data["data"]:
                if str(r.get("line_item_id", line.report_id)) != line.report_id:
                    raise ValueError("Unexpected X line item.")
                promoted[str(r["id"])] = str(r.get("tweet_id", ""))
            cursor = data.get("next_cursor")
            if not cursor:
                break
        else:
            raise ValueError("X promoted post pagination limit reached.")
        api.promoted_tweets = promoted

    def instant(day):
        return datetime.combine(day, time.min, api.zone).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    ids, result, count = list(promoted), [], (end - start).days + 1
    for i in range(0, len(ids), 20):
        batch = ids[i:i + 20]
        data = api.request(
            "GET",
            f"/stats/accounts/{line.account}",
            params={
                "entity": "PROMOTED_TWEET",
                "entity_ids": ",".join(batch),
                "metric_groups": "BILLING,ENGAGEMENT,VIDEO,WEB_CONVERSION",
                "granularity": "DAY",
                "placement": "ALL_ON_TWITTER",
                "start_time": instant(start),
                "end_time": instant(end + timedelta(days=1)),
            },
        )
        for r in data["data"]:
            if r["id"] not in batch or len(r["id_data"]) != 1:
                raise ValueError("Ambiguous X daily stats.")
            for offset, value in enumerate(x_values(r["id_data"][0]["metrics"] or {}, count)):
                if not any(value(k) for k in ("billed_charge_local_micro", "impressions", "clicks", "engagements")):
                    continue  # X returns every day of the window. Keep the days the ad delivered.
                result.append(row(
                    r["id"], start + timedelta(days=offset), cents(value("billed_charge_local_micro"), True),
                    value("impressions"), value("clicks"), value("conversion_sign_ups"),
                    name="Post " + promoted[r["id"]] if promoted[r["id"]] else "", engagements=value("engagements"),
                    reactions=value("likes"), comments=value("replies"), shares=value("retweets"),
                    video_views=value("video_total_views"),
                ))
    return result


def _tiktok(api, start, end):
    line, result = api.line, []
    for page in range(1, PAGES + 1):
        data = api.request(
            "GET",
            "/report/integrated/get/",
            params={
                "advertiser_id": line.account,
                "report_type": "BASIC",
                "data_level": "AUCTION_AD",
                "dimensions": '["ad_id","stat_time_day"]',
                "metrics": json.dumps(["ad_name", "adgroup_id", "spend", "impressions", "clicks", "conversion",
                                       "likes", "comments", "shares", "video_play_actions"]),
                "page": page,
                "page_size": 1000,
                "filtering": json.dumps(
                    [{"field_name": "adgroup_ids", "filter_type": "IN", "filter_value": json.dumps([line.report_id])}]
                ),
                "start_date": str(start),
                "end_date": str(end),
            },
        )
        for r in data["list"]:
            m = r["metrics"]
            if str(m.get("adgroup_id", line.report_id)) != line.report_id:
                raise ValueError("Unexpected TikTok ad group.")
            result.append(row(
                r["dimensions"]["ad_id"], r["dimensions"]["stat_time_day"][:10], cents(m["spend"]),
                m["impressions"], m["clicks"], m.get("conversion", 0), name=m.get("ad_name", ""),
                reactions=m.get("likes"), comments=m.get("comments"), shares=m.get("shares"),
                video_views=m.get("video_play_actions"),
            ))
        if page >= data["page_info"]["total_page"]:
            return result
    raise ValueError("TikTok reporting pagination limit reached.")


def _pinterest(api, start, end):
    line = api.line
    ready = api.request("GET", "/resources/metrics_ready_state", params={"date": str(end)})
    if not (ready.get("conversion_metrics_ready") and ready.get("non_conversion_metrics_ready")):
        raise ValueError("Pinterest is still preparing this reporting date.")
    ads, bookmark = {}, None
    for _ in range(PAGES):
        params = {"ad_group_ids": line.report_id, "entity_statuses": "ACTIVE,PAUSED,ARCHIVED", "page_size": 250}
        if bookmark:
            params["bookmark"] = bookmark
        data = api.request("GET", f"/ad_accounts/{line.account}/ads", params=params)
        for r in data["items"]:
            match_id(r["ad_group_id"], line.report_id)
            ads[str(r["id"])] = r.get("name") or ""
        bookmark = data.get("bookmark")
        if not bookmark:
            break
    else:
        raise ValueError("Pinterest ad pagination limit reached.")
    ids, result = list(ads), []
    for i in range(0, len(ids), 100):
        rows = api.request(
            "GET",
            f"/ad_accounts/{line.account}/ads/analytics",
            params={
                "ad_ids": ",".join(ids[i:i + 100]),
                "start_date": str(start),
                "end_date": str(end),
                "granularity": "DAY",
                "columns": "SPEND_IN_MICRO_DOLLAR,IMPRESSION_1,CLICKTHROUGH_1,TOTAL_CONVERSIONS,ENGAGEMENT_1,"
                           "REPIN_1,VIDEO_MRC_VIEWS_1",
            },
        )
        for r in rows:
            ad = str(r["AD_ID"])
            if ad not in ads:
                raise ValueError("Pinterest returned an ad from another ad group.")
            result.append(row(
                ad, r["DATE"], cents(r.get("SPEND_IN_MICRO_DOLLAR", 0), True), r.get("IMPRESSION_1", 0),
                r.get("CLICKTHROUGH_1", 0), r.get("TOTAL_CONVERSIONS", 0), name=ads[ad],
                engagements=r.get("ENGAGEMENT_1", 0), saves=r.get("REPIN_1", 0), video_views=r.get("VIDEO_MRC_VIEWS_1"),
            ))
    return result


def _google(api, start, end):
    api.campaign()
    query = (
        "SELECT ad_group_ad.ad.id, ad_group_ad.ad.name, ad_group_ad.ad.final_urls, segments.date, "
        "metrics.cost_micros, metrics.impressions, metrics.clicks, metrics.conversions, metrics.engagements, "
        f"metrics.interactions FROM ad_group_ad WHERE campaign.id = {api.line.report_id} "
        f"AND segments.date BETWEEN '{start}' AND '{end}'"
    )
    result, token = [], None
    for _ in range(PAGES):
        data = api.request("POST", api.base + "/googleAds:search",
                           json={"query": query} | ({"pageToken": token} if token else {}))
        for r in data.get("results", []):
            ad, m = r["adGroupAd"]["ad"], r.get("metrics", {})
            result.append(row(
                ad["id"], r["segments"]["date"], cents(m.get("costMicros", 0), True), m.get("impressions", 0),
                m.get("clicks", 0), m.get("conversions", 0), name=ad.get("name", ""),
                url=next(iter(ad.get("finalUrls") or []), ""),
                # Google counts clicks, video views and engagements together as interactions.
                engagements=m.get("interactions", 0),
            ))
        token = data.get("nextPageToken")
        if not token:
            return result
    raise ValueError("Google Ads reporting pagination limit reached.")


def _reddit(api, start, end):
    line = api.line
    api.group()
    payload = {
        "breakdowns": ["AD_ID", "DATE"],
        "fields": ["SPEND", "IMPRESSIONS", "CLICKS", "CONVERSION_LEAD_CLICKS", "CONVERSION_LEAD_VIEWS"],
        "starts_at": f"{start}T00:00:00Z",
        "ends_at": f"{end + timedelta(days=1)}T00:00:00Z",
        "filter": "ad_group:id==" + line.report_id,
    }
    data = api.request("POST", f"{api.base}/ad_accounts/{line.account}/reports", json={"data": payload})
    if (data.get("pagination") or {}).get("next_url"):
        raise ValueError("Incomplete Reddit reporting page.")
    result = []
    for r in data["data"]["metrics"]:
        if r["date"] == str(end + timedelta(days=1)):
            continue  # Discard the boundary hour if the provider includes the following midnight.
        result.append(row(
            r["ad_id"], r["date"], cents(r["spend"], True), r["impressions"], r["clicks"],
            (r.get("conversion_lead_clicks") or 0) + (r.get("conversion_lead_views") or 0),
        ))
    return result

