"""Reporting and daily budget operations for existing advertiser campaigns and Reddit ad groups."""

import json
import re
from collections import defaultdict
from datetime import timedelta
from urllib.parse import urljoin

import httpx

from .authorization import advertiser_token
from .providers import cents, metric, refused

# Google and YouTube click types that don't open the website: calls, directions and maps, store and app
# links, the YouTube channel and messaging. Every other click opens the ad's final URL or another page of
# the site, so a click type Google adds later counts as a website click until it's listed here.
NOT_WEBSITE_CLICKS = frozenset({
    "CALLS", "CALL_TRACKING", "MOBILE_CALL_TRACKING", "LOCATION_FORMAT_CALL",
    "GET_DIRECTIONS", "LOCATION_FORMAT_DIRECTIONS", "LOCATION_FORMAT_MAP", "LOCATION_EXPANSION",
    "LOCATION_FORMAT_STORE_INFO", "STORE_LOCATOR",
    "VIDEO_APP_STORE_CLICKS", "APP_DEEPLINK", "PRODUCT_AD_APP_DEEPLINK",
    "VIDEO_CHANNEL_CLICK", "VIDEO_RELATED_VIDEOS_CLICK",
    "CLICK_TO_MESSAGE_THIRD_PARTY_CLICK", "CLICK_TO_MESSAGE_LANDING_PAGE_CLICK",
    "HOTEL_BOOK_ON_GOOGLE_ROOM_SELECTION", "SWIPEABLE_GALLERY_AD_SWIPES",
})


def offsite_clicks(rows, key):
    """Clicks that didn't open the website, by `key(row)`, from Google rows segmented by click type.

    Only clicks are read from that segmentation: Google counts an impression once for each click type it
    offered, so impressions and cost come from the unsegmented report.
    """
    found = defaultdict(int)
    for r in rows:
        if (r.get("segments") or {}).get("clickType") in NOT_WEBSITE_CLICKS:
            found[key(r)] += int((r.get("metrics") or {}).get("clicks", 0) or 0)
    return found


def website_share(clicks, offsite):
    """A Google day's website clicks: every click less those that didn't open the site. None if unknown."""
    return None if offsite is None else max(0, int(clicks or 0) - offsite)


def match_id(observed, expected):
    if str(observed) != expected:
        raise ValueError("The provider returned a different advertiser or reporting object.")


def usd(currency):
    if currency != "USD":
        raise ValueError("Only USD ad accounts are supported.")


class CampaignAPI:
    def __init__(self, db, settings, line, client):
        self.line = line
        self.client = client
        token = advertiser_token(db, settings, client, line.network)
        self.headers = {"Authorization": "Bearer " + token}

    def send(self, method, url, *, headers=None, **kwargs):
        try:
            return self.client.request(
                method, url, headers=self.headers | (headers or {}), follow_redirects=False, **kwargs
            )
        except httpx.HTTPError:
            raise ValueError(f"{self.line.platform} ads connection failed.") from None

    def request(self, method, url, **kwargs):
        result = self.send(method, url, **kwargs)
        if result.status_code in {400, 401, 403, 404, 422, 429}:
            raise self.rejection(method, url, result)
        if not result.is_success:
            raise ValueError(f"{self.line.platform} ads returned HTTP {result.status_code}.")
        return result.json()

    def rejection(self, method, url, response):
        return CampaignRejected(f"{self.line.platform} ads rejected the request (HTTP {response.status_code}).")


class CampaignRejected(ValueError):
    """The provider explicitly refused the operation."""


class GoogleAds(CampaignAPI):
    def __init__(self, db, settings, line, client):
        super().__init__(db, settings, line, client)
        if not re.fullmatch(r"[0-9]{10}", line.account) or not re.fullmatch(r"[0-9]+", line.report_id):
            raise ValueError("Google Ads requires numeric customer and campaign IDs.")
        self.base = f"https://googleads.googleapis.com/v26/customers/{line.account}"
        if settings.google_ads_login_customer_id:
            self.headers["login-customer-id"] = settings.google_ads_login_customer_id

    def rejection(self, method, url, response):
        """Google's own reasons, which say which field or setting it refused."""
        try:
            error = response.json().get("error") or {}
        except (ValueError, AttributeError):
            error = {}
        reasons = [" ".join(str(e.get("message") or "").split())[:200]
                   for detail in error.get("details") or [] if isinstance(detail, dict)
                   for e in (detail.get("errors") or [])[:3] if isinstance(e, dict)]
        reasons = [r for r in reasons if r] or ([" ".join(str(error.get("message")).split())[:200]]
                                                if error.get("message") else [])
        return CampaignRejected(f"{self.line.platform} ads rejected the request (HTTP {response.status_code})"
                                + (": " + "; ".join(reasons) if reasons else "."))

    def check_currency(self):
        self.campaign()  # Checks the account, the campaign and that it reports in US dollars

    def query(self, fields, where=""):
        query = f"SELECT {fields} FROM campaign WHERE campaign.id = {self.line.report_id} {where}"
        data = self.request("POST", self.base + "/googleAds:search", json={"query": query})
        if data.get("nextPageToken"):
            raise ValueError("Incomplete Google Ads reporting page.")
        return data.get("results", [])

    def campaign(self):
        rows = self.query(
            "customer.id, customer.currency_code, campaign.id, campaign.status, "
            "campaign.advertising_channel_type, campaign_budget.resource_name, "
            "campaign_budget.amount_micros, campaign_budget.explicitly_shared, "
            "campaign_budget.reference_count, campaign_budget.period"
        )
        if len(rows) != 1:
            raise ValueError("Google Ads campaign was not found in this customer account.")
        row = rows[0]
        match_id(row["customer"]["id"], self.line.account)
        match_id(row["campaign"]["id"], self.line.report_id)
        usd(row["customer"]["currencyCode"])
        channel = row["campaign"]["advertisingChannelType"]
        if ((self.line.platform == "youtube" and channel not in {"VIDEO", "DEMAND_GEN"})
                or (self.line.platform == "google" and channel == "VIDEO")):
            raise ValueError(
                "Choose a Video or Demand Gen campaign for YouTube Ads. Register standard Video campaigns under YouTube Ads."
            )
        return row

    def report(self, start, end):
        self.campaign()
        between = f"AND segments.date BETWEEN '{start}' AND '{end}'"
        rows = self.query(
            "segments.date, metrics.cost_micros, metrics.impressions, metrics.clicks, metrics.conversions", between
        )
        try:
            offsite = offsite_clicks(self.query("segments.date, segments.click_type, metrics.clicks", between),
                                     lambda r: r["segments"]["date"])
        except ValueError as exc:
            if not refused(exc):
                raise
            offsite = None  # Without the click types, Studio can't say which clicks opened the website.
        result = []
        for row in rows:
            metrics, day = row["metrics"], row["segments"]["date"]
            result.append(
                metric(
                    day,
                    cents(metrics.get("costMicros", 0), True),
                    metrics.get("impressions", 0),
                    metrics.get("clicks", 0),
                    metrics.get("conversions", 0),
                    website_share(metrics.get("clicks", 0), None if offsite is None else offsite.get(day, 0)),
                )
            )
        return result

    def daily(self, row):
        budget = row["campaignBudget"]
        if (
            budget.get("explicitlyShared")
            or int(budget.get("referenceCount", 0)) != 1
            or budget["period"] != "DAILY"
        ):
            raise ValueError("Select a dedicated Google Ads daily campaign budget.")
        return budget

    def budget(self, line, *, include_paused=False, require_active=False):
        row = self.campaign()
        budget = self.daily(row)
        on = row["campaign"]["status"] == "ENABLED"
        return cents(budget["amountMicros"], True) if on or (include_paused and not require_active) else 0

    def resume(self, line):
        """Turn a paused campaign on, at the budget it has."""
        row = self.campaign()
        self.request("POST", self.base + "/campaigns:mutate", json={"operations": [
            {"update": {"resourceName": row["campaign"]["resourceName"], "status": "ENABLED"}, "updateMask": "status"}]})

    def set_budget(self, line, amount):
        if line.platform == "youtube":
            raise ValueError("Manage Video campaign budgets and pauses in Google Ads.")
        row = self.campaign()
        budget = self.daily(row)
        if amount:
            service = "/campaignBudgets:mutate"
            update = {"resourceName": budget["resourceName"], "amountMicros": str(amount * 10000)}
            mask = "amountMicros"
        else:
            service = "/campaigns:mutate"
            update = {"resourceName": row["campaign"]["resourceName"], "status": "PAUSED"}
            mask = "status"
        self.request(
            "POST", self.base + service, json={"operations": [{"update": update, "updateMask": mask}]}
        )


class ChatGPTAds(CampaignAPI):
    base = "https://api.ads.openai.com/v1"

    def rejection(self, method, url, response):
        """ChatGPT Ads' own reason, which names the field it refused."""
        try:
            error = response.json().get("error") or {}
        except (ValueError, AttributeError):
            error = {}
        reason = " ".join(str(error.get("message") or "").split())[:300] if isinstance(error, dict) else ""
        return CampaignRejected(f"chatgpt ads rejected the request (HTTP {response.status_code})"
                                + (f": {reason}" if reason else "."))

    def campaign(self):
        account = self.request("GET", self.base + "/ad_account")
        match_id(account["id"], self.line.account)
        usd(account["currency_code"])
        row = self.request("GET", self.base + "/campaigns/" + self.line.report_id)
        match_id(row["id"], self.line.report_id)
        return row

    def report(self, start, end):
        self.campaign()
        params = {
            "aggregation_level": "campaign",
            "time_granularity": "daily",
            "limit": 100,
            "time_ranges[]": json.dumps({"type": "date_range", "since": str(start), "until": str(end)}),
            "fields[]": [
                "metadata.readable_time",
                "campaign.id",
                "campaign.spend",
                "campaign.impressions",
                "campaign.clicks",
                "campaign.conversions",
            ],
        }
        data = self.request("GET", f"{self.base}/campaigns/{self.line.report_id}/insights", params=params)
        if data["has_more"]:
            raise ValueError("Incomplete ChatGPT campaign reporting page.")
        rows = []
        for r in data["data"]:
            match_id(r["campaign_id"], self.line.report_id)
            rows.append(
                metric(r["readable_time"], cents(r["spend"]), r["impressions"], r["clicks"], r["conversions"])
            )
        return rows

    def check_currency(self):
        self.campaign()

    def budget(self, line, *, include_paused=False, require_active=False):
        row = self.campaign()
        amount = row["budget"].get("daily_spend_limit_micros")
        if amount is None:
            raise ValueError("Select a ChatGPT campaign with a daily spending limit.")
        return cents(amount, True) if row["status"] == "active" or (include_paused and not require_active) else 0

    def resume(self, line):
        self.request("POST", f"{self.base}/campaigns/{line.budget_id}/activate")

    def set_budget(self, line, amount):
        row = self.campaign()
        budget = row["budget"]
        if budget.get("daily_spend_limit_micros") is None:
            raise ValueError("Select a ChatGPT campaign with a daily spending limit.")
        url = self.base + "/campaigns/" + line.budget_id
        if amount:
            self.request("POST", url, json={"budget": budget | {"daily_spend_limit_micros": amount * 10000}})
        else:
            self.request("POST", url + "/pause")


class RedditDestinationError(ValueError):
    """The selected advertising line cannot accept a standard promoted post."""


class RedditRejected(CampaignRejected):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def reddit_message(value):
    if not isinstance(value, str):
        return ""
    message = " ".join(value.split())
    if re.search(r"\b(?:Bearer|Basic)\s+\S+|access_token|refresh_token|client_secret|authorization\s*[:=]", message, re.I):
        return "[redacted]"
    return re.sub(r"https?://\S+", "[URL]", message, flags=re.I)[:300]


class RedditAds(CampaignAPI):
    base = "https://ads-api.reddit.com/api/v3"

    def __init__(self, db, settings, line, client):
        super().__init__(db, settings, line, client)
        if not settings.reddit_ads_user_agent:
            raise ValueError("Configure the Reddit Ads application user agent.")
        self.headers["User-Agent"] = settings.reddit_ads_user_agent

    def rejection(self, method, url, response):
        path = url.removeprefix(self.base).partition("?")[0]
        message = f"Reddit Ads rejected {method} {path} (HTTP {response.status_code})."
        try:
            body = response.json()
        except ValueError:
            body = {}
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            fields = error.get("fields")
            details = [reddit_message(error.get("message"))]
            for field in fields[:3] if isinstance(fields, list) else []:
                if isinstance(field, dict):
                    details.append(" ".join(filter(None, (reddit_message(field.get("field")),
                                                          reddit_message(field.get("message"))))))
            message = " ".join([message, *filter(None, details)])
        return RedditRejected(response.status_code, message[:500])

    def posting_profile_id(self, selection):
        """Resolve an assigned posting username or t2_ ID to the ID used for promoted posts."""
        value = selection.strip()
        username = re.sub(r"^/?u/", "", value, flags=re.IGNORECASE)
        by_id = username == value and value.startswith("t2_")
        if not username or (username == value and value.startswith("a2_")):
            raise ValueError(
                "Enter the Reddit posting username or t2_ ID. The a2_ ID belongs in the ad account field."
            )

        endpoint = f"{self.base}/ad_accounts/{self.line.account}/profiles"
        expected = value if by_id else username.casefold()
        url, seen = endpoint, set()
        while url not in seen and url.partition("?")[0] == endpoint:
            seen.add(url)
            page = self.request("GET", url)
            for profile in page["data"]:
                user_id = profile.get("reddit_user_id") or profile.get("id") or ""
                candidate = user_id if by_id else (profile.get("name") or "").casefold()
                if candidate == expected and re.fullmatch(r"t2_[a-zA-Z0-9]+", user_id):
                    return user_id
            following = (page.get("pagination") or {}).get("next_url")
            if not following:
                raise ValueError(
                    "Reddit did not list this posting profile for the selected ad account. "
                    "Check Business Manager → Profiles."
                )
            url = urljoin(url, following)
        raise ValueError("Reddit returned an invalid next page for the ad account’s posting profiles.")

    def group(self):
        account = self.request("GET", self.base + "/ad_accounts/" + self.line.account)["data"]
        match_id(account["id"], self.line.account)
        usd(account["currency"])
        try:
            group = self.request("GET", self.base + "/ad_groups/" + self.line.report_id)["data"]
        except RedditRejected as exc:
            if exc.status != 404:
                raise
            try:
                campaign = self.request("GET", self.base + "/campaigns/" + self.line.report_id)["data"]
            except RedditRejected as lookup:
                if lookup.status != 404:
                    raise
                raise RedditDestinationError(
                    f"Reddit could not find ad group {self.line.report_id} in account {self.line.account}. "
                    "Check the reporting and budget IDs under Advertising lines."
                ) from exc
            match_id(campaign["ad_account_id"], self.line.account)
            match_id(campaign["id"], self.line.report_id)
            kind = "Max campaign" if campaign.get("is_max") else "campaign"
            raise RedditDestinationError(
                f"The reporting ID {self.line.report_id} identifies a Reddit {kind}. "
                "Individual Studio ads need the ad group ID from a Standard campaign. "
                "Register that ad group under Advertising lines and select it in Automatic promotion."
            ) from exc
        match_id(group["ad_account_id"], self.line.account)
        match_id(group["id"], self.line.report_id)
        return group

    def parent_campaign(self, group):
        campaign_id = str(group["campaign_id"])
        if not re.fullmatch(r"[0-9]+", campaign_id):
            raise RedditDestinationError("Reddit returned an invalid parent campaign ID for this ad group.")
        campaign = self.request("GET", self.base + "/campaigns/" + campaign_id)["data"]
        match_id(campaign["ad_account_id"], self.line.account)
        match_id(campaign["id"], campaign_id)
        return campaign

    def report(self, start, end):
        self.group()
        payload = {
            "breakdowns": ["AD_GROUP_ID", "DATE"],
            "fields": ["SPEND", "IMPRESSIONS", "CLICKS", "CONVERSION_LEAD_CLICKS", "CONVERSION_LEAD_VIEWS"],
            "starts_at": f"{start}T00:00:00Z",
            "ends_at": f"{end + timedelta(days=1)}T00:00:00Z",
            "filter": "ad_group:id==" + self.line.report_id,
        }
        data = self.request(
            "POST", f"{self.base}/ad_accounts/{self.line.account}/reports", json={"data": payload}
        )
        if (data.get("pagination") or {}).get("next_url"):
            raise ValueError("Incomplete Reddit reporting page.")
        rows = []
        for r in data["data"]["metrics"]:
            match_id(r["ad_group_id"], self.line.report_id)
            if r["date"] == str(end + timedelta(days=1)):
                continue  # Discard the boundary hour if the provider includes the following midnight.
            rows.append(
                metric(
                    r["date"],
                    cents(r["spend"], True),
                    r["impressions"],
                    r["clicks"],
                    (r.get("conversion_lead_clicks") or 0) + (r.get("conversion_lead_views") or 0),
                )
            )
        return rows

    def check_currency(self):
        self.group()

    def budget(self, line, *, include_paused=False, require_active=False, require_group_budget=False):
        group = self.group()
        amount, _ = self.daily_spend(group, self.parent_campaign(group), require_group_budget=require_group_budget)
        # Line switches pause the registered group, including when its parent supplies the budget.
        on = group["configured_status"] == "ACTIVE"
        return amount if on or (include_paused and not require_active) else 0

    def resume(self, line):
        self.request("PATCH", self.base + "/ad_groups/" + line.budget_id, json={"data": {"configured_status": "ACTIVE"}})

    @staticmethod
    def daily_spend(group, campaign, *, require_group_budget=False):
        if campaign.get("is_campaign_budget_optimization"):
            if require_group_budget:
                raise RedditDestinationError("Manage this shared campaign budget in Reddit Ads Manager.")
            owner, level = campaign, "campaign"
        else:
            owner, level = group, "ad group"
        if owner.get("goal_type") != "DAILY_SPEND" or owner.get("goal_value") is None:
            raise RedditDestinationError(f"Reddit has no daily spend goal on this {level}. Check its budget in Ads Manager.")
        return cents(owner["goal_value"], True), level

    def set_budget(self, line, amount):
        self.budget(line, require_group_budget=bool(amount))
        fields = {"goal_value": amount * 10000} if amount else {"configured_status": "PAUSED"}
        self.request("PATCH", self.base + "/ad_groups/" + line.budget_id, json={"data": fields})
