"""Create and read back destination-specific ads in an existing advertiser ad group."""

import base64
import hashlib
import io
import re
from urllib.parse import urlsplit

from sqlalchemy import select

from social.models import Asset
from social.security import public_url
from social.storage import ingest, storage

from ..campaign_providers import CampaignRejected, RedditDestinationError, match_id, reddit_message


class MediaProcessing(ValueError):
    """The provider accepted the media and the worker can poll it again."""


class RedditPostFailed(ValueError):
    def __init__(self, job_id, status, reason):
        super().__init__(f"Reddit post preparation {job_id} failed ({status}). {reason}".strip())
        self.job_id = job_id


def identifier(value, pattern=r"[a-zA-Z0-9_-]{1,100}"):
    if not re.fullmatch(pattern, str(value or "")):
        raise ValueError("The advertiser returned an invalid resource ID.")
    return str(value)


def one(rows):
    if len(rows) != 1 or not rows[0]:
        raise ValueError("The advertiser could not confirm the selected object.")
    return rows[0]


def media_bytes(settings, asset):
    store = storage(settings)
    try:
        data = store.read(asset.storage_key)
    finally:
        if hasattr(store, "client"):
            store.client.close()
    if hashlib.sha256(data).hexdigest() != asset.checksum:
        raise ValueError("The media bytes changed after review.")
    return data


def demand_gen_image_slot(asset):
    media = asset.media
    if media["mime"] in {"image/jpeg", "image/png", "image/gif"}:
        w, h = media.get("width", 0), media.get("height", 0)
        if min(w, h) >= 300 and abs(w / h - 1) <= 0.01:
            return "squareMarketingImages"
        if w >= 600 and h >= 314 and abs(w / h / 1.91 - 1) <= 0.01:
            return "marketingImages"
    return ""


class Placement:
    def __init__(self, db, api, options):
        self.db, self.api, self.line, self.options = db, api, api.line, options
        self.group = identifier(options["group_id"])


class GooglePlacement(Placement):
    def query(self, query, resource):
        data = self.api.request("POST", self.api.base + "/googleAds:search", json={"query": query})
        rows = data.get("results", [])
        if len(rows) != 1 or not rows[0]:
            raise ValueError(
                f"Google Ads could not find a unique {resource} in customer {self.line.account}."
            )
        return rows[0]

    def target(self):
        group = identifier(self.group, r"[0-9]+")
        fields = "campaign.id, campaign.advertising_channel_type, ad_group.id, ad_group.status, ad_group.type"
        channels = "ad_group.demand_gen_ad_group_settings.channel_controls"
        if self.line.platform == "youtube":
            fields += ", " + channels + ".channel_config"
            for channel in (
                "youtube_in_stream",
                "youtube_in_feed",
                "youtube_shorts",
                "discover",
                "gmail",
                "display",
                "maps",
            ):
                fields += ", " + channels + ".selected_channels." + channel
        rec = self.query(
            f"SELECT {fields} FROM ad_group WHERE ad_group.id = {group} "
            f"AND campaign.id = {self.line.report_id}",
            f"ad group {group} under campaign {self.line.report_id}",
        )
        match_id(rec["campaign"]["id"], self.line.report_id)
        ad_group = rec["adGroup"]
        match_id(ad_group["id"], group)
        if ad_group["status"] != "ENABLED":
            raise ValueError("Enable the selected Google Ads ad group first.")
        channel_type = rec["campaign"]["advertisingChannelType"]
        if self.line.platform == "google" and not self.options.get("logo_id"):
            if channel_type == "DEMAND_GEN":
                raise ValueError("Enter the campaign's square logo asset ID to use Google Demand Gen.")
            if channel_type != "SEARCH" or ad_group.get("type") != "SEARCH_STANDARD":
                raise ValueError("Select a standard Search ad group for responsive search ads.")
            return
        if channel_type != "DEMAND_GEN":
            raise ValueError("This visual placement requires an active Demand Gen campaign.")
        controls = ad_group.get("demandGenAdGroupSettings", {}).get("channelControls", {})
        selected = {k for k, enabled in controls.get("selectedChannels", {}).items() if enabled}
        if self.line.platform == "youtube" and (
            controls.get("channelConfig") != "SELECTED_CHANNELS"
            or not selected
            or not selected <= {"youtubeInStream", "youtubeInFeed", "youtubeShorts"}
        ):
            raise ValueError(
                "YouTube automatic launch needs a Demand Gen ad group with only YouTube channels selected."
            )
        logo = identifier(self.options["logo_id"], r"[0-9]+")
        asset = self.query(
            "SELECT asset.id, asset.type, asset.image_asset.full_size.width_pixels, "
            f"asset.image_asset.full_size.height_pixels FROM asset WHERE asset.id = {logo}",
            f"logo asset {logo}",
        )["asset"]
        match_id(asset["id"], logo)
        size = asset.get("imageAsset", {}).get("fullSize", {})
        w, h = int(size.get("widthPixels", 0)), int(size.get("heightPixels", 0))
        if asset["type"] != "IMAGE" or min(w, h) < 128 or abs(w - h) > 0.01 * h:
            raise ValueError("Select a square Google Ads logo asset at least 128 pixels wide.")

    def upload(self, settings, post, asset, title, claim):
        data = media_bytes(settings, asset)
        metadata = {
            "videoTitle": title,
            "videoPrivacy": "UNLISTED",
            "videoContentMetadata": {
                "generativeContentDisclosure": "GENERATIVE_CONTENT"
                if post.ai_disclosure
                else "NON_GENERATIVE_CONTENT"
            },
        }
        url = self.api.base.replace(".com/v", ".com/resumable/upload/v") + "/youTubeVideoUploads:create"
        result = self.api.send(
            "POST",
            url,
            json={"customerId": self.line.account, "youTubeVideoUpload": metadata},
            headers={
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Header-Content-Length": str(len(data)),
            },
        )
        if not result.is_success:
            raise CampaignRejected(f"Google refused to start the video upload (HTTP {result.status_code}).")
        session = result.headers.get("x-goog-upload-url", "")
        parsed = urlsplit(session)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "googleads.googleapis.com"
            or parsed.username
            or parsed.port not in {None, 443}
        ):
            raise ValueError("Google returned an unexpected video upload location.")
        claim()
        upload = self.api.request(
            "PUT",
            session,
            headers={
                "Content-Type": "application/octet-stream",
                "X-Goog-Upload-Command": "upload, finalize",
                "X-Goog-Upload-Offset": "0",
            },
            content=data,
            timeout=180,
        )
        prefix = f"customers/{self.line.account}/youTubeVideoUploads/"
        resource = upload.get("resourceName") or upload.get("resource_name", "")
        if not resource.startswith(prefix):
            raise ValueError("Google returned an upload from a different advertiser.")
        return identifier(resource[len(prefix) :], r"[0-9]+")

    def prepare(self, settings, post, assets, fields, url, name, stage):
        account = f"customers/{self.line.account}"
        if self.line.platform == "google" and not self.options.get("logo_id"):
            ad = {
                "responsiveSearchAd": {
                    "headlines": [{"text": v} for v in fields["Headlines"]],
                    "descriptions": [{"text": v} for v in fields["Descriptions"]],
                }
            }
            operations = []
        else:
            if len(assets) != 1:
                raise ValueError("Select a single reviewed image or video for this Demand Gen ad.")
            titles = fields["Headlines"] if self.line.platform == "google" else fields["Headline"]
            descriptions = fields["Descriptions"] if self.line.platform == "google" else fields["Description"]
            copy = {
                "headlines": [{"text": v} for v in titles[:5]],
                "descriptions": [{"text": v} for v in descriptions[:5]],
                "logoImages": [{"asset": account + "/assets/" + self.options["logo_id"]}],
            }
            temporary = account + "/assets/-1"
            asset = assets[0]
            if asset.media["mime"].startswith("video/"):
                uploaded = self.video_asset(settings, post, asset, titles[0], stage)
                ad = {
                    "name": name,
                    "demandGenVideoResponsiveAd": copy
                    | {
                        "businessName": {"text": "Tudelu"},
                        "longHeadlines": [{"text": titles[0]}],
                        "videos": [{"asset": temporary}],
                    },
                }
            else:
                slot = demand_gen_image_slot(asset)
                if self.line.platform != "google" or not slot:
                    raise ValueError(
                        "Demand Gen needs a reviewed square image (at least 300 × 300), "
                        "a 1.91:1 image (at least 600 × 314), or a video."
                    )
                data = media_bytes(settings, asset)
                uploaded = {"imageAsset": {"data": base64.b64encode(data).decode("ascii")}, "name": name}
                ad = {
                    "name": name,
                    "demandGenMultiAssetAd": copy | {"businessName": "Tudelu", slot: [{"asset": temporary}]},
                }
            operations = [{"assetOperation": {"create": uploaded | {"resourceName": temporary}}}]
        operations.append(
            {
                "adGroupAdOperation": {
                    "create": {
                        "adGroup": account + "/adGroups/" + self.group,
                        "status": "ENABLED",
                        "ad": ad | {"finalUrls": [url]},
                    }
                }
            }
        )
        return {"mutateOperations": operations}

    def video_asset(self, settings, post, asset, title, stage):
        upload = stage("youtube_upload", lambda claim: self.upload(settings, post, asset, title, claim))
        video = self.query(
            "SELECT you_tube_video_upload.state, you_tube_video_upload.video_id FROM "
            f"you_tube_video_upload WHERE you_tube_video_upload.video_upload_id = {identifier(upload, r'[0-9]+')}",
            f"video upload {upload}",
        )["youTubeVideoUpload"]
        if video["state"] in {"PENDING", "UPLOADED"}:
            raise MediaProcessing("YouTube is processing the uploaded video.")
        if video["state"] != "PROCESSED":
            raise ValueError("YouTube could not process the video: " + video["state"])
        return {"youtubeVideoAsset": {"youtubeVideoId": identifier(video["videoId"], r"[a-zA-Z0-9_-]{11}")}}

    def create(self, payload):
        response = self.api.request("POST", self.api.base + "/googleAds:mutate", json=payload)
        key = response["mutateOperationResponses"][-1]["adGroupAdResult"]["resourceName"]
        prefix = f"customers/{self.line.account}/adGroupAds/{self.group}~"
        if not key.startswith(prefix):
            raise ValueError("Google returned an ad from a different account or ad group.")
        return identifier(key.removeprefix(prefix), r"[0-9]+")

    def pause(self, payload):
        payload["mutateOperations"][-1]["adGroupAdOperation"]["create"]["status"] = "PAUSED"

    def start(self, key):
        ad = f"customers/{self.line.account}/adGroupAds/{self.group}~{identifier(key, r'[0-9]+')}"
        self.api.request("POST", self.api.base + "/googleAds:mutate", json={"mutateOperations": [
            {"adGroupAdOperation": {"update": {"resourceName": ad, "status": "ENABLED"}, "updateMask": "status"}}]})

    def confirm(self, key, name, *, paused=False):
        key = identifier(key, r"[0-9]+")
        r = self.query(
            "SELECT campaign.id, ad_group.id, ad_group_ad.ad.id, ad_group_ad.status, "
            "ad_group_ad.policy_summary.approval_status FROM ad_group_ad "
            f"WHERE ad_group.id = {self.group} AND ad_group_ad.ad.id = {key} AND campaign.id = {self.line.report_id}",
            f"ad {key} in ad group {self.group}",
        )
        match_id(r["campaign"]["id"], self.line.report_id)
        match_id(r["adGroup"]["id"], self.group)
        ad = r["adGroupAd"]
        match_id(ad["ad"]["id"], key)
        review = ad.get("policySummary", {}).get("approvalStatus", "")
        wanted = "PAUSED" if paused else "ENABLED"
        return ad["status"] == wanted and review != "DISAPPROVED", review or ad["status"]


class MicrosoftPlacement(Placement):
    def call(self, path, **body):
        url = self.api.campaign_url.rsplit("/", 1)[0] + "/" + path
        result = self.api.request("POST", url, json=body)
        if result.get("PartialErrors"):
            raise CampaignRejected(
                "Microsoft Advertising rejected the operation. "
                + str(result["PartialErrors"][0].get("Code", ""))
            )
        return result

    def target(self):
        if self.api.campaign()["Status"] != "Active":
            raise ValueError("The Microsoft Search campaign must be active for automatic launch.")
        row = one(
            self.call(
                "AdGroups/QueryByIds", CampaignId=int(self.line.report_id), AdGroupIds=[int(self.group)]
            )["AdGroups"]
        )
        match_id(row["Id"], self.group)
        if row["Status"] != "Active" or row.get("AdGroupType") == "SearchDynamic":
            raise ValueError("Select an active Microsoft Search ad group that accepts responsive search ads.")

    def prepare(self, settings, post, assets, fields, url, name, stage):
        def links(values):
            return [{"Asset": {"Type": "TextAsset", "Text": value}} for value in values]

        return {
            "Type": "ResponsiveSearch",
            "Status": "Active",
            "FinalUrls": [url],
            "Headlines": links(fields["Headlines"]),
            "Descriptions": links(fields["Descriptions"]),
        }

    def create(self, payload):
        ids = self.call("Ads", AdGroupId=int(self.group), Ads=[payload])["AdIds"]
        return identifier(one(ids), r"[0-9]+")

    def confirm(self, key, name):
        row = one(
            self.call(
                "Ads/QueryByIds", AdGroupId=int(self.group), AdIds=[int(key)], AdTypes=["ResponsiveSearch"]
            )["Ads"]
        )
        match_id(row["Id"], key)
        editorial = row.get("EditorialStatus", "")
        accepted = row["Status"] == "Active" or (row["Status"] == "Inactive" and editorial == "Inactive")
        detail = "Pending editorial review" if editorial == "Inactive" else editorial or row["Status"]
        return accepted and editorial != "Disapproved", detail


class ChatGPTPlacement(Placement):
    def find(self, path, key, **params):
        params["limit"] = 100
        seen = set()
        while True:
            page = self.api.request("GET", self.api.base + path, params=params)
            for item in page["data"]:
                if item["id"] == key:
                    return item
            cursor = page.get("last_id")
            if not page.get("has_more") or not cursor or cursor in seen:
                raise ValueError(
                    "The ChatGPT advertiser could not confirm this object under the selected parent."
                )
            seen.add(cursor)
            params["after"] = cursor

    def target(self):
        row = self.find("/ad_groups", self.group, campaign_id=self.line.report_id)
        if row["status"] != "active" or row.get("product_feed_id"):
            raise ValueError("Choose an active ChatGPT ad group for standard chat cards.")

    def prepare(self, settings, post, assets, fields, url, name, stage):
        def upload(asset, claim):
            data = media_bytes(settings, asset)
            claim()
            response = self.api.request(
                "POST",
                self.api.base + "/upload",
                files={"file": (asset.original_name, data, asset.media["mime"])},
            )
            return identifier(response["file_id"])

        files = [stage("image_" + asset.id, lambda claim, a=asset: upload(a, claim)) for asset in assets]
        card = {
            "title": fields["Title"][0],
            "body": fields["Description"][0],
            "type": "chat_card",
            "target_url": url,
        }
        card.update({"file_id": files[0]} if len(files) == 1 else {"file_ids": files})
        return {"name": name, "ad_group_id": self.group, "status": "active", "creative": card}

    def create(self, payload):
        return identifier(self.api.request("POST", self.api.base + "/ads", json=payload)["id"])

    def pause(self, payload):
        payload["status"] = "paused"

    def start(self, key):
        self.api.request("POST", self.api.base + "/ads/" + identifier(key) + "/activate")

    def confirm(self, key, name, *, paused=False):
        row = self.find("/ads", key, ad_group_id=self.group, name=name)
        review = row.get("review_status", "")
        wanted = "paused" if paused else "active"
        return row["status"] == wanted and review not in {"rejected", "disapproved"}, review or row["status"]


class RedditPlacement(Placement):
    def target(self):
        group = self.api.group()
        match_id(group["id"], self.group)
        campaign = self.api.parent_campaign(group)
        if campaign.get("is_max"):
            raise RedditDestinationError(
                "This ad group belongs to a Reddit Max campaign. Max uses a shared creative template. "
                "Choose a Standard campaign ad group for individual Studio ads."
            )
        if campaign.get("use_catalog"):
            raise RedditDestinationError(
                "This Reddit campaign uses a product catalog. Choose a Standard campaign for promoted posts."
            )
        if campaign["configured_status"] != "ACTIVE" or group["configured_status"] != "ACTIVE":
            raise RedditDestinationError("Activate the Reddit campaign and ad group before launching this ad.")
        daily, level = self.api.daily_spend(group, campaign)
        if daily != self.line.daily_cents:
            raise RedditDestinationError(
                f"The Reddit {level} budget is ${daily / 100:.2f}/day. "
                f"The Studio advertising line has ${self.line.daily_cents / 100:.2f}/day. "
                "Reconcile these amounts before launching."
            )
        return self.api.posting_profile_id(self.options["profile_id"])

    def thumbnail(self, settings, asset, data):
        from social.studio.editing.footage_render import video_frames

        frame = one(video_frames(data, [0]))
        buffer = io.BytesIO()
        frame.convert("RGB").save(buffer, "JPEG", quality=90)
        thumb = buffer.getvalue()
        key = hashlib.sha256(thumb).hexdigest() + ".jpg"
        existing = self.db.scalar(
            select(Asset)
            .where(
                Asset.storage_key == key,
                Asset.removed_at.is_(None),
                Asset.tags["rendition"]["original_asset_id"].as_string() == asset.id,
            )
            .limit(1)
        )
        if existing:
            return existing
        return ingest(
            self.db,
            settings,
            thumb,
            "reddit-video-thumbnail.jpg",
            source=asset.source,
            generator=asset.generator,
            prompt=asset.prompt,
            rights=asset.rights,
            owner=asset.owner,
            rights_expire_at=asset.rights_expire_at,
            demo_only=asset.demo_only,
            customer_permission=asset.customer_permission,
            permission_reference=asset.permission_reference,
            tags=asset.tags
            | {
                "source_asset_ids": [asset.id],
                "rendition": {"original_asset_id": asset.id, "purpose": "reddit_thumbnail"},
            },
        )

    def prepare(self, settings, post, assets, fields, url, name, stage):
        asset = one(assets)

        def start(claim):
            data = media_bytes(settings, asset)
            store = storage(settings)
            try:
                media = {"media": {"type": "URL", "url": public_url(store.url(asset.storage_key))}}
                video = asset.media["mime"].startswith("video/")
                content = {
                    "type": "VIDEO" if video else "IMAGE",
                    "headline": fields["Headline"][0],
                    "destination": {"type": "URL", "url": url, "call_to_action": "Learn More"},
                    "video" if video else "image": media,
                }
                if video:
                    thumb = self.thumbnail(settings, asset, data)
                    content["thumbnail"] = {
                        "media": {"type": "URL", "url": public_url(store.url(thumb.storage_key))}
                    }
                path = "/profiles/" + self.options["profile_id"] + "/structured_posts/jobs"
                claim()
                job = self.api.request("POST", self.api.base + path, json={"data": {"creative": content}})[
                    "data"
                ]
                return identifier(job["id"])
            finally:
                if hasattr(store, "client"):
                    store.client.close()

        key = stage("reddit_post_job", start)
        job = self.api.request("GET", self.api.base + "/structured_posts/jobs/" + key)["data"]
        match_id(job["id"], key)
        if job["status"] in {"PROCESSING", "QUEUED"}:
            raise MediaProcessing("Reddit is preparing the promoted post.")
        if job["status"] in {"CLIENT_ERROR", "SERVER_ERROR"}:
            raise RedditPostFailed(key, job["status"], reddit_message(job.get("error_message")))
        if job["status"] != "SUCCESS":
            raise ValueError(f"Reddit returned an unknown post preparation status for job {key}.")
        return {
            "data": {
                "name": name,
                "ad_group_id": self.group,
                "post_id": identifier(job["post_id"], r"t3_[a-zA-Z0-9]+"),
                "configured_status": "ACTIVE",
                "click_url": url,
            }
        }

    def create(self, payload):
        ad = self.api.request(
            "POST", self.api.base + "/ad_accounts/" + self.line.account + "/ads", json=payload
        )["data"]
        return identifier(ad["id"])

    def pause(self, payload):
        payload["data"]["configured_status"] = "PAUSED"

    def start(self, key):
        self.api.request("PATCH", self.api.base + "/ads/" + identifier(key),
                         json={"data": {"configured_status": "ACTIVE"}})

    def confirm(self, key, name, *, paused=False):
        ad = self.api.request("GET", self.api.base + "/ads/" + identifier(key))["data"]
        match_id(ad["id"], key)
        match_id(ad["ad_account_id"], self.line.account)
        match_id(ad["ad_group_id"], self.group)
        state = ad.get("effective_status") or ad["configured_status"]
        if paused:
            return ad["configured_status"] == "PAUSED" and "REJECT" not in state, state
        return ad["configured_status"] == "ACTIVE" and state in {
            "ACTIVE",
            "PENDING_APPROVAL",
            "PROCESSING",
        }, state


def placement(db, api, options):
    cls = {
        "google": GooglePlacement,
        "youtube": GooglePlacement,
        "microsoft": MicrosoftPlacement,
        "reddit": RedditPlacement,
        "chatgpt": ChatGPTPlacement,
    }[api.line.platform]
    return cls(db, api, options)
