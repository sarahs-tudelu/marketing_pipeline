"""YouTube channel publishing adapter."""

import re

from .base import BaseAdapter, Deferred, PublishError, PublishResult


class YouTube(BaseAdapter):
    """One public video on the connected channel, sent through YouTube's resumable upload.

    The caption's first paragraph is the video's title and the rest its description. YouTube shows a
    vertical or square video of up to three minutes as a Short. Generated media is declared with the
    video's own altered-content setting."""

    platform = "youtube"
    base = "https://www.googleapis.com/youtube/v3"
    upload = "https://www.googleapis.com/upload/youtube/v3/videos"
    VIDEO_ID = r"[A-Za-z0-9_-]{6,20}"

    def video_id(self, body):
        remote = str(body.get("id", ""))
        if not (re.fullmatch(self.VIDEO_ID, remote) or (self.dry and remote.startswith("dry-"))):
            raise PublishError(
                "ambiguous", "YouTube did not return a video ID; check the channel before retrying"
            )
        return remote

    def delivery_result(self, body, headers):
        remote = self.video_id(body)
        return PublishResult(remote, "" if self.dry else f"https://www.youtube.com/watch?v={remote}", "published")

    def validate_credentials(self):
        return self.direct("GET", f"{self.base}/channels", params={"part": "id", "mine": "true"})

    def get_status(self, remote_id):
        return self.direct("GET", f"{self.base}/videos", params={"part": "status", "id": remote_id})

    def recover_delivery(self):
        """An uploaded video is delivered once YouTube has processed it; the upload is never sent twice."""
        saved = self.checkpoint("publish")
        return self._processed(*saved) if saved else None

    def _publish(self):
        from ..facts import title_and_body

        asset = self.assets()[0]
        data = self.store.read(asset.storage_key)
        title, description = title_and_body(self.post.caption)
        snippet = {"title": title, "description": description}
        if self.s.youtube_category_id:
            snippet["categoryId"] = self.s.youtube_category_id
        session, _ = self.request(
            "upload-session",
            "POST",
            self.upload,
            params={"uploadType": "resumable", "part": "snippet,status"},
            json={
                "snippet": snippet,
                "status": {
                    "privacyStatus": "public",
                    "selfDeclaredMadeForKids": False,
                    # YouTube's own label for realistic altered or synthetic content.
                    "containsSyntheticMedia": bool(self.post.ai_disclosure),
                },
            },
            headers={"X-Upload-Content-Length": str(len(data)), "X-Upload-Content-Type": "video/mp4"},
            fake={"session": self.upload + "?uploadType=resumable&upload_id=dry-run"},
            # The session address arrives in the Location header and lets its holder upload to the channel.
            capture=lambda response: {"session": response.headers.get("location", "")},
        )
        address = str(session.get("session", ""))
        if not address.startswith(self.upload + "?") or "upload_id=" not in address:
            raise PublishError("validation", "YouTube did not return an upload address for the video")
        result, headers = self.request(
            "publish",
            "PUT",
            address,
            content=data,
            headers={"Content-Type": "video/mp4"},
            fake={"id": f"dry-youtube-{self.post.id}", "status": {"uploadStatus": "uploaded"}},
            irreversible=True,
        )
        return self._processed(result, headers)

    def _processed(self, body, headers):
        remote = self.video_id(body)
        found, _ = self.request(
            "processing",
            "GET",
            f"{self.base}/videos",
            params={"part": "status", "id": remote},
            volatile=True,
            fake={"items": [{"id": remote, "status": {"uploadStatus": "processed", "privacyStatus": "public"}}]},
        )
        items = found.get("items") or []
        status = (items[0].get("status") or {}) if items else {"uploadStatus": "deleted"}
        state = status.get("uploadStatus")
        if state in {"failed", "rejected", "deleted"}:
            reason = str(status.get("failureReason") or status.get("rejectionReason") or "")
            detail = f" ({reason})" if re.fullmatch(r"[A-Za-z]{1,40}", reason) else ""
            if reason == "duplicate":
                detail = " (duplicate: this file is already on the channel)"
            raise PublishError(
                "validation",
                {"failed": "YouTube could not process the video", "rejected": "YouTube rejected the video",
                 "deleted": "The video is no longer on YouTube"}[state] + detail,
            )
        if state != "processed":
            raise Deferred("processing", 30)
        return self.delivery_result(body, headers)
