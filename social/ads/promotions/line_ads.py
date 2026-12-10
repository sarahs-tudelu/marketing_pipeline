"""Place reviewed Studio ads on Google Ads, ChatGPT Ads and Reddit lines, and start them.

Experiment arms, and winning ads carried into core lines, are placed here. The ad goes into every enabled ad group of
the line that can hold it: a Reddit line is one ad group, and a Google Search campaign's ads go into its standard
Search ad groups. An experiment arm's ad is created paused, so both arms start together. A winning ad on a core line is
created running, as an automatic promotion is.

Each ad group's ad is claimed before it is sent. An unanswered request is looked for at the daily sync, never sent
again blindly. A media upload that went unanswered is sent again: media alone doesn't spend.
"""

import base64
from datetime import datetime, timedelta

from sqlalchemy import select

from social.db import now
from social.facts import Facts
from social.models import Asset, FactSheet, Post

from ..campaign_providers import CampaignRejected
from ..data import audit, locked_policy
from ..models import AdLine
from ..platforms import PAID_ONLY
from ..targeting_providers.chatgpt import chatgpt_groups
from ..targeting_providers.google import gaql
from . import console, native_ads, trafficking

NETWORKS = ("google", "chatgpt", "reddit")  # Where Studio places and starts ads itself
MOST_GROUPS = 20  # Ad groups one line's ad goes into
LOGO_SMALLEST = 128  # Google's smallest square logo, in pixels
# A claim older than this, still unanswered, belongs to a request that ended without an answer
LOST_AFTER = timedelta(minutes=15)
NO_LOGO = ("Google Demand Gen ads need a square Tudelu logo, at least 128 × 128 pixels, and the library has none. "
           "Under Ads Optimizer → Experiments, choose Upload the square logo.")


def unanswered(line):
    return (f"{PAID_ONLY[line.platform]} didn't answer when Studio created this ad. Studio looks for it in "
            f"{line_kind(line)} {line.report_id} at the daily sync and carries on once it knows.")


def line_kind(line):
    return "ad group" if line.network == "reddit" else "campaign"


def square(asset):
    w, h = asset.media.get("width", 0), asset.media.get("height", 0)
    return min(w, h) >= LOGO_SMALLEST and abs(w - h) <= 0.01 * max(w, h)


def square_logo(db, *, live=True):
    """The square Tudelu logo Google Demand Gen ads carry: one uploaded for ads first, then the house logo."""
    from social.studio.planning.idea_plan import logo_assets

    company = select(Asset).where(Asset.removed_at.is_(None), Asset.source == "company")
    found = [a for a in logo_assets(db.scalars(company).all(), live=live)
             if square(a) and a.rights == "public" and a.media["mime"] in {"image/png", "image/jpeg"}]
    found.sort(key=lambda a: (not a.tags.get("ad_logo"), not a.tags.get("brand_logo"), -a.media.get("width", 0)))
    return found[0] if found else None


def ad_groups(api, line):
    """The line's ad groups that can hold Studio's ad, and the kind of Google campaign it is."""
    if line.network == "reddit":
        return [line.report_id], ""
    if line.network == "chatgpt":
        groups = chatgpt_groups(api, line.report_id)
        return [str(g["id"]) for g in groups if g.get("status") == "active" and not g.get("product_feed_id")][
            :MOST_GROUPS], ""
    rows = gaql(api, "SELECT campaign.advertising_channel_type, ad_group.id, ad_group.type FROM ad_group "
                     f"WHERE campaign.id = {int(line.report_id)} AND ad_group.status = 'ENABLED'")
    channel = rows[0]["campaign"]["advertisingChannelType"] if rows else ""
    if channel == "SEARCH":
        rows = [r for r in rows if r["adGroup"].get("type") == "SEARCH_STANDARD"]
    elif rows and channel != "DEMAND_GEN":
        raise ValueError(f"Studio places ads in Google Search and Demand Gen campaigns. Campaign {line.report_id} "
                         "is another kind, so create its ad in Google Ads.")
    return [str(r["adGroup"]["id"]) for r in rows][:MOST_GROUPS], channel


def stager(db, row):
    """Upload media once per ad: what an upload returned is kept on the ad's record."""
    def stage(key, submit):
        media = row.evidence.get("prepared_media", {})
        if key in media:
            return media[key]
        remote = submit(lambda: None)
        row.evidence = row.evidence | {"prepared_media": media | {key: remote}}
        db.commit()
        return remote
    return stage


def google_logo(settings, api, row, logo, stage):
    """The square logo as an image asset in the line's Google Ads account."""
    def upload(claim):
        data = native_ads.media_bytes(settings, logo)
        claim()
        result = api.request("POST", api.base + "/googleAds:mutate", json={"mutateOperations": [{"assetOperation": {
            "create": {"name": "Tudelu logo " + row.id, "imageAsset": {"data": base64.b64encode(data).decode("ascii")}}
        }}]})
        key = result["mutateOperationResponses"][0]["assetResult"]["resourceName"]
        prefix = f"customers/{api.line.account}/assets/"
        if not key.startswith(prefix):
            raise ValueError("Google returned an asset from a different account.")
        return native_ads.identifier(key.removeprefix(prefix), r"[0-9]+")
    return stage("google_logo_" + logo.id, upload)


def ready(db, settings, row, line, post):
    """The ad's checked media and its fields, or why it can't be placed."""
    from .creative import checked_content

    assets = checked_content(db, settings, row, line, post)
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    if errors := console.format_errors(post, facts, assets):
        raise ValueError(" ".join(errors))
    return assets, console.fields(post, facts)


def place(db, settings, row, api, actor, *, running=False):
    """Create the reviewed ad in each of the line's ad groups, then read every one back."""
    from .creative import delivery_access
    from .promotion_content import reserve_creative

    state = locked_policy(db)
    db.refresh(row)
    line, post = db.get(AdLine, row.line_id), db.get(Post, row.post_id)
    delivery_access(db, settings, line, state, native=True)
    if row.status != "reviewed" or row.remote_id:
        raise ValueError("Select a reviewed ad that isn't placed yet.")
    if any(not ad for ad in (row.evidence.get("placed") or {}).values()):
        raise ValueError(unanswered(line))
    assets, fields = ready(db, settings, row, line, post)
    groups, channel = ad_groups(api, line)
    if not groups:
        raise ValueError(f"{PAID_ONLY[line.platform]} {line_kind(line)} {line.report_id} has no enabled ad group "
                         "that can hold this ad. Enable one there, and Studio places the ad.")
    stage = stager(db, row)
    options = {"profile_id": settings.reddit_ads_profile} if line.network == "reddit" else {}
    if channel == "DEMAND_GEN":
        if not (logo := square_logo(db)):
            raise ValueError(NO_LOGO)
        options["logo_id"] = google_logo(settings, api, row, logo, stage)
    reserve_creative(db, row, line, post, assets, options=options)
    url = trafficking.destination(db, post, line, row)
    for group in groups:
        if (row.evidence.get("placed") or {}).get(group):
            continue
        placement = native_ads.placement(db, api, options | {"group_id": group})
        if line.network == "reddit":
            placement.options = placement.options | {"profile_id": placement.target()}
        else:
            placement.target()
        try:
            payload = placement.prepare(settings, post, assets, fields, url, "Tudelu " + row.id, stage)
        except native_ads.RedditPostFailed:
            # Reddit couldn't make the post. The next pass asks for a new one.
            kept = {k: v for k, v in row.evidence.get("prepared_media", {}).items() if k != "reddit_post_job"}
            row.evidence = row.evidence | {"prepared_media": kept}
            db.commit()
            raise
        if not running:
            placement.pause(payload)
        # Claimed under the policy lock and recorded before the request, so a lost answer is looked for, not resent.
        state = locked_policy(db)
        db.refresh(row)
        db.refresh(line)
        delivery_access(db, settings, line, state, native=True)
        placed = dict(row.evidence.get("placed") or {})
        if row.status != "reviewed" or group in placed:
            raise ValueError("Another Studio worker is placing this ad.")
        row.status = "sending"
        row.evidence = row.evidence | {"placed": placed | {group: ""}, "placement_options": options,
                                       "claimed_at": now().isoformat()}
        audit(db, actor, "creative_claim", row.id, {"group": group})
        db.commit()
        try:
            key = placement.create(payload)
        except CampaignRejected:
            # Refused: nothing was created there. The next pass tries again.
            db.rollback()
            locked_policy(db)
            db.refresh(row)
            row.status, row.evidence = "reviewed", row.evidence | {"placed": placed}
            audit(db, actor, "creative_prepare_failed", row.id, {"group": group})
            db.commit()
            raise
        except Exception:
            db.rollback()
            locked_policy(db)
            db.refresh(row)
            row.status = "uncertain"
            audit(db, actor, "creative_unverified", row.id, {"group": group})
            db.commit()
            raise ValueError(unanswered(line)) from None
        locked_policy(db)
        db.refresh(row)
        row.status, row.evidence = "reviewed", row.evidence | {"placed": placed | {group: key}}
        audit(db, actor, "creative_placed", row.id, {"group": group, "ad": key})
        db.commit()
    confirm(db, row, api, actor, paused=not running)
    return row


def placements(db, row, api):
    """Each ad group's placement and the ad Studio created there."""
    options = row.evidence.get("placement_options") or {}
    return [(native_ads.placement(db, api, options | {"group_id": group}), ad)
            for group, ad in (row.evidence.get("placed") or {}).items()]


def confirm(db, row, api, actor, *, paused):
    """Read every ad back. The ad is placed once each ad group holds it as Studio asked."""
    states = []
    for placement, ad in placements(db, row, api):
        ok, state = placement.confirm(ad, "Tudelu " + row.id, paused=paused)
        if not ok:
            row.status = "uncertain"
            row.evidence = row.evidence | {"delivery_state": state}
            audit(db, actor, "creative_unverified", row.id, {"ad": ad, "state": state})
            db.commit()
            raise ValueError(f"{PAID_ONLY[api.line.platform]} reports ad {ad} as {state}. Check it in the ad account.")
        states.append(state)
    row.remote_id = next(iter((row.evidence.get("placed") or {}).values()))
    row.status = "created_paused" if paused else "active"
    row.evidence = row.evidence | {"delivery_state": ", ".join(dict.fromkeys(states))}
    audit(db, actor, "creative_readback", row.id, {"remote": row.remote_id, "verified": True})
    db.commit()


def start(db, settings, row, api, actor):
    """Start an experiment arm's paused ads. Its line then spends its daily budget until the experiment ends."""
    from .creative import delivery_access

    state = locked_policy(db)
    db.refresh(row)
    line, post = db.get(AdLine, row.line_id), db.get(Post, row.post_id)
    delivery_access(db, settings, line, state, native=True)
    if row.status != "created_paused" or not row.remote_id:
        raise ValueError("Place the ad on its line, paused, before starting it.")
    ready(db, settings, row, line, post)
    row.status, row.evidence = "sending", row.evidence | {"start_asked": True}
    audit(db, actor, "ad_start_claim", row.id, {"ad": row.remote_id})
    db.commit()  # Recorded before the request, so an unanswered one is checked, never sent again blindly.
    try:
        for placement, ad in placements(db, row, api):
            if not placement.confirm(ad, "Tudelu " + row.id)[0]:
                placement.start(ad)
        confirm(db, row, api, actor, paused=False)
    except Exception:
        db.rollback()
        locked_policy(db)
        db.refresh(row)
        row.status = "uncertain"
        audit(db, actor, "ad_start_unverified", row.id)
        db.commit()
        raise ValueError("The ad platform didn't confirm the ad started. Check it in the ad account.") from None
    audit(db, actor, "ad_started", row.id, {"ad": row.remote_id, "daily_cents": line.daily_cents})
    db.commit()


def found(placement, row, group):
    """The ad Studio created in an ad group whose answer was lost, if it is there."""
    api, line = placement.api, placement.line
    if line.network == "google":
        rows = gaql(api, "SELECT ad_group_ad.ad.id, ad_group_ad.ad.final_urls FROM ad_group_ad "
                         f"WHERE ad_group.id = {int(group)} AND ad_group_ad.status != 'REMOVED'")
        hits = [r["adGroupAd"]["ad"]["id"] for r in rows
                if any("utm_content=" + row.id in url for url in r["adGroupAd"]["ad"].get("finalUrls") or [])]
    elif line.network == "chatgpt":
        ads = api.request("GET", api.base + "/ads", params={"ad_group_id": group, "limit": 100}).get("data") or []
        hits = [ad["id"] for ad in ads if ad.get("name") == "Tudelu " + row.id]
    else:
        ads = api.request("GET", f"{api.base}/ad_accounts/{line.account}/ads",
                          params={"ad_group_id": group, "page.size": 100}).get("data") or []
        hits = [ad["id"] for ad in ads if ad.get("name") == "Tudelu " + row.id]
    return str(hits[0]) if hits else ""


def observe(db, row, api):
    """The daily read of Studio's ads on these lines: settle lost answers and report refused ads."""
    from social.monitoring import alert

    locked_policy(db)
    db.refresh(row)
    placed = row.evidence.get("placed") or {}
    if not placed:
        return
    claimed = row.evidence.get("claimed_at")
    stopped = row.status == "sending" and claimed and now() - datetime.fromisoformat(claimed) > LOST_AFTER
    if (row.status == "uncertain" or stopped) and not row.evidence.get("start_asked"):
        # What Studio finds there counts as placed. An ad that isn't there was never made, and is placed again.
        settled = {p.group: ad or found(p, row, p.group) for p, ad in placements(db, row, api)}
        row.status, row.remote_id = "reviewed", ""
        row.evidence = row.evidence | {"placed": {group: ad for group, ad in settled.items() if ad}}
        audit(db, "worker", "creative_reconciled", row.id, {"placed": row.evidence["placed"]})
        db.commit()
        return
    if not all(placed.values()):
        return  # A request just sent may still be answered.
    if row.status in {"sending", "uncertain"} and row.evidence.get("start_asked"):
        # A start whose answer never arrived. The platform's own status settles whether it took.
        if all(p.confirm(ad, "Tudelu " + row.id)[0] for p, ad in placements(db, row, api)):
            row.status = "active"
            audit(db, "worker", "ad_started", row.id, {"ad": row.remote_id, "reconciled": True})
            db.commit()
        return
    for placement, ad in placements(db, row, api):
        state = str(placement.confirm(ad, "Tudelu " + row.id, paused=row.status == "created_paused")[1]).upper()
        if any(word in state for word in ("REJECT", "DISAPPROV", "DENIED")):
            alert(db, "ad_rejected", f"{api.line.platform} rejected ad {ad} for creative {row.id}. "
                  f"Review post {row.post_id}.", "ad-rejected:" + row.id + ":" + ad)
    db.commit()
