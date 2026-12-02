"""Advertiser APIs that prepare downloadable daily performance reports."""

import csv
import gzip
import io
import json
import re
import zipfile
from urllib.parse import urlsplit

import httpx

from .campaign_providers import CampaignAPI, match_id, usd
from .providers import cents, metric


class ExpiredReport(ValueError):
    """The provider can no longer deliver this report. Request a fresh one."""


def download(client, url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Invalid provider report download URL.")
    # Pre-signed URLs carry their own authorization. Never forward advertiser headers.
    try:
        response = client.send(httpx.Request("GET", url), auth=None, follow_redirects=False)
    except httpx.HTTPError:
        raise ValueError("Provider report download failed.") from None
    if not response.is_success:
        raise ValueError(f"Report download returned HTTP {response.status_code}.")
    return response.content


class MicrosoftAds(CampaignAPI):
    campaign_url = "https://campaign.api.bingads.microsoft.com/CampaignManagement/v13/Campaigns"
    report_url = "https://reporting.api.bingads.microsoft.com/Reporting/v13/GenerateReport"
    columns = [
        "TimePeriod",
        "AccountId",
        "CampaignId",
        "CurrencyCode",
        "Spend",
        "Impressions",
        "Clicks",
        "ConversionsQualified",
    ]

    def __init__(self, db, settings, line, client):
        super().__init__(db, settings, line, client)
        token = settings.microsoft_ads_developer_token.get_secret_value()
        if not token:
            raise ValueError("Configure the Microsoft Advertising developer token.")
        self.headers.update(DeveloperToken=token, CustomerAccountId=line.account)
        account = self.request(
            "POST",
            "https://clientcenter.api.bingads.microsoft.com/CustomerManagement/v13/Account/Query",
            json={"AccountId": int(line.account)},
        )["Account"]
        match_id(account["Id"], line.account)
        usd(account["CurrencyCode"])
        self.headers["CustomerId"] = str(account["ParentCustomerId"])

    def campaign(self):
        data = self.request(
            "POST",
            self.campaign_url + "/QueryByIds",
            json={
                "AccountId": int(self.line.account),
                "CampaignIds": [int(self.line.report_id)],
                "CampaignType": "Search",
            },
        )
        if data.get("PartialErrors") or len(data["Campaigns"]) != 1 or not data["Campaigns"][0]:
            raise ValueError("Microsoft Search campaign was not found in this account.")
        row = data["Campaigns"][0]
        match_id(row["Id"], self.line.report_id)
        return row

    def budget(self, line, *, include_paused=False):
        row = self.campaign()
        if int(row.get("BudgetId") or 0) > 0 or row.get("DailyBudget") is None:
            raise ValueError("Select a Microsoft Search campaign with its own daily budget.")
        if row["Status"] in {"Paused", "BudgetAndManualPaused"} and not include_paused:
            return 0
        if row["Status"] not in {"Active", "BudgetPaused", "Paused", "BudgetAndManualPaused"}:
            raise ValueError("Microsoft campaign status does not permit daily budget management.")
        # BudgetPaused resumes automatically when funds return. Only a manual pause confirms a stop.
        return cents(row["DailyBudget"])

    def set_budget(self, line, amount):
        self.budget(line)
        fields = {"DailyBudget": amount / 100} if amount else {"Status": "Paused"}
        data = self.request(
            "PUT",
            self.campaign_url,
            json={"AccountId": int(line.account), "Campaigns": [{"Id": int(line.budget_id), **fields}]},
        )
        if data.get("PartialErrors"):
            raise ValueError("Microsoft Advertising rejected the campaign update.")

    def submit_report(self, start, end):
        campaign = self.campaign()

        def ms_date(day):
            return {"Year": day.year, "Month": day.month, "Day": day.day}

        times = {"CustomDateRangeStart": ms_date(start), "CustomDateRangeEnd": ms_date(end)}
        if campaign.get("TimeZone"):
            times["ReportTimeZone"] = campaign["TimeZone"]
        request = {
            "Type": "CampaignPerformanceReportRequest",
            "ReportName": "Studio campaign results",
            "Aggregation": "Daily",
            "Format": "Csv",
            "FormatVersion": "2.0",
            "ReturnOnlyCompleteData": True,
            "ExcludeReportHeader": True,
            "ExcludeReportFooter": True,
            "ExcludeColumnHeaders": False,
            "Time": times,
            "Columns": self.columns,
            "Scope": {
                "Campaigns": [{"AccountId": int(self.line.account), "CampaignId": int(self.line.report_id)}]
            },
        }
        return self.request("POST", self.report_url + "/Submit", json={"ReportRequest": request})[
            "ReportRequestId"
        ]

    def fetch_report(self, report_id):
        result = self.request("POST", self.report_url + "/Poll", json={"ReportRequestId": report_id})
        status = result["ReportRequestStatus"]
        if status["Status"] in {"Pending", "Loading"}:
            return None
        if status["Status"] != "Success":
            raise ExpiredReport("Microsoft could not prepare a complete report.")
        if not status.get("ReportDownloadUrl"):
            return []
        rows = []
        with zipfile.ZipFile(io.BytesIO(download(self.client, status["ReportDownloadUrl"]))) as archive:
            files = archive.infolist()
            if len(files) != 1 or files[0].file_size > 10_000_000:
                raise ValueError("Unexpected Microsoft report archive.")
            reader = csv.DictReader(io.StringIO(archive.read(files[0]).decode("utf-8-sig")))
            if reader.fieldnames != self.columns:
                raise ValueError("Unexpected Microsoft reporting columns.")
            for r in reader:
                match_id(r["AccountId"], self.line.account)
                match_id(r["CampaignId"], self.line.report_id)
                usd(r["CurrencyCode"])
                rows.append(
                    metric(
                        r["TimePeriod"],
                        cents(r["Spend"]),
                        r["Impressions"],
                        r["Clicks"],
                        r["ConversionsQualified"],
                    )
                )
        return rows


class AmazonAds(CampaignAPI):
    base = "https://advertising-api.amazon.com"
    media_type = "application/vnd.spCampaign.v3+json"

    def __init__(self, db, settings, line, client):
        super().__init__(db, settings, line, client)
        self.headers["Amazon-Advertising-API-ClientId"] = settings.amazon_ads_client_id
        profile = self.request("GET", self.base + "/v2/profiles/" + line.account)
        match_id(profile["profileId"], line.account)
        usd(profile["currencyCode"])
        self.headers["Amazon-Advertising-API-Scope"] = line.account

    def campaign_request(self, method, suffix, data):
        headers = {"Content-Type": self.media_type, "Accept": self.media_type}
        return self.request(method, self.base + "/sp/campaigns" + suffix, json=data, headers=headers)

    def campaign(self):
        data = self.campaign_request(
            "POST", "/list", {"campaignIdFilter": {"include": [self.line.report_id]}}
        )
        if len(data["campaigns"]) != 1 or data.get("nextToken"):
            raise ValueError("Select a Sponsored Products campaign in the registered profile.")
        row = data["campaigns"][0]
        match_id(row["campaignId"], self.line.report_id)
        return row

    def budget(self, line, *, include_paused=False):
        row = self.campaign()
        if row["budget"]["budgetType"] != "DAILY":
            raise ValueError("Select an Amazon campaign with a daily budget.")
        return cents(row["budget"]["budget"]) if include_paused or row["state"] == "ENABLED" else 0

    def set_budget(self, line, amount):
        self.budget(line)
        fields = (
            {"budget": {"budget": amount / 100, "budgetType": "DAILY"}} if amount else {"state": "PAUSED"}
        )
        data = self.campaign_request("PUT", "", {"campaigns": [{"campaignId": line.budget_id, **fields}]})
        if data["campaigns"].get("error") or not data["campaigns"].get("success"):
            raise ValueError("Amazon Ads rejected the campaign update.")

    def submit_report(self, start, end):
        self.campaign()
        data = {
            "name": f"Studio SP {start} to {end}",
            "startDate": str(start),
            "endDate": str(end),
            "configuration": {
                "adProduct": "SPONSORED_PRODUCTS",
                "reportTypeId": "spCampaigns",
                "groupBy": ["campaign"],
                "timeUnit": "DAILY",
                "format": "GZIP_JSON",
                "columns": ["date", "campaignId", "impressions", "clicks", "cost", "purchases7d"],
            },
        }
        response = self.send(
            "POST",
            self.base + "/reporting/reports",
            json=data,
            headers={"Content-Type": "application/vnd.createasyncreportrequest.v3+json"},
        )
        if response.is_success:
            return response.json()["reportId"]
        if response.status_code == 425:
            # Amazon returns the existing report ID when a profile already requested this exact report.
            match = re.search(
                r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b",
                str(response.json().get("detail", "")),
            )
            if match:
                return match.group()
        raise ValueError(f"Amazon report request returned HTTP {response.status_code}.")

    def fetch_report(self, report_id):
        result = self.request("GET", self.base + "/reporting/reports/" + report_id)
        if result["status"] in {"PENDING", "PROCESSING"}:
            return None
        if result["status"] != "COMPLETED":
            raise ExpiredReport("Amazon could not prepare the report.")
        with gzip.GzipFile(fileobj=io.BytesIO(download(self.client, result["url"]))) as archive:
            content = archive.read(32_000_001)
        if len(content) > 32_000_000:
            raise ValueError("Amazon report exceeds the supported size.")
        return [
            metric(r["date"], cents(r["cost"]), r["impressions"], r["clicks"], r["purchases7d"])
            for r in json.loads(content)
            if str(r["campaignId"]) == self.line.report_id
        ]
