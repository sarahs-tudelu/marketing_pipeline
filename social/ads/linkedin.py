"""LinkedIn Advertising authorization, placement checks and creative lookup."""

from urllib.parse import quote

from ..connections import LINKEDIN_SPONSORED_SCOPE
from ..security import Vault
from .authorization import access_token, refresh, save_authorization
from .models import AdAuthorization

PLATFORM = "linkedin_ads"

__all__ = ["access_token", "refresh", "save_authorization"]


class LinkedInPlacementError(ValueError):
    """The operator can correct a destination, grant or rejected creative."""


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
            "Paid LinkedIn captions need w_organization_social. In Ads Optimizer → Reporting, "
            "open LinkedIn Advertising connection and select Authorize sponsored posts."
        )


def find_creative(api, line, name):
    campaign = "urn:li:sponsoredCampaign:" + line.budget_id
    path = f"/adAccounts/{line.account}/creatives?q=criteria&campaigns=List({quote(campaign, safe='')})&pageSize=100"
    cursor = ""
    seen = set()
    matches = set()
    while True:
        page = api.request("GET", path + cursor, headers={"X-RestLi-Method": "FINDER"})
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
        cursor = "&pageToken=" + quote(token, safe="")
    if len(matches) > 1:
        raise LinkedInPlacementError("Multiple LinkedIn ads have this Studio creative name. Check the original ad set in Campaign Manager.")
    return next(iter(matches), "")
