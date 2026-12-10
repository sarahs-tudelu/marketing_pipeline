"""Ad formats prepared in Studio for placement in an advertiser's console."""

from sqlalchemy import select

from social.config import Profile, get_settings
from social.db import now
from social.facts import Facts, active, content_digest
from social.models import CheckResult, FactSheet

SEARCH = {"google", "microsoft"}
CONSOLES = {
    "google": "https://ads.google.com/",
    "microsoft": "https://ads.microsoft.com/",
    "youtube": "https://ads.google.com/",
    "chatgpt": "https://ads.openai.com/",
    "reddit": "https://ads.reddit.com/",
}


def profile(platform):
    if platform in SEARCH:
        return Profile(
            max_length=400,
            hashtag_limit=0,
            lead_in="",
            max_assets=10,
            image_min_ratio=0.5,
            tone="Plain and specific",
            ad_headline_length=30,
            ad_guidance="Write three distinct search headlines and two distinct "
            "standalone descriptions, each at most 90 characters including required disclaimers. "
            "Any headline and description can appear together. Use the product's search terms.",
        )
    if platform == "youtube":
        return Profile(
            max_length=90,
            hashtag_limit=0,
            lead_in="",
            tone="Conversational",
            image_formats=[],
            ad_headline_length=30,
            ad_guidance="Write a short headline and description for a video ad. "
            "Tie them to the product shown in the opening and a Learn more button.",
        )
    if platform == "chatgpt":
        return Profile(
            max_length=100,
            hashtag_limit=0,
            lead_in="",
            tone="Informative",
            ad_headline_length=50,
            max_assets=6,
            min_width=640,
            min_height=640,
            max_width=1200,
            video_width=720,
            image_min_ratio=1,
            image_max_ratio=1,
            ad_guidance="Write a product title and a description that adds a useful fact. "
            "The reader is researching a decision. Avoid implied endorsement by ChatGPT or OpenAI.",
        )
    if platform == "reddit":
        return Profile(
            max_length=300,
            hashtag_limit=0,
            lead_in="",
            tone="Plain and specific",
            ad_guidance="The primary text is the ad headline. Write one plain, specific line, ideally "
            "under 100 characters, to accompany the image or video and a separate destination link.",
        )
    raise ValueError("Choose a supported advertising platform.")


def fields(post, facts):
    """Exact text for each console field, including mandatory wording in every search description."""
    parts = post.parts or []
    titles = [part["text"] for part in parts if part.get("kind") == "headline"]
    if post.platform in SEARCH:
        return {
            "Headlines": titles,
            "Descriptions": [
                " ".join([part["text"], *facts.required_disclaimers])
                for part in parts
                if part.get("kind") != "headline"
            ],
        }
    body = " ".join(post.caption.split("\n\n")).strip()
    if post.platform == "reddit":
        return {"Headline": [body]}
    return {
        "Title" if post.platform == "chatgpt" else "Headline": titles,
        "Description": [body],
        "Call to action": ["Learn more"],
    }


def media_selection_issue(platform, assets):
    if platform == "youtube" and (len(assets) != 1 or not assets[0].media["mime"].startswith("video/")):
        return "Choose a source video for YouTube Ads."
    if platform == "reddit" and len(assets) != 1:
        return "Select one source image or video for this Reddit ad."
    if platform == "chatgpt" and (
        len(assets) not in {1, 4, 5, 6} or any(not a.media["mime"].startswith("image/") for a in assets)
    ):
        return "Select one source image or four to six images for ChatGPT Ads."
    return ""


def prepare_media(db, settings, platform, assets):
    from social.studio.media_studio import platform_copy

    if issue := media_selection_issue(platform, assets):
        raise ValueError(issue)
    if platform == "chatgpt":
        settings = settings or get_settings()
        return [platform_copy(db, settings, a, platform) for a in assets]
    return assets


def revised_assets(db, settings, post, old_id, result):
    from social.storage import load_assets

    if old_id not in post.asset_ids:
        raise ValueError("The ad's media selection changed while the revision was being made.")
    assets = load_assets(db, post.asset_ids)
    assets[post.asset_ids.index(old_id)] = result
    return prepare_media(db, settings, post.platform, assets)


def carry_revised_copy(db, previous, post, assets, actor):
    """The changed media needs a fresh review of the existing ad copy and its own approval."""
    from social.assets.provenance import requires_ai_review
    from social.publishing.lifecycle import transition

    # A promotion of the published media is tied to its original draft and approval.
    post.style_tags = {k: v for k, v in (previous.style_tags or {}).items() if k != "automatic_promotion"}
    if previous.parts and previous.caption:
        post.parts, post.caption, post.fact_ids = previous.parts, previous.caption, previous.fact_ids
        post.ai_disclosure = any(requires_ai_review(asset) for asset in assets)
        transition(db, post, "generated", "Kept the paid caption for review with the revised media.", actor)


def format_errors(post, facts, assets):
    values = fields(post, facts)
    errors = []
    if not any(part["text"].strip() for part in post.parts or [] if part.get("kind") in {"claim", "copy"}):
        errors.append("Write the main ad text before approval.")
    if any("#" in text or "://" in text for texts in values.values() for text in texts):
        errors.append("Remove links and hashtags from the console ad text.")
    if post.platform in SEARCH:
        for name, minimum, maximum, limit in (("Headlines", 3, 15, 30), ("Descriptions", 2, 4, 90)):
            texts = values[name]
            unique = {t.strip().casefold() for t in texts}
            if not minimum <= len(texts) <= maximum or len(unique) != len(texts):
                errors.append(f"Provide {minimum}–{maximum} unique {name.lower()}.")
            if any(len(text) > limit for text in texts):
                errors.append(f"Keep each of the {name.lower()} within {limit} characters.")
    elif post.platform in {"youtube", "chatgpt"} and not any(
        part.get("kind") == "headline" for part in post.parts
    ):
        errors.append("Add a headline for the advertiser's console.")
    if post.platform == "chatgpt" and any(len(title.strip()) < 3 for title in values["Title"]):
        errors.append("Use at least three characters for the ChatGPT ad title.")
    if issue := media_selection_issue(post.platform, assets):
        errors.append(issue)
    return errors


def material(db, post, assets):
    """Show the exact fields for review. Release the handoff only for the currently approved content."""
    from social.publishing.gate import check_rights

    from .creative import paid_checks
    from .trafficking import landing_page

    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    data = {"fields": fields(post, facts), "console_url": CONSOLES[post.platform], "ready": False}
    if key := (post.style_tags or {}).get("automatic_promotion"):
        from ..models import PostPromotion

        job = db.get(PostPromotion, key)
        if job and job.post_id == post.id:
            return data | {"promotion_status": job.status, "promotion_detail": job.detail}
    if post.status != "approved":
        return data
    at = now()
    if (
        not assets
        or None in assets
        or post.human_approved_digest != post.approved_digest
        or post.approved_digest != content_digest(post, assets)
        or paid_checks(db, post, None, assets)
        or not check_rights(db, assets, at, live=True)[0]
        or any(not active(f, at) for f in facts.facts if f.id in post.fact_ids)
    ):
        return data | {"issue": "The approved copy, facts or media rights have changed. Review the ad again."}
    readiness = db.scalar(
        select(CheckResult)
        .where(CheckResult.post_id == post.id, CheckResult.name == "live_readiness")
        .order_by(CheckResult.id.desc())
        .limit(1)
    )
    if readiness and db.scalar(
        select(CheckResult.id)
        .where(CheckResult.run_id == readiness.run_id, CheckResult.passed.is_(False))
        .limit(1)
    ):
        return data | {"issue": "Review the failed checks before placing this ad."}
    if (
        not readiness
        or not readiness.passed
        or not readiness.details.get("live")
        or facts.demo_only
        or any(a.demo_only for a in assets)
    ):
        return data | {
            "issue": "Internal preview. Console placement requires live content checks and approved production media."
        }
    return data | {"ready": True, "final_url": landing_page(facts, post.fact_ids, at)}
