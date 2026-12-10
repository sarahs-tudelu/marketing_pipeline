"""X publishing adapter."""

from .base import BaseAdapter, Deferred, PublishError, PublishResult


class X(BaseAdapter):
    platform = "x"

    def delivery_result(self, body, headers):
        remote = body["data"]["id"]
        return PublishResult(remote, "" if self.dry else f"https://x.com/i/status/{remote}", "published")

    @property
    def base(self):
        return f"https://api.x.com/{self.s.x_api_version}"

    def validate_credentials(self):
        return self.direct("GET", f"{self.base}/users/me")

    def get_status(self, remote_id):
        return self.direct("GET", f"{self.base}/tweets/{remote_id}")

    def _publish(self):
        ids = []
        for i, asset in enumerate(self.assets()):
            data = self.store.read(asset.storage_key)
            result, _ = self.request(
                f"media-init-{i}",
                "POST",
                f"{self.base}/media/upload/initialize",
                json={
                    "media_type": asset.media["mime"],
                    "total_bytes": len(data),
                    "media_category": "tweet_video"
                    if asset.media["mime"].startswith("video/")
                    else "tweet_image",
                },
                fake={"data": {"id": f"dry-media-{i}"}},
            )
            media_id = result["data"]["id"]
            for segment, offset in enumerate(range(0, len(data), 4 * 1024 * 1024)):
                self.request(
                    f"media-append-{i}-{segment}",
                    "POST",
                    f"{self.base}/media/upload/{media_id}/append",
                    data={"segment_index": str(segment)},
                    files={
                        "media": (
                            asset.original_name,
                            data[offset : offset + 4 * 1024 * 1024],
                            asset.media["mime"],
                        )
                    },
                )
            result, _ = self.request(
                f"media-finalize-{i}",
                "POST",
                f"{self.base}/media/upload/{media_id}/finalize",
                fake={"data": {"id": media_id}},
            )
            if result.get("data", {}).get("processing_info"):
                status, _ = self.request(
                    f"media-status-{i}",
                    "GET",
                    f"{self.base}/media/upload",
                    params={"command": "STATUS", "media_id": media_id},
                    volatile=True,
                    fake={"data": {"processing_info": {"state": "succeeded"}}},
                )
                info = status["data"]["processing_info"]
                if info["state"] == "failed":
                    raise PublishError("validation", "X media processing failed")
                if info["state"] != "succeeded":
                    raise Deferred(f"media-status-{i}", max(15, info.get("check_after_secs", 15)))
            ids.append(media_id)
        result, _ = self.request(
            "publish",
            "POST",
            f"{self.base}/tweets",
            json={
                "text": self.post.caption,
                "media": {"media_ids": ids},
                "made_with_ai": self.post.ai_disclosure,
            },
            fake={"data": {"id": f"dry-x-{self.post.id}"}},
            irreversible=True,
        )
        remote = result["data"]["id"]
        return PublishResult(remote, "" if self.dry else f"https://x.com/i/status/{remote}", "published")
