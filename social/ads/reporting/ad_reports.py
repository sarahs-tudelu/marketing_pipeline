"""Per-ad results and the current ads of a whole ad account, read from each platform.

`results` returns each ad's delivery by day, for every ad in the account that delivered, whoever made
it. `inventory` lists the account's current ads with their status, what they show and the platform
post they promote. Interaction counts a platform doesn't report stay None, so the page can tell "none"
from "not reported". When a platform refuses the optional interaction fields, the read falls back to
spend, impressions, clicks and conversions, the fields line-level reporting already uses.
Microsoft Advertising and ChatGPT Ads report whole campaigns only.
"""

import json
from datetime import date, datetime, time, timedelta, timezone

from ..campaign_providers import GoogleAds, RedditAds, match_id, offsite_clicks, usd, website_share
from ..promotions import linkedin
from ..providers import SocialAdsAPI, cents, fallback, meta_outbound_clicks, refused

PAGES = 100
SUPPORTED = {"meta", "linkedin", "x", "tiktok", "pinterest", "google", "reddit"}
META_CURRENT = ["ACTIVE", "PENDING_REVIEW", "IN_PROCESS", "WITH_ISSUES", "PREAPPROVED"]
PREVIEWS = 60  # Platform lookups for ad previews per read.


def supported(network):
    return network in SUPPORTED


def state_of(status, review=""):
    """Sort a platform's status words into active, review, paused, rejected, ended or other."""
    words = f"{status} {review}".upper()
    if any(w in words for w in ("REJECT", "DISAPPROV", "DENIED", "FAIL")):
        return "rejected"
    if any(w in words for w in ("REVIEW", "PENDING", "IN_PROCESS", "PROCESSING", "PREAPPROVED")):
        return "review"
    if any(w in words for w in ("ARCHIV", "DELETE", "REMOVED", "COMPLETED", "ENDED", "CANCEL", "EXPIR")):
        return "ended"
    if any(w in words for w in ("PAUSE", "DISABLE", "INACTIVE", "NOT_DELIVER", "NOT_SERVING")):
        return "paused"
    if any(w in words for w in ("ACTIVE", "ENABLE", "DELIVERY_OK", "SERVING", "WITH_ISSUES")):
        return "active"
    return "other"


def row(remote_id, day, spend, impressions, clicks, conversions, *, name="", url="", group_id="", group_name="",
        website_clicks=None, engagements=None, reactions=None, comments=None, shares=None, saves=None,
        video_views=None):
    if not str(remote_id or "").strip():
        raise ValueError("The platform returned an ad without an ID.")

    def count(value):
        return None if value is None else int(float(value))

    return dict(
        remote_id=str(remote_id), name=str(name or "")[:300], url=str(url or ""), group_id=str(group_id or ""),
        group_name=str(group_name or "")[:300], day=day, spend=spend, impressions=int(float(impressions or 0)),
        clicks=int(float(clicks or 0)), conversions=float(conversions or 0), website_clicks=count(website_clicks),
        engagements=count(engagements), reactions=count(reactions), comments=count(comments), shares=count(shares),
        saves=count(saves), video_views=count(video_views),
    )


def listed(remote_id, *, name="", group_id="", group_name="", status="", review="", text="", preview_url="",
           post_refs=(), post_url="", url="", platform=""):
    refs = [str(r) for r in post_refs if r]
    return dict(
        remote_id=str(remote_id), name=str(name or "")[:300], group_id=str(group_id or ""),
        group_name=str(group_name or "")[:300], status=str(status or review or "")[:60],
        state=state_of(status, review), text=str(text or "")[:4000], preview_url=str(preview_url or ""),
        post_ref=refs[0][:300] if refs else "", post_refs=refs, post_url=str(post_url or ""), url=str(url or ""),
        platform=platform,
    )


def account_of(api):
    return api.line.account.removeprefix("act_") if api.line.network == "meta" else api.line.account


def results(api, start, end):
    """Rows for every ad in the account that delivered between start and end, inclusive."""
    network = api.line.network
    if isinstance(api, GoogleAds):
        _google_currency(api)
        return fallback(lambda: _google(api, start, end, True), lambda: _google(api, start, end, False))
    if isinstance(api, RedditAds):
        _reddit_account(api)
        return _reddit(api, start, end)
    if not isinstance(api, SocialAdsAPI) or network not in SUPPORTED:
        raise ValueError(f"{api.line.platform} reports whole campaigns only.")
    api.check_currency()
    if network == "meta":
        return _meta(api, start, end)
    read = {"linkedin": _linkedin, "x": _x, "tiktok": _tiktok, "pinterest": _pinterest}[network]
    return fallback(lambda: read(api, start, end, True), lambda: read(api, start, end, False))


def inventory(api):
    """The account's current ads: what each shows, the post it promotes and its status."""
    network = api.line.network
    if isinstance(api, GoogleAds):
        return fallback(lambda: _google_ads(api, True), lambda: _google_ads(api, False))
    if isinstance(api, RedditAds):
        return _reddit_ads(api)
    read = {"meta": _meta_ads, "linkedin": _linkedin_ads, "x": _x_ads, "tiktok": _tiktok_ads,
            "pinterest": _pinterest_ads}[network]
    return fallback(lambda: read(api, True), lambda: read(api, False))


def _meta(api, start, end):
    account, result, after = account_of(api), [], None
    for _ in range(PAGES):
        params = {
            "level": "ad",
            "fields": "account_id,account_currency,ad_id,ad_name,adset_id,adset_name,spend,impressions,clicks,actions,"
                      "outbound_clicks",
            "time_increment": 1,
            "use_unified_attribution_setting": "true",
            "limit": 500,
            "time_range": json.dumps({"since": str(start), "until": str(end)}),
        }
        if after:
            params["after"] = after
        data = api.request("GET", f"/act_{account}/insights", params=params)
        for r in data["data"]:
            if r["account_currency"] != "USD" or str(r["account_id"]) != account:
                raise ValueError("Meta reporting account mismatch.")
            # Meta lists only the actions that happened, so a missing action is zero.
            actions = {a["action_type"]: a["value"] for a in r.get("actions", [])}

            def action(key):
                return actions.get(key, 0)

            result.append(row(
                r["ad_id"], r["date_start"], cents(r["spend"]), r["impressions"], r["clicks"],
                actions.get("lead", actions.get("offsite_conversion.fb_pixel_lead", 0)),
                name=r.get("ad_name", ""), group_id=r.get("adset_id", ""), group_name=r.get("adset_name", ""),
                website_clicks=meta_outbound_clicks(r), engagements=action("post_engagement"), reactions=action("post_reaction"), comments=action("comment"),
                shares=action("post"), saves=action("onsite_conversion.post_save"), video_views=action("video_view"),
            ))
        paging = data.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not after:
            return result
    raise ValueError("Meta ad reporting pagination limit reached.")


def _meta_ads(api, full):
    creative = ("creative{id,title,body,thumbnail_url,image_url,url_tags,effective_object_story_id,"
                "effective_instagram_media_id,instagram_permalink_url,object_story_spec}")
    fields = "id,name,adset_id,adset{name},effective_status" + ("," + creative if full else "")
    result, after = [], None
    for _ in range(PAGES):
        params = {"fields": fields, "effective_status": json.dumps(META_CURRENT), "limit": 200}
        if after:
            params["after"] = after
        data = api.request("GET", f"/act_{account_of(api)}/ads", params=params)
        for r in data["data"]:
            c = r.get("creative") or {}
            spec = c.get("object_story_spec") or {}
            story = spec.get("link_data") or spec.get("video_data") or {}
            refs = [c.get("effective_object_story_id"), c.get("effective_instagram_media_id")]
            link = story.get("link") or ((story.get("call_to_action") or {}).get("value") or {}).get("link", "")
            tags = c.get("url_tags") or ""
            result.append(listed(
                r["id"], name=r.get("name", ""), group_id=r.get("adset_id", ""),
                group_name=(r.get("adset") or {}).get("name", ""), status=r.get("effective_status", ""),
                text=c.get("body") or story.get("message") or c.get("title") or "",
                preview_url=c.get("image_url") or c.get("thumbnail_url") or "", post_refs=refs,
                post_url=c.get("instagram_permalink_url")
                or (f"https://www.facebook.com/{refs[0]}" if refs[0] else ""),
                url=link + ("&" if "?" in link else "?") + tags if tags else link,
            ))
        paging = data.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not after:
            return result
    raise ValueError("Meta ad list pagination limit reached.")


def _linkedin(api, start, end, full):
    fields = "dateRange,pivotValues,costInLocalCurrency,impressions,clicks,externalWebsiteConversions,landingPageClicks"
    if full:
        fields += ",totalEngagements,likes,comments,shares,videoViews"
    data = linkedin.daily_analytics(api, start, end, fields)
    result = []
    for r in data["elements"]:
        [creative] = r["pivotValues"]
        result.append(row(
            creative, date(**r["dateRange"]["start"]), cents(r["costInLocalCurrency"]), r.get("impressions", 0),
            r.get("clicks", 0), r.get("externalWebsiteConversions", 0), website_clicks=r.get("landingPageClicks", 0),
            **({"engagements": r.get("totalEngagements", 0), "reactions": r.get("likes", 0),
                "comments": r.get("comments", 0), "shares": r.get("shares", 0), "video_views": r.get("videoViews", 0)}
               if full else {}),
        ))
    try:
        campaigns = _linkedin_campaigns(api, list(dict.fromkeys(r["remote_id"] for r in result)))
    except (ValueError, KeyError, TypeError):
        campaigns = {}  # The campaign only places the ad in its line. The results stand without it.
    for r in result:
        r["group_id"] = campaigns.get(r["remote_id"], "")
    return result


def _linkedin_campaigns(api, creatives):
    found = {}
    for i in range(0, len(creatives), 50):
        data = linkedin.creative_page(api, api.line.account, "creatives", creatives[i:i + 50])
        found.update({r["id"]: str(r.get("campaign", "")).rsplit(":", 1)[-1] for r in data.get("elements", [])})
    return found


def _linkedin_ads(api, full):
    result, token = [], None
    for _ in range(PAGES):
        data = linkedin.creative_page(api, api.line.account, "intendedStatuses", ["ACTIVE"], token)
        for r in data.get("elements", []):
            reference = ((r.get("content") or {}).get("reference") or "") if full else ""
            serving = r.get("isServing")
            result.append(listed(
                r["id"], name=r.get("name", ""), group_id=str(r.get("campaign", "")).rsplit(":", 1)[-1],
                status=r.get("intendedStatus", "") if serving is not False else "NOT_SERVING",
                review=(r.get("review") or {}).get("status", ""), post_refs=[reference],
                post_url=f"https://www.linkedin.com/feed/update/{reference}" if reference else "",
            ))
        token = (data.get("metadata") or {}).get("nextPageToken")
        if not token:
            return result
    raise ValueError("LinkedIn creative pagination limit reached.")


def x_values(metrics, day_count):
    """Read X's per-day metric arrays. Conversion metrics split into engagement and view attribution."""

    def value(key, i):
        values = metrics.get(key)
        if isinstance(values, dict):
            return sum((part[i] or 0) for k in ("post_engagement", "post_view") if (part := values.get(k)))
        return (values[i] or 0) if values else 0

    return [lambda key, i=i: value(key, i) for i in range(day_count)]


def _x_instant(api, day):
    return datetime.combine(day, time.min, api.zone).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _x(api, start, end, full):
    account = api.line.account
    window = {"start_time": _x_instant(api, start), "end_time": _x_instant(api, end + timedelta(days=1))}
    active = api.request("GET", f"/stats/accounts/{account}/active_entities",
                         params={"entity": "PROMOTED_TWEET"} | window)
    ids = list(dict.fromkeys(str(r["entity_id"]) for r in active.get("data", [])))
    result, count = [], (end - start).days + 1
    for i in range(0, len(ids), 20):
        batch = ids[i:i + 20]
        data = api.request(
            "GET",
            f"/stats/accounts/{account}",
            params={
                "entity": "PROMOTED_TWEET",
                "entity_ids": ",".join(batch),
                "metric_groups": "BILLING,ENGAGEMENT,WEB_CONVERSION" + (",VIDEO" if full else ""),
                "granularity": "DAY",
                "placement": "ALL_ON_TWITTER",
            } | window,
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
                    website_clicks=value("url_clicks"), engagements=value("engagements"), reactions=value("likes"), comments=value("replies"),
                    shares=value("retweets"), video_views=value("video_total_views") if full else None,
                ))
    return result


def _x_list(api, path):
    rows, cursor = [], None
    for _ in range(PAGES):
        params = {"count": 1000}
        if cursor:
            params["cursor"] = cursor
        data = api.request("GET", f"/accounts/{api.line.account}/{path}", params=params)
        rows.extend(data["data"])
        cursor = data.get("next_cursor")
        if not cursor:
            return rows
    raise ValueError(f"X {path.replace('_', ' ')} pagination limit reached.")


def _x_parent_status(r, items, campaigns):
    """What stops an active promoted post higher up: its line item or campaign."""
    item = items.get(str(r.get("line_item_id")))
    campaign = campaigns.get(str((item or {}).get("campaign_id")))
    if item is None or campaign is None:
        return "PARENT_DELETED"
    for kind, parent in (("LINE_ITEM", item), ("CAMPAIGN", campaign)):
        if parent.get("entity_status") != "ACTIVE":
            return f"{kind}_{parent.get('entity_status') or 'PAUSED'}"
    if campaign.get("servable") is False:
        reasons = campaign.get("reasons_not_servable") or []
        return "NOT_SERVING" + (f"_{reasons[0]}" if reasons else "")
    return r.get("entity_status", "")


def _x_ads(api, full):
    """Every promoted post that isn't deleted, with the post's text for those running."""
    items = {str(r["id"]): r for r in _x_list(api, "line_items")}
    campaigns = {str(r["id"]): r for r in _x_list(api, "campaigns")}
    result = []
    for r in _x_list(api, "promoted_tweets"):
        status = r.get("entity_status", "")
        if status == "ACTIVE":
            status = _x_parent_status(r, items, campaigns)
        item = items.get(str(r.get("line_item_id"))) or {}
        result.append(listed(
            r["id"], group_id=r.get("line_item_id", ""), group_name=item.get("name", ""), status=status,
            review=r.get("approval_status", "") if r.get("approval_status") != "ACCEPTED" else "",
            post_refs=[r["tweet_id"]], post_url=f"https://x.com/i/status/{r['tweet_id']}",
        ))
    current = [ad for ad in result if ad["state"] in {"active", "review"}]
    if full and current:
        try:
            ids = list(dict.fromkeys(ad["post_ref"] for ad in current))[:200]
            found = api.request("GET", f"/accounts/{api.line.account}/tweets", params={
                "tweet_type": "PUBLISHED", "tweet_ids": ",".join(ids), "trim_user": "true", "timeline_type": "ALL",
            })
            tweets = {str(t.get("id_str") or t.get("id")): t for t in found.get("data", [])}
        except (ValueError, KeyError, TypeError):
            tweets = {}  # The post text is a convenience. The ad list stands without it.
        for ad in current:
            tweet = tweets.get(ad["post_ref"], {})
            media = ((tweet.get("entities") or {}).get("media") or [{}])[0]
            ad["text"] = str(tweet.get("full_text") or tweet.get("text") or "")[:4000]
            ad["preview_url"] = str(media.get("media_url_https") or "")
    return result


def _tiktok(api, start, end, full):
    metrics = ["spend", "impressions", "clicks", "conversion"]
    if full:
        metrics += ["ad_name", "adgroup_id", "adgroup_name", "likes", "comments", "shares", "video_play_actions"]
    result = []
    for page in range(1, PAGES + 1):
        data = api.request(
            "GET",
            "/report/integrated/get/",
            params={
                "advertiser_id": api.line.account,
                "report_type": "BASIC",
                "data_level": "AUCTION_AD",
                "dimensions": '["ad_id","stat_time_day"]',
                "metrics": json.dumps(metrics),
                "page": page,
                "page_size": 1000,
                "start_date": str(start),
                "end_date": str(end),
            },
        )
        for r in data["list"]:
            m = r["metrics"]
            if not any(float(m.get(k) or 0) for k in ("spend", "impressions", "clicks")):
                continue
            result.append(row(
                r["dimensions"]["ad_id"], r["dimensions"]["stat_time_day"][:10], cents(m["spend"]),
                m["impressions"], m["clicks"], m.get("conversion", 0), name=m.get("ad_name", ""),
                website_clicks=m["clicks"],  # TikTok's clicks are destination clicks.
                group_id=m.get("adgroup_id", ""), group_name=m.get("adgroup_name", ""),
                **({"reactions": m.get("likes"), "comments": m.get("comments"), "shares": m.get("shares"),
                    "video_views": m.get("video_play_actions")} if full else {}),
            ))
        if page >= data["page_info"]["total_page"]:
            return result
    raise ValueError("TikTok reporting pagination limit reached.")


def _tiktok_ads(api, full):
    fields = ["ad_id", "ad_name", "adgroup_id", "adgroup_name", "operation_status", "secondary_status", "ad_text",
              "tiktok_item_id", "landing_page_url"]
    result = []
    for page in range(1, PAGES + 1):
        params = {"advertiser_id": api.line.account, "page": page, "page_size": 1000,
                  "filtering": json.dumps({"primary_status": "STATUS_DELIVERY_OK"})}
        if full:
            params["fields"] = json.dumps(fields)
        data = api.request("GET", "/ad/get/", params=params)
        for r in data["list"]:
            result.append(listed(
                r["ad_id"], name=r.get("ad_name", ""), group_id=r.get("adgroup_id", ""),
                group_name=r.get("adgroup_name", ""), status=r.get("secondary_status") or r.get("operation_status", ""),
                text=r.get("ad_text", ""), post_refs=[r.get("tiktok_item_id")], url=r.get("landing_page_url", ""),
            ))
        if page >= data["page_info"]["total_page"]:
            return result
    raise ValueError("TikTok ad list pagination limit reached.")


def _pinterest_list(api, path, **filters):
    rows, bookmark = [], None
    for _ in range(PAGES):
        params = {"page_size": 250} | filters
        if bookmark:
            params["bookmark"] = bookmark
        data = api.request("GET", f"/ad_accounts/{api.line.account}/{path}", params=params)
        rows.extend(data["items"])
        bookmark = data.get("bookmark")
        if not bookmark:
            return rows
    raise ValueError(f"Pinterest {path.replace('_', ' ')} pagination limit reached.")


def _pinterest_listing(api):
    """The account's ads, archived ones included. Pinterest reports only the ads it is asked about."""
    if getattr(api, "pinterest_ads", None) is None:
        api.pinterest_ads = _pinterest_list(api, "ads", entity_statuses="ACTIVE,PAUSED,ARCHIVED")
    return api.pinterest_ads


def _pinterest(api, start, end, full):
    ready = api.request("GET", "/resources/metrics_ready_state", params={"date": str(end)})
    if not (ready.get("conversion_metrics_ready") and ready.get("non_conversion_metrics_ready")):
        raise ValueError("Pinterest is still preparing this reporting date.")
    ads = {str(r["id"]): r for r in _pinterest_listing(api)}
    ids, result = list(ads), []
    columns = "SPEND_IN_MICRO_DOLLAR,IMPRESSION_1,CLICKTHROUGH_1,TOTAL_CONVERSIONS" + (
        ",OUTBOUND_CLICK_1,ENGAGEMENT_1,REPIN_1" if full else "")
    for i in range(0, len(ids), 100):
        rows = api.request(
            "GET",
            f"/ad_accounts/{api.line.account}/ads/analytics",
            params={"ad_ids": ",".join(ids[i:i + 100]), "start_date": str(start), "end_date": str(end),
                    "granularity": "DAY", "columns": columns},
        )
        for r in rows:
            ad = str(r["AD_ID"])
            if ad not in ads:
                raise ValueError("Pinterest returned an ad from another account.")
            if not any(r.get(k) for k in ("SPEND_IN_MICRO_DOLLAR", "IMPRESSION_1", "CLICKTHROUGH_1")):
                continue
            result.append(row(
                ad, r["DATE"], cents(r.get("SPEND_IN_MICRO_DOLLAR", 0), True), r.get("IMPRESSION_1", 0),
                r.get("CLICKTHROUGH_1", 0), r.get("TOTAL_CONVERSIONS", 0), name=ads[ad].get("name", ""),
                group_id=ads[ad].get("ad_group_id", ""),
                **({"website_clicks": r.get("OUTBOUND_CLICK_1", 0), "engagements": r.get("ENGAGEMENT_1", 0),
                    "saves": r.get("REPIN_1", 0)} if full else {}),
            ))
    return result


def _pinterest_ads(api, full):
    """Every listed ad, stopped by its ad group or campaign where they are, with the pin of those running."""
    groups = {str(r["id"]): r for r in _pinterest_list(api, "ad_groups")}
    campaigns = {str(r["id"]): r for r in _pinterest_list(api, "campaigns")}
    result, previews = [], 0
    for r in _pinterest_listing(api):
        status = r.get("status", "")
        group = groups.get(str(r.get("ad_group_id")))
        campaign = campaigns.get(str((group or {}).get("campaign_id") or r.get("campaign_id")))
        if status == "ACTIVE":
            # Pinterest lists active and paused ad groups and campaigns. A missing one is archived.
            for kind, parent in (("AD_GROUP", group), ("CAMPAIGN", campaign)):
                if (parent or {}).get("status") != "ACTIVE":
                    status = f"{kind}_{(parent or {}).get('status') or 'ARCHIVED'}"
                    break
        review = r.get("review_status", "") if r.get("review_status") not in {None, "", "APPROVED"} else ""
        pin, text, preview = str(r.get("pin_id") or ""), "", ""
        if full and pin and previews < PREVIEWS and state_of(status, review) in {"active", "review"}:
            previews += 1
            try:
                found = api.request("GET", f"/pins/{pin}")
                media = found.get("media") or {}
                images = media.get("images") or {}
                image = images.get("400x300") or images.get("600x") or next(iter(images.values()), {})
                preview = image.get("url") or media.get("cover_image_url") or ""
                text = found.get("title") or found.get("description") or ""
            except (ValueError, KeyError, TypeError, AttributeError):
                pass  # The preview is a convenience. The ad list stands without it.
        result.append(listed(
            r["id"], name=r.get("name", ""), group_id=r.get("ad_group_id", ""),
            group_name=(group or {}).get("name", ""), status=status, review=review, text=text,
            preview_url=preview, post_refs=[pin], url=r.get("destination_url") or "",
            post_url=f"https://www.pinterest.com/pin/{pin}/" if pin else "",
        ))
    return result


def _google_search(api, query):
    rows, token = [], None
    for _ in range(PAGES):
        data = api.request("POST", api.base + "/googleAds:search",
                           json={"query": query} | ({"pageToken": token} if token else {}))
        rows.extend(data.get("results", []))
        token = data.get("nextPageToken")
        if not token:
            return rows
    raise ValueError("Google Ads reporting pagination limit reached.")


def _google_currency(api):
    rows = _google_search(api, "SELECT customer.id, customer.currency_code FROM customer")
    if len(rows) != 1:
        raise ValueError("Google Ads customer account was not found.")
    match_id(rows[0]["customer"]["id"], api.line.account)
    usd(rows[0]["customer"]["currencyCode"])


def _google_platform(campaign):
    return "youtube" if campaign.get("advertisingChannelType") == "VIDEO" else "google"


def _google(api, start, end, full):
    query = (
        "SELECT ad_group_ad.ad.id, ad_group_ad.ad.name, ad_group_ad.ad.final_urls, campaign.id, campaign.name, "
        "campaign.advertising_channel_type, segments.date, metrics.cost_micros, metrics.impressions, metrics.clicks, "
        f"metrics.conversions{', metrics.interactions' if full else ''} FROM ad_group_ad "
        f"WHERE segments.date BETWEEN '{start}' AND '{end}'"
    )
    try:
        offsite = offsite_clicks(_google_search(api, (
            "SELECT ad_group_ad.ad.id, segments.date, segments.click_type, metrics.clicks FROM ad_group_ad "
            f"WHERE segments.date BETWEEN '{start}' AND '{end}'"
        )), lambda r: (r["adGroupAd"]["ad"]["id"], r["segments"]["date"]))
    except ValueError as exc:
        if not refused(exc):
            raise
        offsite = None  # Without the click types, Studio can't say which clicks opened the website.
    result = []
    for r in _google_search(api, query):
        ad, m, campaign = r["adGroupAd"]["ad"], r.get("metrics", {}), r.get("campaign", {})
        day = r["segments"]["date"]
        result.append(row(
            ad["id"], day, cents(m.get("costMicros", 0), True), m.get("impressions", 0),
            m.get("clicks", 0), m.get("conversions", 0), name=ad.get("name", ""),
            url=next(iter(ad.get("finalUrls") or []), ""), group_id=campaign.get("id", ""),
            group_name=campaign.get("name", ""),
            website_clicks=website_share(m.get("clicks", 0), None if offsite is None else offsite.get((ad["id"], day), 0)),
            # Google counts clicks, video views and engagements together as interactions.
            engagements=m.get("interactions", 0) if full else None,
        ))
    return result


def _google_ads(api, full):
    fields = ("ad_group_ad.ad.id, ad_group_ad.ad.name, ad_group_ad.status, ad_group_ad.ad.final_urls, campaign.id, "
              "campaign.name, campaign.advertising_channel_type")
    if full:
        fields += (", ad_group_ad.policy_summary.approval_status, ad_group_ad.ad.responsive_search_ad.headlines, "
                   "ad_group_ad.ad.responsive_search_ad.descriptions")
    query = (f"SELECT {fields} FROM ad_group_ad WHERE ad_group_ad.status = 'ENABLED' "
             "AND ad_group.status = 'ENABLED' AND campaign.status = 'ENABLED'")
    result = []
    for r in _google_search(api, query):
        group_ad = r["adGroupAd"]
        ad, campaign = group_ad["ad"], r.get("campaign", {})
        search = ad.get("responsiveSearchAd") or {}
        texts = [t.get("text", "") for t in (search.get("headlines") or [])[:1] + (search.get("descriptions") or [])[:1]]
        approval = (group_ad.get("policySummary") or {}).get("approvalStatus", "")
        result.append(listed(
            ad["id"], name=ad.get("name", ""), group_id=campaign.get("id", ""), group_name=campaign.get("name", ""),
            status=group_ad.get("status", ""), review=approval if approval in {"DISAPPROVED", "UNDER_REVIEW"} else "",
            text=" — ".join(t for t in texts if t), url=next(iter(ad.get("finalUrls") or []), ""),
            platform=_google_platform(campaign),
        ))
    return result


def _reddit_account(api):
    account = api.request("GET", api.base + "/ad_accounts/" + api.line.account)["data"]
    match_id(account["id"], api.line.account)
    usd(account["currency"])


def _reddit(api, start, end):
    payload = {
        "breakdowns": ["AD_ID", "DATE"],
        "fields": ["SPEND", "IMPRESSIONS", "CLICKS", "CONVERSION_LEAD_CLICKS", "CONVERSION_LEAD_VIEWS"],
        "starts_at": f"{start}T00:00:00Z",
        "ends_at": f"{end + timedelta(days=1)}T00:00:00Z",
    }
    data = api.request("POST", f"{api.base}/ad_accounts/{api.line.account}/reports", json={"data": payload})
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


def _reddit_ads(api):
    url, result = f"{api.base}/ad_accounts/{api.line.account}/ads", []
    for _ in range(PAGES):
        data = api.request("GET", url)
        for r in data.get("data", []):
            status = r.get("effective_status") or r.get("configured_status", "")
            result.append(listed(
                r["id"], name=r.get("name", ""), group_id=r.get("ad_group_id", ""), status=status,
                post_refs=[r.get("post_id")], url=r.get("click_url") or "",
            ))
        url = (data.get("pagination") or {}).get("next_url")
        if not url:
            return result
        if not url.startswith(api.base + "/"):
            raise ValueError("Unexpected Reddit ad list page.")
    raise ValueError("Reddit ad list pagination limit reached.")
