"""Provider-specific USD reporting, daily budget units and readback."""

import json
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

import httpx

from ..connections import X_ADS_RECONNECT, x_ads_allowed, x_ads_grant
from ..models import Account
from ..security import Vault
from .promotions import linkedin


class MetaRequestRejected(ValueError):
    """Graph explicitly refused the request before applying it."""

    explanation = ""


def cents(amount, micros=False):
    value = Decimal(str(amount)) * (Decimal("0.0001") if micros else 100)
    if not value.is_finite() or value < 0:
        raise ValueError("Invalid provider amount.")
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def metric(day, spend, views, clicks, conversions, website_clicks=None):
    """One reporting day. `website_clicks` is None where the platform doesn't say which clicks opened the site."""
    return dict(
        day=day, spend=spend, impressions=int(views), clicks=int(clicks), conversions=float(conversions),
        website_clicks=None if website_clicks is None else int(float(website_clicks)),
    )


def meta_outbound_clicks(row):
    """Meta's outbound clicks: clicks on links that take people off Meta, to the website.

    Meta's link clicks also count links that stay on Meta, such as lead forms, Messenger and Instant
    Experiences. Meta leaves the field out on a day without any.
    """
    return sum(float(a.get("value") or 0) for a in row.get("outbound_clicks") or []
               if a.get("action_type", "outbound_click") == "outbound_click")


def refused(exc):
    """Whether the platform refused the request as asked, as opposed to failing to answer."""
    from .campaign_providers import CampaignRejected

    text = str(exc)
    return isinstance(exc, (MetaRequestRejected, CampaignRejected)) or any(
        part in text for part in ("HTTP 400", "HTTP 422", "rejected the ads request")
    )


def fallback(full, core):
    """Read with the optional fields, or without them when the platform refuses those."""
    try:
        return full()
    except ValueError as exc:
        if not refused(exc):
            raise
        return core()


def AdsAPI(db, settings, line, client):
    from .campaign_providers import ChatGPTAds, GoogleAds, RedditAds
    from .reporting.report_providers import MicrosoftAds

    provider = {"google": GoogleAds, "chatgpt": ChatGPTAds, "reddit": RedditAds,
                "microsoft": MicrosoftAds}.get(line.network, SocialAdsAPI)
    return provider(db, settings, line, client)


class SocialAdsAPI:
    def __init__(self, db, settings, line, client):
        self.client = client
        self.network = line.network
        self.line = line
        self.headers = {}
        if self.network == "x":
            grant = x_ads_grant(db, settings)
            if not x_ads_allowed(grant):
                raise ValueError(X_ADS_RECONNECT)
            token = grant["access_token"]
            self.x_can_write = x_ads_allowed(grant, write=True)
            self.base = f"https://ads-api.x.com/{settings.ads_x_version}"
            self.path = f"/accounts/{line.account}/campaigns/{line.budget_id}"
        elif self.network == "meta":
            self.base = "https://graph.facebook.com/" + settings.meta_api_version
            self.path = "/" + line.budget_id
            token = settings.paid_meta_token()
        else:
            token = getattr(settings, "ads_" + self.network + "_token").get_secret_value()
            if self.network == "pinterest" and not token:
                account = db.get(Account, "pinterest")
                token = (
                    Vault(settings).decrypt(account.credentials).get("access_token")
                    if account and account.credentials
                    else ""
                )
            if self.network == "linkedin":
                if not token:
                    from .promotions.linkedin import access_token

                    token = access_token(db, settings)
                self.base = "https://api.linkedin.com/rest"
                self.path = f"/adAccounts/{line.account}/adCampaigns/{line.budget_id}"
                self.headers.update(
                    {"LinkedIn-Version": settings.linkedin_api_version, "X-Restli-Protocol-Version": "2.0.0"}
                )
            elif self.network == "tiktok":
                self.base = "https://business-api.tiktok.com/open_api/" + settings.ads_tiktok_version
                self.path = "/adgroup"
            elif self.network == "pinterest":
                self.base = "https://api.pinterest.com/" + settings.ads_pinterest_version
                self.path = f"/ad_accounts/{line.account}/ad_groups"
            else:
                raise ValueError("Unsupported ads network.")
        if not token:
            raise ValueError(f"Connect the {self.network} ads account.")
        if self.network == "tiktok":
            self.headers["Access-Token"] = token
        else:
            self.headers["Authorization"] = "Bearer " + token

    def request(self, method, path, *, params=None, body=None, form=None, headers=None, multipart=None):
        if self.network == "x" and method != "GET" and not self.x_can_write:
            raise ValueError(X_ADS_RECONNECT)
        req = self.client.build_request(
            method,
            self.base + path,
            params=params,
            json=body,
            data=form,
            files={key: (None, value) for key, value in multipart.items()} if multipart else None,
            headers=self.headers | (headers or {}),
        )
        try:
            response = self.client.send(req, follow_redirects=False)
        except httpx.HTTPError:
            raise ValueError(f"{self.network} ads connection failed.") from None
        if not response.is_success:
            if self.network == "meta" and response.status_code in {400, 401, 403}:
                try:
                    error = response.json().get("error", {})
                except (ValueError, AttributeError):
                    error = {}
                if (isinstance(error, dict) and not error.get("is_transient")
                        and error.get("code") in {10, 100, 190, 200, 294}):
                    rejected = MetaRequestRejected(
                        f"Meta rejected the request (code {error['code']}, subcode {error.get('error_subcode', 0)})."
                    )
                    # Meta's own explanation, for callers that show it. It describes the request, never a credential.
                    rejected.explanation = " ".join(
                        str(error.get("error_user_msg") or error.get("message") or "").split())[:240]
                    raise rejected
            raise ValueError(f"{self.network} ads returned HTTP {response.status_code}.")
        data = response.json() if response.content else {}
        if self.network == "tiktok":
            if data.get("code") != 0:
                raise ValueError("TikTok rejected the ads request.")
            return data["data"]
        return data

    def check_currency(self):
        line = self.line
        if self.network == "meta":
            row = self.request(
                "GET", "/act_" + line.account.removeprefix("act_"), params={"fields": "currency"}
            )
            currency = row["currency"]
        elif self.network == "linkedin":
            currency = self.request("GET", f"/adAccounts/{line.account}")["currency"]
        elif self.network == "pinterest":
            currency = self.request("GET", f"/ad_accounts/{line.account}")["currency"]
        elif self.network == "tiktok":
            rows = self.request(
                "GET", "/advertiser/info/", params={"advertiser_ids": json.dumps([line.account])}
            )["list"]
            currency = next(row["currency"] for row in rows if str(row["advertiser_id"]) == line.account)
        else:
            account = self.request("GET", f"/accounts/{line.account}")["data"]
            self.zone = ZoneInfo(account["timezone"])
            currency = account["currency"]
        if currency != "USD":
            raise ValueError("Only USD ad accounts are supported.")

    def create_linkedin(self, path, payload):
        if "inlineContent" in payload:
            path += "?action=createInline"
            payload = {"creative": payload}
        req = self.client.post(self.base + path, headers=self.headers, json=payload, follow_redirects=False)
        if "/creatives" in path and req.status_code in {400, 401, 403, 404, 422}:
            detail = {
                400: "Check the campaign format, landing page and creative settings.",
                401: "Reconnect the LinkedIn Advertising account in Reporting.",
                403: "Check the member's ad account and Page roles and authorize sponsored posts for paid captions.",
                404: "Check that the ad account, ad set and media are accessible to the connected member.",
                422: "Check the campaign format, landing page and creative settings.",
            }[req.status_code]
            raise linkedin.LinkedInPlacementError(f"LinkedIn rejected the ad (HTTP {req.status_code}). {detail}")
        if req.status_code != 201 or not req.headers.get("x-restli-id"):
            raise ValueError("LinkedIn creative creation requires provider reconciliation.")
        return req.headers["x-restli-id"]

    def report(self, start, end):
        self.check_currency()
        line = self.line
        if self.network == "meta":
            data = self.request(
                "GET",
                f"/{line.report_id}/insights",
                params={
                    "fields": "account_id,account_currency,spend,impressions,clicks,actions,outbound_clicks",
                    "time_increment": 1,
                    "use_unified_attribution_setting": "true",
                    "limit": 100,
                    "time_range": json.dumps({"since": str(start), "until": str(end)}),
                },
            )
            if data.get("paging", {}).get("next"):
                raise ValueError("Incomplete Meta reporting page.")
            result = []
            for r in data["data"]:
                if r["account_currency"] != "USD" or str(r["account_id"]) != line.account.removeprefix(
                    "act_"
                ):
                    raise ValueError("Meta reporting account mismatch.")
                actions = {a["action_type"]: a["value"] for a in r.get("actions", [])}
                result.append(
                    metric(
                        r["date_start"],
                        cents(r["spend"]),
                        r["impressions"],
                        r["clicks"],
                        actions.get("lead", actions.get("offsite_conversion.fb_pixel_lead", 0)),
                        meta_outbound_clicks(r),
                    )
                    | {
                        "saves": int(actions.get("onsite_conversion.post_save", 0)),
                        "shares": int(actions.get("post", 0)),
                    }
                )
            return result
        if self.network == "linkedin":
            self.request("GET", self.path)  # An unauthorized analytics read can look like an empty report.
            fields = "dateRange,costInLocalCurrency,impressions,clicks,externalWebsiteConversions"

            def read(full):
                data = linkedin.daily_analytics(
                    self, start, end, fields + (",landingPageClicks" if full else ""), campaign_id=line.report_id
                )
                return [
                    metric(
                        date(**r["dateRange"]["start"]),
                        cents(r["costInLocalCurrency"]),
                        r["impressions"],
                        r["clicks"],
                        r.get("externalWebsiteConversions", 0),
                        r.get("landingPageClicks", 0) if full else None,
                    )
                    for r in data["elements"]
                ]

            return fallback(lambda: read(True), lambda: read(False))
        if self.network == "pinterest":
            ready = self.request("GET", "/resources/metrics_ready_state", params={"date": str(end)})
            if not (ready.get("conversion_metrics_ready") and ready.get("non_conversion_metrics_ready")):
                raise ValueError("Pinterest is still preparing this reporting date.")
            def read(full):
                columns = "SPEND_IN_MICRO_DOLLAR,IMPRESSION_1,CLICKTHROUGH_1,TOTAL_CONVERSIONS,REPIN_1"
                rows = self.request(
                    "GET",
                    self.path + "/analytics",
                    params={
                        "ad_group_ids": line.report_id,
                        "start_date": str(start),
                        "end_date": str(end),
                        "granularity": "DAY",
                        "columns": columns + (",OUTBOUND_CLICK_1" if full else ""),
                    },
                )
                return [
                    metric(
                        r["DATE"],
                        cents(r["SPEND_IN_MICRO_DOLLAR"], True),
                        r.get("IMPRESSION_1", 0),
                        r.get("CLICKTHROUGH_1", 0),
                        r.get("TOTAL_CONVERSIONS", 0),
                        r.get("OUTBOUND_CLICK_1", 0) if full else None,
                    )
                    | {"saves": int(r.get("REPIN_1", 0))}
                    for r in rows
                ]

            return fallback(lambda: read(True), lambda: read(False))
        if self.network == "tiktok":
            result = []
            for page in range(1, 101):
                data = self.request(
                    "GET",
                    "/report/integrated/get/",
                    params={
                        "advertiser_id": line.account,
                        "report_type": "BASIC",
                        "data_level": "AUCTION_ADGROUP",
                        "dimensions": '["adgroup_id","stat_time_day"]',
                        "metrics": '["spend","impressions","clicks","conversion"]',
                        "page": page,
                        "page_size": 1000,
                        "filtering": json.dumps(
                            [
                                {
                                    "field_name": "adgroup_ids",
                                    "filter_type": "IN",
                                    "filter_value": json.dumps([line.report_id]),
                                }
                            ]
                        ),
                        "start_date": str(start),
                        "end_date": str(end),
                    },
                )
                for row in data["list"]:
                    if str(row["dimensions"]["adgroup_id"]) != line.report_id:
                        raise ValueError("Unexpected TikTok ad group.")
                    r = row["metrics"]
                    result.append(
                        metric(
                            row["dimensions"]["stat_time_day"][:10],
                            cents(r["spend"]),
                            r["impressions"],
                            r["clicks"],
                            r.get("conversion", 0),
                            r["clicks"],  # TikTok's clicks are destination clicks: they open the landing page.
                        )
                    )
                if page >= data["page_info"]["total_page"]:
                    return result
            raise ValueError("TikTok reporting pagination limit reached.")

        def instant(day):
            return (
                datetime.combine(day, time.min, self.zone)
                .astimezone(timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )

        data = self.request(
            "GET",
            f"/stats/accounts/{line.account}",
            params={
                "entity": "LINE_ITEM",
                "entity_ids": line.report_id,
                "metric_groups": "BILLING,ENGAGEMENT,WEB_CONVERSION",
                "granularity": "DAY",
                "placement": "ALL_ON_TWITTER",
                "start_time": instant(start),
                "end_time": instant(end + timedelta(days=1)),
            },
        )
        result = []
        for row in data["data"]:
            if row["id"] != line.report_id or len(row["id_data"]) != 1:
                raise ValueError("Ambiguous X daily stats.")
            m = row["id_data"][0]["metrics"]
            count = (end - start).days + 1
            for i in range(count):

                def value(key):
                    values = m.get(key)
                    if isinstance(values, dict):
                        return sum(
                            (part[i] or 0)
                            for k in ("post_engagement", "post_view")
                            if (part := values.get(k))
                        )
                    return (values[i] or 0) if values else 0

                result.append(
                    metric(
                        start + timedelta(days=i),
                        cents(value("billed_charge_local_micro"), True),
                        value("impressions"),
                        value("clicks"),
                        value("conversion_sign_ups"),
                        value("url_clicks"),  # Link clicks, X's "website clicks".
                    )
                )
        return result

    def budget(self, line, *, include_paused=False, require_active=False, linkedin_media=None):
        def unavailable(record, key="status", active="ACTIVE", paused="PAUSED"):
            if require_active:
                return record.get(key) != active
            return not include_paused and record[key] == paused

        self.check_currency()
        if self.network == "meta":
            r = self.request("GET", self.path, params={"fields": "daily_budget,status,account_id"})
            if str(r["account_id"]) != line.account.removeprefix("act_"):
                raise ValueError("Meta account mismatch.")
            return 0 if unavailable(r) else int(r["daily_budget"])
        if self.network == "linkedin":
            r = self.request("GET", self.path)
            if unavailable(r):
                if require_active:
                    status = r.get("status") or "UNKNOWN"
                    raise ValueError(
                        f"LinkedIn ad set {line.budget_id} is {status}. "
                        "Automatic promotion requires an active ad set in LinkedIn Campaign Manager."
                    )
                return 0
            if r["dailyBudget"]["currencyCode"] != "USD":
                raise ValueError("Unsupported LinkedIn currency.")
            if linkedin_media is not None:
                linkedin.check_format(line, r.get("format"), linkedin_media)
            return cents(r["dailyBudget"]["amount"])
        if self.network == "tiktok":
            rows = self.request(
                "GET",
                "/adgroup/get/",
                params={
                    "advertiser_id": line.account,
                    "filtering": json.dumps({"adgroup_ids": [line.budget_id]}),
                },
            )["list"]
            r = next(r for r in rows if str(r["adgroup_id"]) == line.budget_id)
            if r["budget_mode"] != "BUDGET_MODE_DAY":
                raise ValueError("Expected a daily TikTok budget.")
            return 0 if unavailable(r, "operation_status", "ENABLE", "DISABLE") else cents(r["budget"])
        if self.network == "pinterest":
            r = self.request("GET", self.path + "/" + line.budget_id)
            if r["budget_type"] != "DAILY":
                raise ValueError("Expected a daily Pinterest budget.")
            return (
                0
                if unavailable(r)
                else cents(r["budget_in_micro_currency"], True)
            )
        children = self.request(
            "GET", f"/accounts/{line.account}/line_items", params={"campaign_ids": line.budget_id}
        )
        if children.get("next_cursor") or [r["id"] for r in children["data"]] != [line.report_id]:
            raise ValueError("X spending requires one reporting line per campaign budget.")
        r = self.request("GET", self.path)["data"]
        return (
            0
            if unavailable(r, "entity_status")
            else cents(r["daily_budget_amount_local_micro"], True)
        )

    def set_budget(self, line, amount):
        major = format(Decimal(amount) / 100, ".2f")
        if self.network == "meta":
            self.request("POST", self.path, form={"daily_budget": amount} if amount else {"status": "PAUSED"})
        elif self.network == "linkedin":
            fields = (
                {"dailyBudget": {"amount": major, "currencyCode": "USD"}} if amount else {"status": "PAUSED"}
            )
            self.request(
                "POST",
                self.path,
                headers={"X-RestLi-Method": "PARTIAL_UPDATE"},
                body={"patch": {"$set": fields}},
            )
        elif self.network == "x":
            self.request(
                "PUT",
                self.path,
                params={"daily_budget_amount_local_micro": amount * 10000}
                if amount
                else {"entity_status": "PAUSED"},
            )
        elif self.network == "tiktok":
            path, payload = (
                ("/update/", {"adgroup_id": line.budget_id, "budget": float(major)})
                if amount
                else ("/status/update/", {"adgroup_ids": [line.budget_id], "operation_status": "DISABLE"})
            )
            self.request("POST", self.path + path, body=payload | {"advertiser_id": line.account})
        else:
            fields = {"budget_in_micro_currency": amount * 10000} if amount else {"status": "PAUSED"}
            self.request("PATCH", self.path, body=[{"id": line.budget_id} | fields])

    def resume(self, line):
        """Turn a paused line back on. The opposite of set_budget(line, 0); the budget is left as it is."""
        if self.network == "meta":
            self.request("POST", self.path, form={"status": "ACTIVE"})
        elif self.network == "linkedin":
            self.request(
                "POST",
                self.path,
                headers={"X-RestLi-Method": "PARTIAL_UPDATE"},
                body={"patch": {"$set": {"status": "ACTIVE"}}},
            )
        elif self.network == "x":
            self.request("PUT", self.path, params={"entity_status": "ACTIVE"})
        elif self.network == "tiktok":
            self.request(
                "POST",
                self.path + "/status/update/",
                body={"adgroup_ids": [line.budget_id], "operation_status": "ENABLE", "advertiser_id": line.account},
            )
        else:
            self.request("PATCH", self.path, body=[{"id": line.budget_id, "status": "ACTIVE"}])
