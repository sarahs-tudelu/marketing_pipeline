"""Advertiser APIs that prepare downloadable daily performance reports."""

import csv
import io
import zipfile
from urllib.parse import urlsplit

import httpx

from ..campaign_providers import CampaignAPI, match_id, usd
from ..providers import cents, metric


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
                        r["Clicks"],  # A click on a Microsoft search ad opens its landing page.
                    )
                )
        return rows

