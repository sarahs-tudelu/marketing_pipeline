"""Provider reporting units, budget writes and readback."""

import json
from datetime import timedelta

import httpx
import pytest
from pydantic import SecretStr

from social.ads.data import LineInput, register
from social.ads.providers import AdsAPI
from social.db import now
from social.models import Account, MediaCampaign
from social.security import Vault


@pytest.mark.parametrize("platform", ["facebook", "instagram", "linkedin", "x", "pinterest", "tiktok"])
def test_provider_reporting_units_write_and_readback(db, settings, platform, connect_x_ads):
    day = now().date() - timedelta(days=1)
    campaign = MediaCampaign(name="network contract", brief={})
    db.add(campaign)
    db.flush()
    line = register(
        db,
        LineInput(
            campaign_ids=[campaign.id],
            platform=platform,
            account="100",
            report_id="9",
            budget_id="9",
            daily_cents=2500,
            currency="USD",
        ),
        "admin",
    )
    if line.network == "meta":
        db.get(Account, platform).credentials = Vault(settings).encrypt({"system_token": "organic-only"})
        settings.meta_ads_token = SecretStr("mock-meta")
    elif line.network == "x":
        connect_x_ads()
    else:
        setattr(settings, "ads_" + line.network + "_token", SecretStr("sample"))
    changed = []

    def handler(req):
        path = req.url.path
        if platform == "x":
            assert req.headers["Authorization"] == "Bearer shared-x-token"
        if req.method != "GET":
            changed.append(req)
            if line.network == "tiktok":
                return httpx.Response(200, json={"code": 0, "data": {}})
            return httpx.Response(200, json={})
        amount = 3000 if changed else 2500
        data = None
        if line.network == "meta":
            assert req.headers["Authorization"] == "Bearer mock-meta"
            if "insights" in path:
                data = {
                    "data": [
                        {
                            "date_start": str(day),
                            "account_id": "100",
                            "account_currency": "USD",
                            "spend": "12.34",
                            "impressions": "45",
                            "clicks": "2",
                            # Meta's link clicks also count lead forms; outbound clicks are the website's.
                            "actions": [{"action_type": "lead", "value": "1"}, {"action_type": "link_click", "value": "2"}],
                            "outbound_clicks": [{"action_type": "outbound_click", "value": "1"}],
                        }
                    ]
                }
            elif "act_" in path:
                data = {"currency": "USD"}
            else:
                data = {"account_id": "100", "status": "ACTIVE", "daily_budget": str(amount)}
        elif platform == "linkedin":
            if "Analytics" in path:
                assert req.headers["X-RestLi-Method"] == "FINDER"
                assert b"pivot=CAMPAIGN" in req.url.query
                assert b"campaigns=List(urn%3Ali%3AsponsoredCampaign%3A" + line.report_id.encode() + b")" in req.url.query
                assert b"fields=dateRange,costInLocalCurrency,impressions,clicks," in req.url.query
                assert b"landingPageClicks" in req.url.query
                data = {
                    "elements": [
                        {
                            "dateRange": {"start": {"year": day.year, "month": day.month, "day": day.day}},
                            "costInLocalCurrency": "12.34",
                            "impressions": 45,
                            "clicks": 2,
                            "externalWebsiteConversions": 1,
                            "landingPageClicks": 1,
                        }
                    ]
                }
            elif "Campaigns" in path:
                data = {
                    "status": "ACTIVE",
                    "dailyBudget": {"amount": str(amount / 100), "currencyCode": "USD"},
                }
            else:
                data = {"currency": "USD"}
        elif platform == "x":
            if "/stats/" in path:
                data = {
                    "data": [
                        {
                            "id": "9",
                            "id_data": [
                                {
                                    "metrics": {
                                        "billed_charge_local_micro": [12340000],
                                        "impressions": [45],
                                        "clicks": [2],
                                        "url_clicks": [1],
                                        "conversion_sign_ups": {"post_engagement": [1]},
                                    }
                                }
                            ],
                        }
                    ]
                }
            elif "/campaigns/" in path:
                data = {
                    "data": {"entity_status": "ACTIVE", "daily_budget_amount_local_micro": amount * 10000}
                }
            elif "/line_items" in path:
                data = {"data": [{"id": "9"}]}
            else:
                data = {"data": {"currency": "USD", "timezone": "America/New_York"}}
        elif platform == "tiktok":
            if "/report/" in path:
                data = {
                    "list": [
                        {
                            "dimensions": {"adgroup_id": "9", "stat_time_day": str(day)},
                            "metrics": {"spend": "12.34", "impressions": 45, "clicks": 2, "conversion": 1},
                        }
                    ],
                    "page_info": {"total_page": 1},
                }
            elif "/adgroup/" in path:
                data = {
                    "list": [
                        {
                            "adgroup_id": "9",
                            "budget_mode": "BUDGET_MODE_DAY",
                            "budget": amount / 100,
                            "operation_status": "ENABLE",
                        }
                    ]
                }
            else:
                data = {"list": [{"advertiser_id": "100", "currency": "USD"}]}
            data = {"code": 0, "data": data}
        else:
            if "metrics_ready" in path:
                data = {"conversion_metrics_ready": True, "non_conversion_metrics_ready": True}
            elif "analytics" in path:
                data = [
                    {
                        "DATE": str(day),
                        "SPEND_IN_MICRO_DOLLAR": 12340000,
                        "IMPRESSION_1": 45,
                        "CLICKTHROUGH_1": 2,
                        "TOTAL_CONVERSIONS": 1,
                        "OUTBOUND_CLICK_1": 1,
                    }
                ]
            elif "ad_groups" in path:
                data = {
                    "budget_type": "DAILY",
                    "status": "ACTIVE",
                    "budget_in_micro_currency": amount * 10000,
                }
            else:
                data = {"currency": "USD"}
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        api = AdsAPI(db, settings, line, c)
        [stat] = api.report(day, day)
        assert (stat["spend"], stat["impressions"], stat["clicks"], stat["conversions"]) == (1234, 45, 2, 1)
        # Clicks that opened the website: TikTok's clicks are all destination clicks.
        assert stat["website_clicks"] == (2 if platform == "tiktok" else 1)
        assert api.budget(line) == 2500
        api.set_budget(line, 3000)
        assert api.budget(line) == 3000
        r = changed[0]
        if platform == "linkedin":
            assert json.loads(r.content)["patch"]["$set"]["dailyBudget"]["amount"] == "30.00"
        if platform == "pinterest":
            assert json.loads(r.content)[0]["budget_in_micro_currency"] == 30000000
        if platform == "x":
            assert r.url.params["daily_budget_amount_local_micro"] == "30000000"
