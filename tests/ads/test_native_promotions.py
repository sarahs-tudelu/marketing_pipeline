import base64
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from social.ads import crm
from social.ads.data import LineInput, policy, register
from social.ads.models import AdCreative, PlatformAd, PostPromotion, PromotionRule
from social.ads.promotions import automatic, creative
from social.app import create_app
from social.db import now, sessions
from social.facts import save_facts
from social.models import Asset, CheckResult, Engagement, FactSheet, MediaJob, Post
from social.providers import Providers
from social.publishing.pipeline import draft
from social.storage import ingest
from tests.ads.test_paid_platforms import authorize
from tests.studio.test_video_rules import HOUSE_TAGS, house_video


class Advertiser:
    """Simulate the documented HTTP contracts and reject unexpected reads or writes."""

    def __init__(self, platform, line):
        self.platform, self.line = platform, line
        self.writes, self.uploads, self.polls = [], 0, 0
        self.daily = line.daily_cents
        self.lost, self.other_parent, self.readback_failure = False, False, False
        self.channels = {"youtubeShorts": True}
        self.reddit_status = "PENDING_APPROVAL"
        self.reddit_profiles = [{"id": "280", "name": "TestBrand", "reddit_user_id": "t2_actor"}]
        self.thumbnail_url = ""

    def handle(self, request):
        path, method = request.url.path, request.method
        body = (
            json.loads(request.content)
            if "application/json" in request.headers.get("Content-Type", "")
            else {}
        )
        if self.platform in {"google", "youtube"}:
            if path.endswith("/youTubeVideoUploads:create"):
                assert body["youTubeVideoUpload"]["videoPrivacy"] == "UNLISTED"
                return httpx.Response(
                    200, headers={"x-goog-upload-url": "https://googleads.googleapis.com/upload-test"}
                )
            if path == "/upload-test":
                assert method == "PUT" and b"ftyp" in request.content[:32]
                self.uploads += 1
                data = {"resourceName": "customers/1234567890/youTubeVideoUploads/88"}
            elif path.endswith("googleAds:mutate"):
                ops = body["mutateOperations"]
                create = ops[-1]["adGroupAdOperation"]["create"]
                assert (
                    create["adGroup"] == "customers/1234567890/adGroups/12" and create["status"] == "ENABLED"
                )
                assert "utm_content=" in create["ad"]["finalUrls"][0]
                if "demandGenVideoResponsiveAd" in create["ad"]:
                    assert (
                        ops[0]["assetOperation"]["create"]["youtubeVideoAsset"]["youtubeVideoId"]
                        == "abcd1234567"
                    )
                elif self.channel == "DEMAND_GEN":
                    image = ops[0]["assetOperation"]["create"]
                    visual = create["ad"]["demandGenMultiAssetAd"]
                    assert visual["squareMarketingImages"] == [{"asset": image["resourceName"]}]
                    assert visual["logoImages"] == [{"asset": "customers/1234567890/assets/15"}]
                    assert base64.b64decode(image["imageAsset"]["data"]).startswith(bytes.fromhex("ffd8"))
                else:
                    assert len(create["ad"]["responsiveSearchAd"]["headlines"]) == 3
                self.writes.append(body)
                if self.lost:
                    raise httpx.ReadError("test disconnect")
                data = {
                    "mutateOperationResponses": [
                        {"adGroupAdResult": {"resourceName": "customers/1234567890/adGroupAds/12~70"}}
                    ]
                }
            else:
                assert path.endswith("googleAds:search")
                query = body["query"]
                channel = self.channel
                campaign = {"id": self.line.report_id, "status": "ENABLED", "advertisingChannelType": channel}
                if " FROM campaign " in query:
                    row = {
                        "customer": {"id": self.line.account, "currencyCode": "USD"},
                        "campaign": campaign,
                        "campaignBudget": {
                            "amountMicros": str(self.daily * 10000),
                            "referenceCount": "1",
                            "period": "DAILY",
                        },
                    }
                elif " FROM ad_group " in query:
                    if "ad_group.id = 12 " not in query:
                        return httpx.Response(200, json={"results": []})
                    row = {
                        "campaign": campaign | {"id": "99" if self.other_parent else self.line.report_id},
                        "adGroup": {
                            "id": "12",
                            "type": "SEARCH_STANDARD",
                            "status": "ENABLED",
                            "demandGenAdGroupSettings": {
                                "channelControls": {
                                    "channelConfig": "SELECTED_CHANNELS",
                                    "selectedChannels": self.channels,
                                }
                            },
                        },
                    }
                elif " FROM asset " in query:
                    row = {
                        "asset": {
                            "id": "15",
                            "type": "IMAGE",
                            "imageAsset": {"fullSize": {"widthPixels": 600, "heightPixels": 600}},
                        }
                    }
                elif " FROM you_tube_video_upload " in query:
                    self.polls += 1
                    row = {
                        "youTubeVideoUpload": {
                            "state": "UPLOADED" if self.polls == 1 else "PROCESSED",
                            "videoId": "abcd1234567",
                        }
                    }
                else:
                    assert " FROM ad_group_ad " in query
                    if self.readback_failure:
                        self.readback_failure = False
                        raise httpx.ReadError("readback interrupted")
                    row = {
                        "campaign": campaign,
                        "adGroup": {"id": "12"},
                        "adGroupAd": {"ad": {"id": "70"}, "status": "ENABLED"},
                    }
                data = {"results": [row]}
        elif self.platform == "microsoft":
            if path.endswith("/Account/Query"):
                data = {"Account": {"Id": 1234567890, "CurrencyCode": "USD", "ParentCustomerId": 88}}
            elif path.endswith("/Campaigns/QueryByIds"):
                data = {"Campaigns": [{"Id": 42, "Status": "Active", "DailyBudget": self.daily / 100}]}
            elif path.endswith("/AdGroups/QueryByIds"):
                assert body == {"CampaignId": 42, "AdGroupIds": [12]}
                data = {"AdGroups": [{"Id": 12, "Status": "Active"}]}
            elif path.endswith("/Ads/QueryByIds"):
                assert body["AdGroupId"] == 12 and body["AdIds"] == [70]
                data = {"Ads": [{"Id": 70, "Status": "Active", "EditorialStatus": "Inactive"}]}
            else:
                assert path.endswith("/Ads") and method == "POST"
                ad = body["Ads"][0]
                assert ad["Status"] == "Active" and len(ad["Headlines"]) == 3 and body["AdGroupId"] == 12
                assert "utm_content=" in ad["FinalUrls"][0]
                self.writes.append(body)
                data = {"AdIds": [70]}
        elif self.platform == "chatgpt":
            if path.endswith("/ad_account"):
                data = {"id": self.line.account, "currency_code": "USD"}
            elif path.endswith("/campaigns/42"):
                data = {
                    "id": "42",
                    "status": "active",
                    "budget": {"daily_spend_limit_micros": self.daily * 10000},
                }
            elif path.endswith("/ad_groups"):
                assert request.url.params["campaign_id"] == "42"
                data = {"data": [{"id": "12", "status": "active"}], "has_more": False}
            elif path.endswith("/upload"):
                assert b"filename=" in request.content and b"\xff\xd8" in request.content
                self.uploads += 1
                data = {"file_id": "file_test"}
            elif method == "POST":
                assert path.endswith("/ads") and body["status"] == "active" and body["ad_group_id"] == "12"
                assert (
                    body["creative"]["file_id"] == "file_test"
                    and "utm_content=" in body["creative"]["target_url"]
                )
                self.writes.append(body)
                data = {"id": "70"}
            else:
                assert path.endswith("/ads") and request.url.params["ad_group_id"] == "12"
                data = {"data": [{"id": "70", "status": "active", "review_status": "in_review"}]}
        else:
            if path.endswith("/ad_accounts/a2_test"):
                data = {"id": "a2_test", "currency": "USD"}
            elif path.endswith("/ad_groups/42"):
                data = {
                    "id": "42",
                    "campaign_id": "13",
                    "ad_account_id": "a2_test",
                    "goal_type": "DAILY_SPEND",
                    "configured_status": "ACTIVE",
                    "goal_value": self.daily * 10000,
                }
            elif path.endswith("/campaigns/13"):
                data = {"id": "13", "ad_account_id": "a2_test", "configured_status": "ACTIVE"}
            elif path.endswith("/ad_accounts/a2_test/profiles"):
                assert method == "GET"
                if not request.url.params.get("page.token"):
                    return httpx.Response(200, json={
                        "data": [{"id": "40", "name": "OtherBrand", "reddit_user_id": "t2_other"}],
                        "pagination": {"next_url": "?page.token=2"},
                    })
                data = self.reddit_profiles
            elif path.endswith("/profiles/t2_actor/structured_posts/jobs"):
                content = body["data"]["creative"]
                assert content[content["type"].lower()]["media"]["type"] == "URL"
                if content["type"] == "VIDEO":
                    self.thumbnail_url = content["thumbnail"]["media"]["url"]
                self.uploads += 1
                data = {"id": "80"}
            elif path.endswith("/structured_posts/jobs/80"):
                self.polls += 1
                data = {
                    "id": "80",
                    "status": "PROCESSING" if self.polls == 1 else "SUCCESS",
                    "post_id": "t3_test",
                }
            elif path.endswith("/ads/70"):
                data = {
                    "id": "70",
                    "ad_account_id": "a2_test",
                    "ad_group_id": "42",
                    "configured_status": "ACTIVE",
                    "effective_status": self.reddit_status,
                }
            else:
                assert path.endswith("/ad_accounts/a2_test/ads") and body["data"]["post_id"] == "t3_test"
                assert (
                    body["data"]["configured_status"] == "ACTIVE"
                    and "utm_content=" in body["data"]["click_url"]
                )
                self.writes.append(body)
                data = {"id": "70"}
            data = {"data": data}
        return httpx.Response(200, json=data)


@pytest.fixture
def launch(db, settings, post, monkeypatch):
    fixture = Providers(settings.model_copy())
    monkeypatch.setattr("social.publishing.pipeline.Providers", lambda _: fixture)
    monkeypatch.setattr("social.publishing.gate.Providers", lambda _: fixture)
    monkeypatch.setattr("social.assets.visual_context.ensure_visual_summary", lambda *a: None)
    monkeypatch.setattr("social.ads.promotions.native_ads.public_url", lambda url: url)
    settings.ai_mode, settings.auth_mode, settings.embedding_provider = "live", "basic", "openai"
    settings.post_promotions_enabled = True
    settings.admin_username, settings.admin_password = "tester", SecretStr("test-password")
    settings.media_base_url = "https://media.example.test/media"
    policy(db).monthly_cents = 50000
    sheet = db.get(FactSheet, post.facts_id)
    post.facts_id = save_facts(
        db,
        sheet.document
        | {"demo_only": False, "version": "native-test", "canonical_urls": ["https://tudelu.com/"]},
    ).id
    post.status, post.dry_run, post.remote_id, post.published_at = (
        "published",
        False,
        "urn:li:share:12",
        now(),
    )

    def configure(platform, *, video_source=False, campaign_id="42", demand_gen=False, profile="u/testbrand"):
        account = "a2_test" if platform == "reddit" else "1234567890"
        line = register(
            db,
            LineInput(
                platform=platform,
                account=account,
                report_id=campaign_id,
                budget_id=campaign_id,
                daily_cents=500,
                currency="USD",
            ),
            "tester",
        )
        authorize(db, settings, line.network)
        if platform == "youtube" or video_source:
            video = ingest(db, settings, house_video(), "approved.mp4", rights="public", tags=HOUSE_TAGS)
            post.asset_ids = [video.id]
        db.commit()
        fake = Advertiser(platform, line)
        fake.channel = "DEMAND_GEN" if demand_gen or platform == "youtube" else "SEARCH"
        monkeypatch.setattr(crm, "client", lambda: httpx.Client(transport=httpx.MockTransport(fake.handle)))
        with TestClient(create_app(settings), base_url="https://studio.example.test") as client:
            client.auth = ("tester", "test-password")
            assert "Launch ads from Studio posts" in client.get("/admin/ads?tab=automatic").text
            form = {
                "csrf": client.get("/api/session").json()["csrf"],
                "tab": "automatic",
                "destination": f"{platform}/{line.id}/500",
                "caption_mode": "optimize",
                "selection": "all",
                "source_platform": post.platform,
            }
            if platform == "reddit":
                form["profile_id"] = profile
            else:
                form["group_id"] = "12"
            if platform == "youtube" or demand_gen:
                form["logo_id"] = "15"
            page = client.post("/forms/ads/promotion_rule", data=form)
            assert "Automatic promotion enabled" in page.text
        return fake

    return configure


def tick(db, settings):
    automatic.tick(sessions(db.get_bind()), settings)
    db.expire_all()
    return db.scalars(select(PostPromotion)).all()


def published_copy(db, source, platform):
    copy = draft(db, platform, source.campaign, source.asset_ids, source.facts_id, source.product)
    copy.caption, copy.parts, copy.fact_ids = (
        source.caption + " Explore the project.",
        source.parts,
        source.fact_ids,
    )
    copy.published_at, copy.remote_id, copy.status, copy.dry_run = now(), "123_456", "published", False
    db.commit()
    return copy


@pytest.mark.parametrize("batch", [True, False])
def test_cross_posts_make_one_google_ad_and_one_content_group(db, settings, post, launch, batch):
    from social.ads.promotions.promotion_content import recent_groups

    advertiser = launch("google")
    rule = db.get(PromotionRule, "google")
    rule.source_platform = ""
    other = published_copy(db, post, "facebook")
    if batch:
        # A Studio idea can produce different platform-specific files.
        other.asset_ids = [
            ingest(db, settings, house_video(), "version.mp4", rights="public", tags=HOUSE_TAGS).id
        ]
        for src in (post, other):
            db.add(
                MediaJob(platform=src.platform, post_id=src.id, batch_key="idea:1:" + src.platform, brief={})
            )
    db.commit()
    [job] = tick(db, settings)
    assert job.status == "launched", job.detail
    assert len(tick(db, settings)) == len(advertiser.writes) == 1
    [group] = recent_groups(db)
    assert set(group["sources"]) == {post.id, other.id}
    with TestClient(create_app(settings), base_url="https://studio.example.test") as client:
        client.auth = ("tester", "test-password")
        promotion_list = client.get("/admin/ads?tab=pending").text.split('id="ads-pending"')[1].split("<footer>")[0]
        assert promotion_list.count('class="promotion-group"') == 1 and "Launched" in promotion_list
        assert f'/posts/{post.id}"' in promotion_list and f'/posts/{other.id}"' in promotion_list


def test_same_campaign_with_different_content_queues_both(db, settings, post, launch):
    launch("google")
    db.get(PromotionRule, "google").source_platform = ""
    copy = published_copy(db, post, "facebook")
    copy.asset_ids = [ingest(db, settings, house_video(), "room.mp4", rights="public", tags=HOUSE_TAGS).id]
    db.commit()
    automatic.discover(db, settings)
    jobs = db.scalars(select(PostPromotion)).all()
    assert {j.source_id for j in jobs} == {post.id, copy.id} and all(j.status == "queued" for j in jobs)


def test_repaired_cross_posts_offer_one_candidate_and_choose_compatible_source(db, settings, post, launch):
    launch("google")
    other = published_copy(db, post, "facebook")
    other.asset_ids = [ingest(db, settings, house_video(), "revised.mp4", rights="public", tags=HOUSE_TAGS).id]
    for item, likes in [(post, 1), (other, 6)]:
        item.published_at = now() - timedelta(days=4)
        item.caption = "Explore the space."
        db.add(Engagement(post_id=item.id, simulated=False, metrics={"views": 10, "likeCount": likes}))
    middle = draft(db, "facebook", post.campaign, post.asset_ids, post.facts_id)
    original = draft(db, "facebook", post.campaign, post.asset_ids, post.facts_id)
    db.add_all([MediaJob(platform=post.platform, post_id=post.id, batch_key="idea:1:" + post.platform, brief={}),
                MediaJob(platform="facebook", post_id=original.id, batch_key="idea:1:facebook", brief={}),
                MediaJob(platform="facebook", post_id=middle.id, batch_key="edit:1:facebook",
                         brief={"replaces": {"post_id": original.id}}),
                MediaJob(platform="facebook", post_id=other.id, batch_key="edit:2:facebook",
                         brief={"replaces": {"post_id": middle.id}})])
    db.commit()
    [group] = creative.candidate_groups(db)
    assert group["post"].id == other.id and group["rate"] == .6 and len(group["sources"]) == 2
    from types import SimpleNamespace
    assert creative.promotion_source(db, "content/" + other.id, SimpleNamespace(platform=post.platform, campaign_ids=[]),
                                     match_platform=True).id == post.id
    with TestClient(create_app(settings), base_url="https://studio.example.test") as client:
        client.auth = ("tester", "test-password")
        html = client.get("/admin/ads?tab=creative").text.split("<h3>Promotion candidates</h3>")[1]
        assert html.split("</tbody>")[0].count('<th scope="row">') == 1
        assert html.count('<option value="content/') == 1 and "2 source posts" in html


@pytest.mark.parametrize("video", [False, True])
def test_google_demand_gen_launches_reviewed_media_once(db, settings, launch, video):
    advertiser = launch("google", demand_gen=True, video_source=video)
    [job] = tick(db, settings)
    if video:
        assert "processing" in job.detail.lower()
        job.next_attempt = now()
        db.commit()
        [job] = tick(db, settings)
    assert job.status == "launched", job.detail
    assert len(tick(db, settings)) == len(advertiser.writes) == 1
    assert advertiser.uploads == int(video)


def test_google_rejects_campaign_id_in_ad_group_field_before_saving(db, settings, launch):
    provider = launch("google")
    with TestClient(create_app(settings), base_url="https://studio.example.test") as client:
        client.auth = ("tester", "test-password")
        page = client.post("/forms/ads/promotion_rule", data={
            "csrf": client.get("/api/session").json()["csrf"], "tab": "automatic",
            "destination": f"google/{provider.line.id}/500", "caption_mode": "optimize", "selection": "all",
            "group_id": "42", "logo_id": "15",
        })
        assert "ad group 42 under campaign 42" in page.text
    assert db.get(PromotionRule, "google").destination_options == {"group_id": "12"}
    assert not provider.writes


def test_corrected_google_group_resumes_old_unsent_hold(db, settings, launch):
    provider = launch("google", demand_gen=True)
    provider.other_parent = True
    [job] = tick(db, settings)
    assert db.get(AdCreative, job.creative_id).status == "reviewed" and not provider.writes
    job.status, job.detail = "held", "The advertiser could not confirm the selected object."
    db.commit()
    provider.other_parent = False
    [job] = tick(db, settings)
    assert job.status == "launched" and len(provider.writes) == 1


def test_concurrent_discovery_reserves_one_source(db, settings, post, launch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    launch("google")
    db.get(PromotionRule, "google").source_platform = ""
    published_copy(db, post, "facebook")
    factory = sessions(db.get_bind())
    start = Barrier(2)

    def discover():
        with factory() as session:
            start.wait(timeout=10)
            automatic.discover(session, settings)
            session.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = [pool.submit(discover) for _ in range(2)]
        for run in runs:
            run.result(timeout=30)
    assert len(db.scalars(select(PostPromotion)).all()) == 1


def test_old_duplicate_cannot_retry_or_send_after_an_uncertain_create(db, settings, post, launch):
    advertiser = launch("google")
    advertiser.lost = True
    [first] = tick(db, settings)
    assert len(advertiser.writes) == 1 and db.get(AdCreative, first.creative_id).status == "uncertain"
    db.get(PromotionRule, "google").source_platform = ""
    other = published_copy(db, post, "facebook")
    duplicate = PostPromotion(
        platform=first.platform,
        variant=first.variant,
        revision=first.revision,
        line_id=first.line_id,
        source_id=other.id,
        source_digest="legacy",
        status="held",
    )
    db.add(duplicate)
    db.commit()
    with pytest.raises(ValueError, match="already represents"):
        automatic.retry(db, duplicate, "tester")
    db.rollback()
    tick(db, settings)
    assert duplicate.status == "cancelled" and first.id in duplicate.detail
    assert len(advertiser.writes) == 1


def test_existing_ad_matched_to_a_sibling_blocks_the_google_placement(db, settings, post, launch):
    advertiser = launch("google")
    sibling = published_copy(db, post, "instagram")
    db.add(
        PlatformAd(
            network=advertiser.line.network,
            account=advertiser.line.account,
            platform="google",
            line_id=advertiser.line.id,
            remote_id="123",
            state="active",
            post_id=sibling.id,
        )
    )
    db.commit()
    assert tick(db, settings) == [] and not advertiser.writes


def test_google_and_youtube_get_one_placement_each_for_shared_content(db, settings, post, launch):
    launch("google")
    launch("youtube", campaign_id="47")
    for rule in db.scalars(select(PromotionRule)):
        rule.source_platform = ""
    published_copy(db, post, "facebook")
    automatic.discover(db, settings)
    automatic.discover(db, settings)
    assert sorted(db.scalars(select(PostPromotion.platform))) == ["google", "youtube"]


def test_youtube_channel_post_needs_a_separate_youtube_ad(db, settings, post, launch):
    post.platform, post.remote_id = "youtube", "dQw4w9WgXcQ"
    advertiser = launch("youtube")
    with pytest.raises(ValueError, match="destination-specific ad copy"):
        automatic.configure(
            db, settings, advertiser.line, 500, "published", "original", "", "tester",
            source_platform="youtube", group_id="12", logo_id="15",
        )
    db.rollback()
    [job] = tick(db, settings)
    assert job.status == "queued" and advertiser.uploads == 1
    job.next_attempt = now()
    db.commit()
    [job] = tick(db, settings)
    assert job.status == "launched", job.detail
    assert job.source_id == post.id and job.platform == "youtube"
    assert job.post_id != post.id and db.get(Post, job.post_id).ad_only
    assert len(tick(db, settings)) == len(advertiser.writes) == 1


@pytest.mark.parametrize("historical", [True, False])
def test_identical_search_fields_are_reserved_even_for_other_content(db, settings, post, launch, historical):
    from social.ads.promotions.promotion_content import DuplicatePlacement, reserve_creative
    from social.storage import load_assets

    advertiser = launch("google")
    [job] = tick(db, settings)
    assert job.status == "launched"
    delivered = db.get(AdCreative, job.creative_id)
    assert delivered.evidence["placement_signature"]
    if historical:
        delivered.evidence = {k: v for k, v in delivered.evidence.items() if k != "placement_signature"}
    original = db.get(Post, job.post_id)
    asset = ingest(db, settings, house_video(), "different.mp4", rights="public", tags=HOUSE_TAGS)
    another = draft(db, "google", "Different idea", [asset.id], post.facts_id, ad_only=True)
    another.parts = list(reversed(original.parts))
    another.fact_ids = original.fact_ids
    row = AdCreative(post_id=another.id, line_id=advertiser.line.id, status="reviewed", evidence={})
    db.add(row)
    db.flush()
    with pytest.raises(DuplicatePlacement, match="already uses this ad content"):
        reserve_creative(db, row, advertiser.line, another, load_assets(db, another.asset_ids))
    assert len(advertiser.writes) == 1


@pytest.mark.parametrize("platform", ["google", "microsoft", "chatgpt", "reddit", "youtube"])
def test_worker_launches_destination_ad_once(db, settings, post, launch, platform):
    advertiser = launch(platform)
    [job] = tick(db, settings)
    if platform in {"reddit", "youtube"}:
        assert job.status == "queued" and any(
            word in job.detail.lower() for word in ("processing", "preparing")
        ), job.detail
        job.next_attempt = now()
        db.commit()
        [job] = tick(db, settings)
        assert advertiser.uploads == 1
    assert job.status == "launched", job.detail
    paid = db.get(Post, job.post_id)
    assert paid.platform == platform and paid.style_tags["source_post_id"] == post.id
    assert db.get(AdCreative, job.creative_id).remote_id == "70"
    assert len(tick(db, settings)) == len(advertiser.writes) == 1


@pytest.mark.parametrize("scenario", ["budget", "parent", "lost"])
def test_wrong_target_or_unconfirmed_create_stops_worker(db, settings, launch, scenario):
    provider = launch("google")
    if scenario == "budget":
        provider.daily += 1
    elif scenario == "parent":
        provider.other_parent = True
    else:
        provider.lost = True
    [job] = tick(db, settings)
    job.next_attempt = now()
    db.commit()
    [job] = tick(db, settings)
    assert job.status != "launched" and len(provider.writes) == (1 if scenario == "lost" else 0)
    if scenario == "lost":
        assert job.status == "held" and db.get(AdCreative, job.creative_id).status == "uncertain"


def test_one_source_can_queue_for_multiple_destinations(db, settings, post, launch):
    launch("google")
    launch("chatgpt")
    automatic.discover(db, settings)
    automatic.discover(db, settings)
    assert db.execute(
        select(PostPromotion.source_id, PostPromotion.platform).order_by(PostPromotion.platform)
    ).all() == [(post.id, "chatgpt"), (post.id, "google")]


def test_google_promotes_an_ai_video_using_a_verified_disclosure_copy(db, settings, post, launch):
    post.platform, post.remote_id = "facebook", "123_456"
    provider = launch("google", video_source=True)
    original = db.get(Asset, post.asset_ids[0])
    original.source, original.generator, original.prompt = "ai_edited", "video model", "Show a partition"
    post.ai_disclosure = True
    db.commit()
    [job] = tick(db, settings)
    paid = db.get(Post, job.post_id)
    assert job.status == "launched", job.detail
    assert post.asset_ids == [original.id] and paid.asset_ids != post.asset_ids
    disclosure = db.scalars(
        select(CheckResult)
        .where(CheckResult.post_id == paid.id, CheckResult.name == "disclosure")
        .order_by(CheckResult.id.desc())
    ).first()
    assert disclosure.passed and disclosure.details["metadata_verified"]
    assert disclosure.details["embedded_evidence"][0]["derived_from"] == "urn:sha256:" + original.checksum
    assert provider.uploads == 0 and len(provider.writes) == 1


def test_retry_reads_saved_ad_after_lost_confirmation(db, settings, launch):
    provider = launch("google")
    provider.readback_failure = True
    [job] = tick(db, settings)
    assert job.status == "queued" and db.get(AdCreative, job.creative_id).remote_id == "70"
    job.next_attempt = now()
    db.commit()
    [job] = tick(db, settings)
    assert job.status == "launched" and len(provider.writes) == 1


def test_disabling_rule_during_processing_prevents_launch(db, settings, launch):
    provider = launch("youtube")
    [job] = tick(db, settings)
    assert job.status == "queued" and provider.uploads == 1
    automatic.disable(db, db.get(PromotionRule, "youtube"), "tester")
    job.next_attempt = now()
    db.commit()
    [job] = tick(db, settings)
    assert job.status == "cancelled" and not provider.writes


def test_youtube_rejects_ad_group_with_other_channels_before_upload(db, settings, launch):
    provider = launch("youtube")
    provider.channels["discover"] = True
    [job] = tick(db, settings)
    assert "only YouTube channels" in job.detail
    assert provider.uploads == 0 and not provider.writes


def test_blocked_reddit_ad_rechecks_existing_id_after_account_recovers(db, settings, launch):
    provider = launch("reddit", profile="t2_actor")
    [job] = tick(db, settings)
    provider.reddit_status = "PENDING_BILLING_INFO"
    job.next_attempt = now()
    db.commit()
    [job] = tick(db, settings)
    ad = db.get(AdCreative, job.creative_id)
    assert job.status == "held" and ad.status == "uncertain" and ad.remote_id == "70"
    provider.reddit_status = "ACTIVE"
    automatic.retry(db, job, "tester")
    db.commit()
    [job] = tick(db, settings)
    assert job.status == "launched" and len(provider.writes) == 1


def test_reddit_rule_resolves_username_and_rechecks_assigned_profile(db, settings, launch):
    provider = launch("reddit")
    rule = db.get(PromotionRule, "reddit")
    assert rule.destination_options["profile_id"] == "t2_actor"
    for value, message in (("a2_test", "ad account field"), ("u/unassigned", "did not list")):
        with pytest.raises(ValueError, match=message):
            automatic.configure(
                db, settings, provider.line, 500, "all", "optimize", "", "tester", profile_id=value
            )
        db.rollback()
    provider.reddit_profiles = []
    [job] = tick(db, settings)
    assert "did not list" in job.detail
    assert provider.uploads == 0 and not provider.writes


def test_reddit_video_thumbnail_is_available_from_studio_media(db, settings, post, launch):
    provider = launch("reddit", video_source=True)
    [job] = tick(db, settings)
    assert provider.thumbnail_url and job.status == "queued", job.detail
    url = httpx.URL(provider.thumbnail_url)
    frame = db.scalars(select(Asset).where(Asset.storage_key == url.path.rsplit("/", 1)[1])).one()
    assert frame.tags["source_asset_ids"] == post.asset_ids
    assert frame.rights == db.get(Asset, post.asset_ids[0]).rights
    with TestClient(create_app(settings), base_url="https://media.example.test") as client:
        response = client.get(url.path)
        assert response.status_code == 200 and response.content.startswith(b"\xff\xd8")
    job.next_attempt = now()
    db.commit()
    [job] = tick(db, settings)
    assert job.status == "launched" and len(provider.writes) == 1 and provider.uploads == 1
