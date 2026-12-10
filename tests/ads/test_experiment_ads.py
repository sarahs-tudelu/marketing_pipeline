"""Studio places experiment arms' ads on Google Ads, ChatGPT Ads and Reddit itself: paused, in every enabled ad group
of the arm's test line, then starts both arms together. Reddit ads post as the Tudelu profile, and Google Demand Gen
ads carry the square logo from the library."""

import io
import json
import re
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from social.ads import switches
from social.ads.models import AdCreative
from social.ads.optimization import autopilot, experiments
from social.ads.promotions import creative, line_ads
from social.ads.providers import AdsAPI
from social.app import create_app
from social.db import now
from social.facts import content_digest
from social.models import Post
from social.providers import Providers
from social.publishing.human_review import approve
from social.storage import load_assets
from social.studio.generation.video_rules import default_logo
from tests.ads import test_campaign_test_lines as made_lines
from tests.ads import test_targeted_experiments as targeted

ads, writes, live_facts = targeted.ads, made_lines.writes, targeted.live_facts
GROUPS = {"71": [("12", "SEARCH_STANDARD"), ("13", "SEARCH_STANDARD"), ("14", "SEARCH_DYNAMIC_ADS")],
          "72": [("22", "SEARCH_STANDARD")], "73": [("32", "SEARCH_STANDARD")]}


class Accounts:
    """Google Ads, ChatGPT Ads and Reddit, as far as Studio places, starts and reads back ads."""

    def __init__(self, channel="SEARCH"):
        self.channel = channel
        self.google_ads, self.urls, self.created, self.started = {}, {}, [], []
        self.chatgpt_ads, self.reddit_ads, self.uploads = {}, {}, []
        self.posted_as, self.lose_next = "", False

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.answer))

    def answer(self, request):
        body = json.loads(request.content) if "json" in request.headers.get("content-type", "") else {}
        handler = {"googleads.googleapis.com": self.google, "api.ads.openai.com": self.chatgpt,
                   "ads-api.reddit.com": self.reddit}[request.url.host]
        found = handler(request.method, request.url.path, dict(request.url.params), body)
        return found if isinstance(found, httpx.Response) else httpx.Response(200, json=found)

    def created_ad(self, record):
        self.created.append(record)
        if self.lose_next:  # The ad is made, and the answer never arrives.
            self.lose_next = False
            raise httpx.ReadError("answer lost")

    def google(self, method, path, query, body):
        if path.endswith("/googleAds:mutate"):
            ops = body["mutateOperations"]
            if len(ops) == 1 and "assetOperation" in ops[0]:
                self.uploads.append(ops[0]["assetOperation"]["create"])
                return {"mutateOperationResponses": [{"assetResult": {"resourceName": "customers/1234567890/assets/600"}}]}
            change = ops[-1]["adGroupAdOperation"]
            if "update" in change:
                key = change["update"]["resourceName"].rsplit("/", 1)[1]
                self.google_ads[key] = change["update"]["status"]
                self.started.append(key)
                return {"mutateOperationResponses": [{"adGroupAdResult": change["update"]}]}
            made = change["create"]
            key = made["adGroup"].rsplit("/", 1)[1] + "~" + str(700 + len(self.created))
            self.google_ads[key], self.urls[key] = made["status"], made["ad"]["finalUrls"]
            self.created_ad(body)
            return {"mutateOperationResponses": [
                *[{} for _ in ops[:-1]], {"adGroupAdResult": {"resourceName": "customers/1234567890/adGroupAds/" + key}}]}
        text = body["query"]

        def where(field):
            found = re.search(field.replace(".", r"\.") + r" = (\d+)", text)
            return found[1] if found else None

        campaign_of = {group: campaign for campaign, groups in GROUPS.items() for group, _ in groups}
        if " FROM ad_group_ad " in text:
            rows = [{"campaign": {"id": campaign_of[key.split("~")[0]]}, "adGroup": {"id": key.split("~")[0]},
                     "adGroupAd": {"ad": {"id": key.split("~")[1], "finalUrls": self.urls[key]}, "status": status,
                                   "policySummary": {"approvalStatus": "APPROVED"}}}
                    for key, status in self.google_ads.items()]
            return {"results": [r for r in rows if where("ad_group.id") in (None, r["adGroup"]["id"])
                                and where("ad_group_ad.ad.id") in (None, r["adGroupAd"]["ad"]["id"])
                                and where("campaign.id") in (None, r["campaign"]["id"])]}
        if " FROM ad_group " in text and where("ad_group.id"):
            group = where("ad_group.id")
            kind = dict(GROUPS[campaign_of[group]])[group]
            return {"results": [{"campaign": {"id": campaign_of[group], "advertisingChannelType": self.channel},
                                 "adGroup": {"id": group, "status": "ENABLED", "type": kind}}]}
        if " FROM ad_group " in text:
            return {"results": [{"campaign": {"advertisingChannelType": self.channel}, "adGroup": {"id": g, "type": t}}
                                for g, t in GROUPS[where("campaign.id")]]}
        assert " FROM asset " in text and where("asset.id") == "600"
        return {"results": [{"asset": {"id": "600", "type": "IMAGE",
                                       "imageAsset": {"fullSize": {"widthPixels": 512, "heightPixels": 512}}}}]}

    def chatgpt(self, method, path, query, body):
        path = path.removeprefix("/v1")
        if path == "/ad_groups":
            return {"data": [{"id": "ag1", "status": "active"}, {"id": "ag2", "status": "paused"}], "has_more": False}
        if path == "/upload":
            self.uploads.append("file")
            return {"file_id": "file_1"}
        if path == "/ads" and method == "POST":
            key = f"ad_{len(self.created)}"
            self.chatgpt_ads[key] = {"id": key, "status": body["status"], "name": body["name"],
                                     "ad_group_id": body["ad_group_id"], "review_status": "in_review"}
            self.created_ad(body)
            return {"id": key}
        if path == "/ads":
            return {"data": [a for a in self.chatgpt_ads.values() if a["ad_group_id"] == query["ad_group_id"]],
                    "has_more": False}
        key = re.fullmatch(r"/ads/(\w+)/activate", path)[1]
        self.chatgpt_ads[key]["status"] = "active"
        self.started.append(key)
        return self.chatgpt_ads[key]

    def reddit(self, method, path, query, body):
        path = path.removeprefix("/api/v3")
        if path == "/ad_accounts/a2_test":
            return {"data": {"id": "a2_test", "currency": "USD"}}
        if path == "/ad_groups/21":
            return {"data": {"id": "21", "campaign_id": "301", "ad_account_id": "a2_test", "configured_status": "ACTIVE",
                             "goal_type": "DAILY_SPEND", "goal_value": 2500 * 10000}}
        if path == "/campaigns/301":
            return {"data": {"id": "301", "ad_account_id": "a2_test", "configured_status": "ACTIVE"}}
        if path == "/ad_accounts/a2_test/profiles":
            return {"data": [{"id": "5", "name": "tudelu_ny", "reddit_user_id": "t2_tudelu"}]}
        if path.endswith("/structured_posts/jobs") and method == "POST":
            self.posted_as = path.split("/")[2]
            return {"data": {"id": "80"}}
        if path == "/structured_posts/jobs/80":
            return {"data": {"id": "80", "status": "SUCCESS", "post_id": "t3_abc"}}
        if path == "/ad_accounts/a2_test/ads" and method == "POST":
            self.reddit_ads["90"] = body["data"] | {"id": "90"}
            self.created_ad(body)
            return {"data": {"id": "90"}}
        if path == "/ad_accounts/a2_test/ads":
            return {"data": [ad for ad in self.reddit_ads.values() if ad["ad_group_id"] == query["ad_group_id"]]}
        ad = self.reddit_ads["90"]
        if method == "PATCH":
            ad["configured_status"] = body["data"]["configured_status"]
            self.started.append("90")
        return {"data": {"id": "90", "ad_account_id": "a2_test", "ad_group_id": ad["ad_group_id"],
                         "configured_status": ad["configured_status"], "effective_status": ad["configured_status"]}}


@pytest.fixture
def live(db, settings, writes, monkeypatch):
    """Paid checks run as they do in production, with Studio's sample providers standing in for AI services."""
    fixture = Providers(settings.model_copy())
    monkeypatch.setattr("social.publishing.gate.Providers", lambda _: fixture)
    monkeypatch.setattr("social.assets.visual_context.ensure_visual_summary", lambda *a: None)
    monkeypatch.setattr("social.ads.promotions.native_ads.public_url", lambda url: url)
    settings.media_base_url = "https://media.example.test/media"

    def go():
        settings.ai_mode, settings.embedding_provider = "live", "openai"

    return go


def running(db, settings, post, platform="google", account="1234567890", reports=("71", "72")):
    """A location experiment on two test lines, started, with its one ad approved."""
    chicago = targeted.add_line(db, platform, account, reports[0])
    illinois = targeted.add_line(db, platform, account, reports[1], location="Illinois")
    row = targeted.propose(db, post, platform=platform, tag="location", value="Illinois", location="Chicago",
                           audience="homeowners", control_line=chicago.id, variant_line=illinois.id)
    experiments.request_variants(db, settings, row)
    ad = db.get(Post, row.arms["control"])
    approve(db, settings, ad, "admin", content_digest(ad, load_assets(db, ad.asset_ids)))
    experiments.bind(db, row, chicago.id, illinois.id, "admin")
    db.commit()
    return row, chicago, illinois, ad


def placed(db, post, line):
    return db.scalar(select(AdCreative).where(AdCreative.post_id == post.id, AdCreative.line_id == line.id))


def test_studio_places_both_google_arms_paused_in_every_search_ad_group_and_starts_them_together(
        db, settings, live_facts, live):
    row, chicago, illinois, ad = running(db, settings, live_facts)
    live()
    for key in ("ad_delivery", "ad_start"):
        switches.change(db, key, True, "admin")
    db.commit()
    google = Accounts()
    with google.client() as client:
        done = autopilot.advance(db, settings, client, now().date(), force=True)
    assert done == [f"ad_delivery {row.id} control", f"ad_delivery {row.id} variant",
                    f"ad_start {row.id} control", f"ad_start {row.id} variant"]
    # Each line's standard Search ad groups got the ad, created paused. The dynamic ad group takes no written ad.
    made = [b["mutateOperations"][-1]["adGroupAdOperation"]["create"] for b in google.created]
    assert [m["adGroup"].rsplit("/", 1)[1] for m in made] == ["12", "13", "22"]
    assert {m["status"] for m in made} == {"PAUSED"} and len(made[0]["ad"]["responsiveSearchAd"]["headlines"]) >= 3
    assert all("utm_content=" + placed(db, ad, line).id in m["ad"]["finalUrls"][0]
               for m, line in zip(made, (chicago, chicago, illinois)))
    assert sorted(google.started) == ["12~700", "13~701", "22~702"] and set(google.google_ads.values()) == {"ENABLED"}
    control = placed(db, ad, chicago)
    assert control.status == "active" and control.evidence["placed"] == {"12": "700", "13": "701"}
    assert placed(db, ad, illinois).status == "active"
    with google.client() as client:  # Nothing is placed twice.
        assert autopilot.advance(db, settings, client, now().date(), force=True) == [] and len(google.created) == 3


def test_an_unanswered_google_ad_is_found_at_the_daily_sync_and_never_sent_again(db, settings, live_facts, live):
    _, chicago, _, ad = running(db, settings, live_facts)
    live()
    google = Accounts()
    google.lose_next = True
    with google.client() as client, pytest.raises(ValueError, match="Google Ads didn't answer when Studio created"):
        autopilot.arm_creative(db, settings, client, chicago, ad, "control")
    row = placed(db, ad, chicago)
    assert row.status == "uncertain" and row.evidence["placed"] == {"12": ""}
    with google.client() as client:
        assert autopilot.arm_creative(db, settings, client, chicago, ad, "control").status == "uncertain"
        assert len(google.created) == 1  # Waiting for the daily read, nothing is sent again.
        # As a worker that stopped mid-request leaves it. A request just sent may still be answered, so it waits.
        row.status = "sending"
        db.commit()
        creative.observe_delivery(db, row, AdsAPI(db, settings, chicago, client))
        assert (row.status, row.evidence["placed"]) == ("sending", {"12": ""})
        row.evidence = row.evidence | {"claimed_at": (now() - timedelta(minutes=20)).isoformat()}
        db.commit()
        creative.observe_delivery(db, row, AdsAPI(db, settings, chicago, client))
        assert (row.status, row.evidence["placed"]) == ("reviewed", {"12": "700"})
        assert autopilot.arm_creative(db, settings, client, chicago, ad, "control").status == "created_paused"
    assert [b["mutateOperations"][-1]["adGroupAdOperation"]["create"]["adGroup"][-2:] for b in google.created] == [
        "12", "13"]


def test_an_ad_a_person_already_created_counts_as_the_arms_ad(db, settings, live_facts, live):
    _, chicago, _, ad = running(db, settings, live_facts)
    live()
    google = Accounts()
    google.google_ads["12~555"], google.urls["12~555"] = "ENABLED", ["https://tudelu.com/"]
    with google.client() as client:
        assert autopilot.arm_creative(db, settings, client, chicago, ad, "control").status == "reviewed"
    assert not google.created


def test_google_demand_gen_ads_carry_the_square_logo_from_the_library(db, settings, live_facts, live, house_logo):
    _, chicago, _, ad = running(db, settings, live_facts)
    with TestClient(create_app(settings), base_url="https://testserver") as web:
        page = web.get("/admin/ads?tab=experiments").text
        assert "Demand Gen ads carry a square Tudelu logo, and the library has none yet." in page
        assert 'href="/admin/upload?logo=square#square-logo"' in page
        form = web.get("/admin/upload?logo=square").text
        assert re.search(r'name="ad_logo"\s+checked', form)
        csrf = re.search(r'name="csrf" value="([^"]+)"', form)[1]
        stream = io.BytesIO()
        Image.new("RGBA", (512, 512), (23, 61, 53, 255)).save(stream, format="PNG")
        fields = {"csrf": csrf, "source": "company", "rights": "public", "tags": "{}", "ad_logo": "on"}
        web.post("/forms/assets", data=fields, files={"file": ("square-logo.png", stream.getvalue(), "image/png")})
        logo = line_ads.square_logo(db)
        assert logo and logo.original_name == "square-logo.png" and logo.tags["ad_logo"]
        assert "Studio adds <a href=\"/admin/assets/" + logo.id in web.get("/admin/ads?tab=experiments").text
    assert default_logo(db).id == house_logo.id  # Videos still end on the house logo.
    live()
    google = Accounts(channel="DEMAND_GEN")
    with google.client() as client:
        assert autopilot.arm_creative(db, settings, client, chicago, ad, "control").status == "created_paused"
    # The logo goes to Google once for the ad, and the ad into each of the campaign's ad groups.
    assert len(google.uploads) == 1 and google.uploads[0]["name"].startswith("Tudelu logo ") and len(google.created) == 3
    visual = google.created[0]["mutateOperations"][-1]["adGroupAdOperation"]["create"]["ad"]["demandGenMultiAssetAd"]
    assert visual["logoImages"] == [{"asset": "customers/1234567890/assets/600"}] and visual["squareMarketingImages"]


def test_without_a_square_logo_demand_gen_arms_wait_for_one(db, settings, live_facts, live, house_logo):
    _, chicago, _, ad = running(db, settings, live_facts)
    live()
    with Accounts(channel="DEMAND_GEN").client() as client, pytest.raises(ValueError, match=(
            "Google Demand Gen ads need a square Tudelu logo.*choose Upload the square logo")):
        autopilot.arm_creative(db, settings, client, chicago, ad, "control")


def test_chatgpt_arms_go_into_each_active_ad_group_and_start(db, settings, live_facts, live):
    _, chats, _, ad = running(db, settings, live_facts, "chatgpt", "adacct_1", ("41", "43"))
    live()
    accounts = Accounts()
    with accounts.client() as client:
        row = autopilot.arm_creative(db, settings, client, chats, ad, "control")
        assert row.status == "created_paused" and row.evidence["placed"] == {"ag1": "ad_0"}
        assert accounts.created[0]["status"] == "paused" and accounts.created[0]["creative"]["file_id"] == "file_1"
        line_ads.start(db, settings, row, AdsAPI(db, settings, chats, client), "automation")
    assert row.status == "active" and accounts.chatgpt_ads["ad_0"]["status"] == "active"


def test_reddit_arms_post_as_the_tudelu_profile(db, settings, live_facts, live):
    assert settings.reddit_ads_profile == "u/tudelu_ny"
    _, homes, _, ad = running(db, settings, live_facts, "reddit", "a2_test", ("21", "22"))
    live()
    accounts = Accounts()
    with accounts.client() as client:
        row = autopilot.arm_creative(db, settings, client, homes, ad, "control")
        assert accounts.posted_as == "t2_tudelu" and accounts.reddit_ads["90"]["configured_status"] == "PAUSED"
        assert row.status == "created_paused"
        line_ads.start(db, settings, row, AdsAPI(db, settings, homes, client), "automation")
    assert row.status == "active" and accounts.reddit_ads["90"]["configured_status"] == "ACTIVE"
