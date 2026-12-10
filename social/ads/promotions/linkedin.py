"""LinkedIn Advertising authorization, placement checks, ad media and creative lookup."""

from datetime import timedelta
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import select

from social.connections import LINKEDIN_SPONSORED_SCOPE
from social.db import now
from social.models import Account
from social.security import Vault
from social.storage import storage

from ..authorization import access_token, refresh, save_authorization
from ..data import audit
from ..models import AdAuthorization, AdMedia

PLATFORM = "linkedin_ads"
PREPARING = timedelta(hours=1)  # How long LinkedIn may take over a file before Studio sends it again

__all__ = ["access_token", "refresh", "save_authorization"]


class LinkedInPlacementError(ValueError):
    """The operator can correct a destination, grant or rejected creative."""


class MediaProcessing(LinkedInPlacementError):
    """LinkedIn has the file and is still preparing it. Looking again costs nothing."""


def held_media(db, line, asset):
    """The URN of LinkedIn's copy of this exact file for the line's ad account, once it is ready to show."""
    return db.scalar(select(AdMedia.remote_id).where(
        AdMedia.network == "linkedin", AdMedia.account == line.account, AdMedia.asset_id == asset.id,
        AdMedia.checksum == asset.checksum, AdMedia.ready.is_(True)).order_by(AdMedia.created_at).limit(1)) or ""


def upload(api, owner, data, mime):
    """Send one image or video to LinkedIn as the Page's media, the way a Page post does. Returns its URN."""
    video = mime.startswith("video/")
    ask = {"owner": owner} | (
        {"fileSizeBytes": len(data), "uploadCaptions": False, "uploadThumbnail": False} if video else {})
    value = api.request("POST", f"/{'videos' if video else 'images'}?action=initializeUpload",
                        body={"initializeUploadRequest": ask}).get("value") or {}
    urn = str(value.get("video" if video else "image") or "")
    steps = value.get("uploadInstructions") if video else [{"uploadUrl": value.get("uploadUrl")}]
    if not urn.startswith("urn:li:") or not steps or not all(isinstance(s, dict) and s.get("uploadUrl") for s in steps):
        raise ValueError("LinkedIn didn't say where to send the ad's media.")

    def put(url, content, headers):
        target = urlsplit(url)
        host = target.hostname or ""
        own = target.scheme == "https" and any(host == h or host.endswith("." + h) for h in ("linkedin.com", "licdn.com"))
        # The sign-in goes only to LinkedIn's own upload address. Video parts carry none.
        if not own or ("Authorization" in headers and not (host == "www.linkedin.com"
                                                           and target.path.startswith("/dms-uploads/"))):
            raise ValueError("LinkedIn returned an upload address outside its own hosts.")
        try:
            response = api.client.put(url, content=content, headers=headers, follow_redirects=False)
        except httpx.HTTPError:
            raise ValueError("linkedin ads connection failed.") from None
        if not response.is_success:
            raise ValueError(f"LinkedIn didn't accept the ad's media (HTTP {response.status_code}).")
        return response

    if not video:
        put(value["uploadUrl"], data, api.headers | {"Content-Type": mime})
        return urn
    parts = [put(step["uploadUrl"], data[int(step.get("firstByte", 0)):int(step.get("lastByte", len(data) - 1)) + 1],
                 {"Content-Type": "application/octet-stream"}).headers.get("etag") for step in steps]
    if not all(parts):
        raise ValueError("LinkedIn didn't confirm every part of the ad's video.")
    api.request("POST", "/videos?action=finalizeUpload", body={"finalizeUploadRequest": {
        "video": urn, "uploadToken": value.get("uploadToken", ""), "uploadedPartIds": parts}})
    return urn


def link_media(db, settings, api, line, asset, actor):
    """Make sure LinkedIn holds this exact image or video, and return its URN.

    Runs before delivery takes the shared ad lock, because sending a file can take a while and changes
    no ad. The file is sent once for an ad account: what LinkedIn answered is kept before LinkedIn says
    the file is ready, and a file still being prepared is only looked at again.
    """
    if urn := held_media(db, line, asset):
        return urn
    what = "video" if asset.media["mime"].startswith("video/") else "image"
    sent = db.scalar(select(AdMedia).where(
        AdMedia.network == "linkedin", AdMedia.account == line.account, AdMedia.asset_id == asset.id,
        AdMedia.checksum == asset.checksum).order_by(AdMedia.created_at.desc()).limit(1))
    if sent is None:
        page = db.get(Account, "linkedin")
        org = (page.external_id if page else "") or settings.linkedin_organization_id
        if not org:
            raise LinkedInPlacementError("Connect the LinkedIn Page before placing LinkedIn ads.")
        data = storage(settings).read(asset.storage_key)
        db.commit()  # Nothing is held while the file travels.
        try:
            urn = upload(api, org if org.startswith("urn:li:organization:") else "urn:li:organization:" + org,
                         data, asset.media["mime"])
        except ValueError as exc:
            # LinkedIn lets a Page's admins and sponsored-content posters add media to it.
            if "HTTP 403" in str(exc) or "HTTP 401" in str(exc):
                raise LinkedInPlacementError(
                    f"LinkedIn refused the ad's {what} upload. The member who authorized LinkedIn Advertising must "
                    "be a Page admin or Direct Sponsored Content Poster, and sponsored posts must be authorized."
                ) from None
            raise
        sent = AdMedia(network="linkedin", account=line.account, asset_id=asset.id, checksum=asset.checksum,
                       remote_id=urn)
        db.add(sent)
        audit(db, actor, "ad_media_sent", asset.id, {"platform": "linkedin", "account": line.account, "media": urn})
        db.commit()
    urn = sent.remote_id
    status = api.request("GET", f"/{'videos' if what == 'video' else 'images'}/" + quote(urn, safe="")).get("status")
    if status == "PROCESSING_FAILED":
        db.delete(sent)
        db.commit()
        raise LinkedInPlacementError(
            f"LinkedIn couldn't process this ad's {what}. "
            + ("It takes MP4 video of 3 seconds to 30 minutes, up to 500 MB." if what == "video"
               else "It takes JPG, PNG and GIF images.")
            + " Replace the media, or place the ad again to send the file once more.")
    if status != "AVAILABLE" and now() - sent.created_at > PREPARING:
        db.delete(sent)
        db.commit()
        raise LinkedInPlacementError(
            f"LinkedIn didn't finish preparing this ad's {what}. Place the ad again to send the file once more.")
    if status != "AVAILABLE":
        raise MediaProcessing(f"LinkedIn is still preparing this ad's {what}. Place the ad again in a few minutes.")
    sent.ready = True
    db.commit()
    return urn


def check_format(line, ad_format, media_types):
    video = len(media_types) == 1 and media_types[0].startswith("video/")
    if ad_format == "SINGLE_VIDEO" and not video:
        raise LinkedInPlacementError(
            f"LinkedIn ad set {line.budget_id} accepts one video. For a JPEG, choose a Single image ad set."
        )
    if ad_format in {"STANDARD_UPDATE", "SINGLE_IMAGE"} and video:
        raise LinkedInPlacementError(f"LinkedIn ad set {line.budget_id} uses Single image. Choose a Video ad set for this video.")


def check_sponsored_scope(db, settings):
    if settings.ads_linkedin_token.get_secret_value():
        return
    grant = db.get(AdAuthorization, PLATFORM)
    scopes = Vault(settings).decrypt(grant.credentials).get("scope") if grant and grant.credentials else None
    if scopes and LINKEDIN_SPONSORED_SCOPE not in scopes.replace(",", " ").split():
        raise LinkedInPlacementError(
            "Paid LinkedIn captions need w_organization_social. In Ads Optimizer → Advertising lines, "
            "open LinkedIn Advertising connection and select Authorize sponsored posts."
        )


def restli_list(values):
    # Rest.li parses the list delimiters on the wire. Encode the values inside them.
    return "List(" + ",".join(quote(value, safe="") for value in values) + ")"


def daily_analytics(api, start, end, fields, *, campaign_id=None):
    def li_date(day):
        return f"(year:{day.year},month:{day.month},day:{day.day})"

    if campaign_id is None:
        pivot, facet, urn = "CREATIVE", "accounts", "urn:li:sponsoredAccount:" + api.line.account
    else:
        pivot, facet, urn = "CAMPAIGN", "campaigns", "urn:li:sponsoredCampaign:" + campaign_id
    path = (f"/adAnalytics?q=analytics&pivot={pivot}&timeGranularity=DAILY"
            f"&dateRange=(start:{li_date(start)},end:{li_date(end)})"
            f"&{facet}={restli_list([urn])}&fields={fields}")
    return api.request("GET", path, headers={"X-RestLi-Method": "FINDER"})


def creative_page(api, account, facet, values, token=None):
    path = f"/adAccounts/{account}/creatives?q=criteria&{facet}={restli_list(values)}&pageSize=100"
    if token:
        path += "&pageToken=" + quote(token, safe="")
    return api.request("GET", path, headers={"X-RestLi-Method": "FINDER"})


def find_creative(api, line, name):
    campaign = "urn:li:sponsoredCampaign:" + line.budget_id
    token = None
    seen = set()
    matches = set()
    while True:
        page = creative_page(api, line.account, "campaigns", [campaign], token)
        for item in page["elements"]:
            if item.get("name") != name:
                continue
            if (item["campaign"] != campaign or item["account"] != "urn:li:sponsoredAccount:" + line.account
                    or not item["id"].startswith("urn:li:sponsoredCreative:")):
                raise LinkedInPlacementError("LinkedIn returned conflicting identifiers for this Studio creative. Check Campaign Manager.")
            matches.add(item["id"])
        token = page.get("metadata", {}).get("nextPageToken")
        if not token:
            break
        if token in seen:
            raise ValueError("LinkedIn could not finish searching this ad set. Recheck after the search is available.")
        seen.add(token)
    if len(matches) > 1:
        raise LinkedInPlacementError("Multiple LinkedIn ads have this Studio creative name. Check the original ad set in Campaign Manager.")
    return next(iter(matches), "")
