"""Instagram and Facebook publishing adapters."""

import re

from ..security import public_url
from .base import BaseAdapter, Deferred, PublishError, PublishResult


class Instagram(BaseAdapter):
    platform = "instagram"

    def delivery_result(self, body, headers):
        permalink = self.checkpoint("permalink")
        return PublishResult(body["id"], permalink[0].get("permalink", "") if permalink else "", "published")

    @property
    def base(self):
        return f"https://graph.facebook.com/{self.s.meta_api_version}"

    def validate_credentials(self):
        return self.direct("GET", f"{self.base}/{self.account.external_id}", params={"fields": "id,username"})

    def get_status(self, remote_id):
        return self.direct("GET", f"{self.base}/{remote_id}", params={"fields": "id,permalink"})

    def quota_headers(self):
        # This read endpoint requires the user token that granted Page access.
        # Container creation/publication still use the derived Page token.
        token = self.credentials.get("system_token")
        return {"Authorization": "Bearer " + token} if token else self.headers()

    def limit(self):
        return self.direct(
            "GET",
            f"{self.base}/{self.account.external_id}/content_publishing_limit",
            params={"fields": "config,quota_usage"},
            headers=self.quota_headers(),
        )

    def _publish(self):
        target = self.account.external_id or "DRY_IG_USER"
        limits, _ = self.request(
            "limit",
            "GET",
            f"{self.base}/{target}/content_publishing_limit",
            params={"fields": "config,quota_usage"},
            headers=self.quota_headers(),
            fake={"data": [{"quota_usage": 0, "config": {"quota_total": 50}}]},
            volatile=True,
        )
        item = limits["data"][0]
        if item["quota_usage"] >= min(item.get("config", {}).get("quota_total", 50), 50) - 1:
            raise PublishError("transient", "Instagram publishing quota reached", 3600)
        assets = self.assets()
        containers = []
        for i, asset in enumerate(assets):
            url = self.store.url(asset.storage_key)
            if not self.dry:
                public_url(url)
                if not url.startswith(self.s.media_base_url.rstrip("/") + "/"):
                    raise PublishError("validation", "Instagram media outside MEDIA_BASE_URL")
            video = asset.media["mime"].startswith("video/")
            payload = {"video_url" if video else "image_url": url}
            if video:
                payload["media_type"] = "REELS"
            if len(assets) > 1:
                payload["is_carousel_item"] = True
            else:
                payload.update(caption=self.post.caption, is_ai_generated=self.post.ai_disclosure)
            result, _ = self.request(
                f"container-{i}",
                "POST",
                f"{self.base}/{target}/media",
                json=payload,
                fake={"id": f"dry-container-{self.post.id}-{i}"},
            )
            containers.append(result["id"])
            status, _ = self.request(
                f"container-status-{i}",
                "GET",
                f"{self.base}/{result['id']}",
                params={"fields": "status_code"},
                fake={"status_code": "FINISHED"},
                volatile=True,
            )
            if status["status_code"] in {"ERROR", "EXPIRED"}:
                raise PublishError("validation", "Instagram media container failed or expired")
            if status["status_code"] != "FINISHED":
                raise Deferred(f"container-status-{i}")
        container = containers[0]
        if len(containers) > 1:
            result, _ = self.request(
                "carousel",
                "POST",
                f"{self.base}/{target}/media",
                json={
                    "media_type": "CAROUSEL",
                    "children": ",".join(containers),
                    "caption": self.post.caption,
                    "is_ai_generated": self.post.ai_disclosure,
                },
                fake={"id": f"dry-carousel-{self.post.id}"},
            )
            container = result["id"]
            status, _ = self.request(
                "carousel-status",
                "GET",
                f"{self.base}/{container}",
                params={"fields": "status_code"},
                fake={"status_code": "FINISHED"},
                volatile=True,
            )
            if status["status_code"] in {"ERROR", "EXPIRED"}:
                raise PublishError("validation", "Instagram carousel failed")
            if status["status_code"] != "FINISHED":
                raise Deferred("carousel-status")
        result, _ = self.request(
            "publish",
            "POST",
            f"{self.base}/{target}/media_publish",
            json={"creation_id": container},
            fake={"id": f"dry-instagram-{self.post.id}"},
            irreversible=True,
        )
        remote = result["id"]
        result, _ = self.request(
            "permalink",
            "GET",
            f"{self.base}/{remote}",
            params={"fields": "permalink"},
            fake={"permalink": ""},
        )
        return PublishResult(remote, result.get("permalink", ""), "published")


class Facebook(BaseAdapter):
    platform = "facebook"

    def delivery_result(self, body, headers):
        started = self.checkpoint("reel-start")
        if started:
            return self.reel_result(started[0], body)
        remote = body.get("post_id", body["id"])
        return PublishResult(remote, "" if self.dry else f"https://www.facebook.com/{remote}", "published")

    def reel_result(self, started, body):
        # The finish call returns only {"success": true}; the reel is identified by its video ID.
        if body.get("success") is not True:
            raise PublishError(
                "ambiguous", "Facebook did not confirm the reel was published; check the Page before retrying"
            )
        video_id = started["video_id"]
        return PublishResult(
            video_id, "" if self.dry else f"https://www.facebook.com/reel/{video_id}", "published"
        )

    @property
    def base(self):
        return f"https://graph.facebook.com/{self.s.meta_api_version}"

    def validate_credentials(self):
        return self.direct("GET", f"{self.base}/me", params={"fields": "id,name"})

    def get_status(self, remote_id):
        return self.direct("GET", f"{self.base}/{remote_id}", params={"fields": "id,permalink_url"})

    def _publish(self):
        target = self.account.external_id or "DRY_PAGE"
        asset = self.assets()[0]
        if asset.media["mime"].startswith("video/"):
            return self._publish_reel(target, asset)
        else:
            url = self.store.url(asset.storage_key)
            if not self.dry:
                public_url(url)
            result, _ = self.request(
                "publish",
                "POST",
                f"{self.base}/{target}/photos",
                json={"url": url, "message": self.post.caption, "published": True},
                fake={"id": "dry-photo", "post_id": f"dry-facebook-{self.post.id}"},
                irreversible=True,
            )
        remote = result.get("post_id", result["id"])
        return PublishResult(remote, "" if self.dry else f"https://www.facebook.com/{remote}", "published")

    def _publish_reel(self, target, asset):
        """Reels API: start, upload bytes, confirm the upload, then publish with the AI label.

        The Page token authorizes every step. The bytes go to rupload.facebook.com, which Meta
        documents for Reels; is_ai_generated is set on the final (finish) call.
        """
        dry_id = f"dry-reel-{self.post.id}"
        started, _ = self.request(
            "reel-start",
            "POST",
            f"{self.base}/{target}/video_reels",
            json={"upload_phase": "start"},
            fake={"video_id": dry_id, "upload_url": f"https://rupload.facebook.com/video-upload/{dry_id}"},
        )
        video_id = str(started.get("video_id", ""))
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", video_id):
            raise PublishError("validation", "Facebook did not return a reel video ID")
        data = self.store.read(asset.storage_key)
        self.request(
            "reel-upload",
            "POST",
            started.get("upload_url") or f"https://rupload.facebook.com/video-upload/{video_id}",
            headers={
                "Authorization": "OAuth " + self.credentials.get("access_token", "DRY_RUN"),
                "offset": "0",
                "file_size": str(len(data)),
                "Content-Type": "application/octet-stream",
            },
            content=data,
            fake={"success": True},
        )
        status, _ = self.request(
            "reel-status",
            "GET",
            f"{self.base}/{video_id}",
            params={"fields": "status"},
            fake={"status": {"video_status": "upload_complete", "uploading_phase": {"status": "complete"}}},
            volatile=True,
        )
        status = status.get("status", {})
        phases = [status.get(p, {}).get("status") for p in ("uploading_phase", "processing_phase")]
        if status.get("video_status") in {"error", "expired", "upload_failed"} or "error" in phases:
            raise PublishError(
                "validation",
                "Facebook could not accept the reel video. Check its resolution (at least 540x960), "
                "duration (3-90 seconds), frame rate (24-60 fps) and format.",
            )
        if phases[0] != "complete":
            raise Deferred("reel-status")
        result, _ = self.request(
            "publish",
            "POST",
            f"{self.base}/{target}/video_reels",
            data={
                "video_id": video_id,
                "upload_phase": "finish",
                "video_state": "PUBLISHED",
                "description": self.post.caption,
                "is_ai_generated": "true" if self.post.ai_disclosure else "false",
            },
            fake={"success": True},
            irreversible=True,
        )
        return self.reel_result(started, result)
