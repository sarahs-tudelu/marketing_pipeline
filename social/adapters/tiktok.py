"""TikTok publishing adapter."""

from ..security import public_url
from .base import BaseAdapter, Deferred, PublishError, PublishResult


class TikTok(BaseAdapter):
    platform = "tiktok"

    def delivery_result(self, body, headers):
        return PublishResult(body["data"]["publish_id"], "", "awaiting_manual")

    @property
    def base(self):
        return f"https://open.tiktokapis.com/{self.s.tiktok_api_version}"

    def validate_credentials(self):
        return self.direct("GET", f"{self.base}/user/info/", params={"fields": "open_id,display_name"})

    def get_status(self, remote_id):
        return self.direct("POST", f"{self.base}/post/publish/status/fetch/", json={"publish_id": remote_id})

    def _publish(self):
        asset = self.assets()[0]
        data = self.store.read(asset.storage_key)
        if self.s.tiktok_transfer == "url":
            url = self.store.url(asset.storage_key)
            if not self.dry:
                public_url(url)
                if not url.startswith(self.s.tiktok_verified_url_prefix.rstrip("/") + "/"):
                    raise PublishError("validation", "TikTok URL must be under verified prefix")
            source = {"source": "PULL_FROM_URL", "video_url": url}
        else:
            # TikTok allows a single chunk below 5 MB; otherwise >=5 MB chunks,
            # with any remainder merged into the final chunk (maximum 128 MB).
            chunk_size = min(len(data), 10_000_000)
            count = max(1, len(data) // chunk_size)
            source = {
                "source": "FILE_UPLOAD",
                "video_size": len(data),
                "chunk_size": chunk_size,
                "total_chunk_count": count,
            }
        result, _ = self.request(
            "inbox-init",
            "POST",
            f"{self.base}/post/publish/inbox/video/init/",
            json={"source_info": source},
            fake={
                "data": {
                    "publish_id": f"dry-tiktok-{self.post.id}",
                    "upload_url": "https://open-upload.tiktokapis.com/video/dry",
                },
                "error": {"code": "ok"},
            },
            irreversible=True,
        )
        info = result["data"]
        if source["source"] == "FILE_UPLOAD":
            for i in range(count):
                first = i * chunk_size
                last = len(data) - 1 if i == count - 1 else first + chunk_size - 1
                self.request(
                    f"inbox-upload-{i}",
                    "PUT",
                    info["upload_url"],
                    content=data[first : last + 1],
                    authorized=False,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(last - first + 1),
                        "Content-Range": f"bytes {first}-{last}/{len(data)}",
                    },
                )
        status, _ = self.request(
            "inbox-status",
            "POST",
            f"{self.base}/post/publish/status/fetch/",
            json={"publish_id": info["publish_id"]},
            volatile=True,
            fake={"data": {"status": "SEND_TO_USER_INBOX"}, "error": {"code": "ok"}},
        )
        if status["data"]["status"] == "FAILED":
            raise PublishError("policy", "TikTok inbox delivery failed; inspect status in platform")
        if status["data"]["status"] not in {"SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"}:
            raise Deferred("inbox-status", 30)
        return PublishResult(info["publish_id"], "", "awaiting_manual")
