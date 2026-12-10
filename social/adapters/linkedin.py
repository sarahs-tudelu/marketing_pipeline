"""LinkedIn publishing adapter."""

from urllib.parse import quote

from .base import BaseAdapter, Deferred, PublishError, PublishResult


class LinkedIn(BaseAdapter):
    platform = "linkedin"
    base = "https://api.linkedin.com/rest"

    def delivery_result(self, body, headers):
        remote = headers.get("x-restli-id")
        if not remote:
            raise PublishError("ambiguous", "LinkedIn publish response missing post ID")
        return PublishResult(
            remote, "" if self.dry else "https://www.linkedin.com/feed/update/" + remote, "published"
        )

    def headers(self):
        return super().headers() | {
            "LinkedIn-Version": self.s.linkedin_api_version,
            "X-Restli-Protocol-Version": "2.0.0",
        }

    @property
    def owner(self):
        return "urn:li:organization:" + (self.s.linkedin_organization_id or "DRY_ORG")

    def validate_credentials(self):
        return self.direct(
            "GET",
            f"{self.base}/organizationAcls",
            params={"q": "roleAssignee", "role": "ADMINISTRATOR", "state": "APPROVED"},
        )

    def get_status(self, remote_id):
        return self.direct("GET", f"{self.base}/posts/{quote(remote_id, safe='')}")

    def _publish(self):
        urns = []
        for i, asset in enumerate(self.assets()):
            data = self.store.read(asset.storage_key)
            video = asset.media["mime"].startswith("video/")
            kind = "videos" if video else "images"
            payload = {"initializeUploadRequest": {"owner": self.owner}}
            if video:
                payload["initializeUploadRequest"].update(
                    fileSizeBytes=len(data), uploadCaptions=False, uploadThumbnail=False
                )
                fake = {
                    "value": {
                        "video": f"urn:li:video:dry{i}",
                        "uploadToken": "",
                        "uploadInstructions": [
                            {
                                "uploadUrl": "https://www.linkedin.com/dms-uploads/dry",
                                "firstByte": 0,
                                "lastByte": len(data) - 1,
                            }
                        ],
                    }
                }
            else:
                fake = {
                    "value": {
                        "image": f"urn:li:image:dry{i}",
                        "uploadUrl": "https://www.linkedin.com/dms-uploads/dry",
                    }
                }
            result, _ = self.request(
                f"media-init-{i}",
                "POST",
                f"{self.base}/{kind}",
                params={"action": "initializeUpload"},
                json=payload,
                fake=fake,
            )
            value = result["value"]
            urn = value["video" if video else "image"]
            if video:
                part_ids = []
                for j, instruction in enumerate(value["uploadInstructions"]):
                    first, last = instruction["firstByte"], instruction["lastByte"]
                    _, headers = self.request(
                        f"media-upload-{i}-{j}",
                        "PUT",
                        instruction["uploadUrl"],
                        content=data[first : last + 1],
                        headers={"Content-Type": "application/octet-stream"},
                        authorized=False,
                        fake_headers={"etag": f"dry-part-{j}"},
                    )
                    part_ids.append(headers["etag"])
                self.request(
                    f"media-finalize-{i}",
                    "POST",
                    f"{self.base}/videos",
                    params={"action": "finalizeUpload"},
                    json={
                        "finalizeUploadRequest": {
                            "video": urn,
                            "uploadToken": value["uploadToken"],
                            "uploadedPartIds": part_ids,
                        }
                    },
                )
            else:
                self.request(
                    f"media-upload-{i}",
                    "PUT",
                    value["uploadUrl"],
                    content=data,
                    headers={"Content-Type": asset.media["mime"]},
                    authorized=True,
                )
            status, _ = self.request(
                f"media-status-{i}",
                "GET",
                f"{self.base}/{kind}/{quote(urn, safe='')}",
                fake={"status": "AVAILABLE"},
                volatile=True,
            )
            if status["status"] == "PROCESSING_FAILED":
                raise PublishError("validation", "LinkedIn media processing failed")
            if status["status"] != "AVAILABLE":
                raise Deferred(f"media-status-{i}")
            urns.append(urn)
        content = (
            {"media": {"id": urns[0]}}
            if len(urns) == 1
            else {"multiImage": {"images": [{"id": u} for u in urns]}}
        )
        _, headers = self.request(
            "publish",
            "POST",
            f"{self.base}/posts",
            json={
                "author": self.owner,
                "commentary": self.post.caption,
                "visibility": "PUBLIC",
                "distribution": {
                    "feedDistribution": "MAIN_FEED",
                    "targetEntities": [],
                    "thirdPartyDistributionChannels": [],
                },
                "content": content,
                "lifecycleState": "PUBLISHED",
                "isReshareDisabledByAuthor": False,
            },
            fake_headers={"x-restli-id": "urn:li:share:dry-" + self.post.id},
            irreversible=True,
        )
        remote = headers.get("x-restli-id")
        if not remote:
            raise PublishError("ambiguous", "LinkedIn publish response missing post ID")
        return PublishResult(
            remote, "" if self.dry else "https://www.linkedin.com/feed/update/" + remote, "published"
        )
