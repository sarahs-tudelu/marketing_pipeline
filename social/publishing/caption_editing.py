"""The caption editor shared by posts under review and published posts.

An optional AI rewrite fills the paragraph editor without saving anything. Each paragraph keeps its
supporting facts; the caller then checks and saves (unpublished) or previews and applies (published) it.
"""

from ..config import platform_profile
from ..db import now
from ..facts import Facts, active, caption_footer, composed, hashtag_line, part_fact_ids
from ..models import FactSheet
from ..reporting import usage
from ..storage import load_assets
from .lifecycle import PostConflict
from .pipeline import caption_proposal

EDITABLE = {"draft", "held", "awaiting_review"}


def facts_for(db, post):
    return Facts.model_validate(db.get(FactSheet, post.facts_id).document)


def editable_parts(settings, post, facts):
    # An ad's headline keeps its kind, so the editor shows it in its own field.
    parts = [
        {"text": p["text"], "fact_ids": part_fact_ids(p)}
        | ({"kind": "headline"} if p.get("kind") == "headline" else {})
        for p in post.parts or []
    ]
    if not parts:
        if not post.caption:
            return []
        ids = post.fact_ids or []
        # Topical hashtags follow the brand hashtag on the last line; keep them editable as their own line.
        last = post.caption.rsplit("\n\n", 1)[-1]
        brand = facts.hashtags.get(post.platform, [])
        topical = [t for t in last.split() if t.lstrip("#") not in brand] if hashtag_line(last) else []
        footer = caption_footer(ids, platform_profile(settings, post.platform, paid=post.ad_only), facts,
                                post.platform, settings,
                                [t.lstrip("#") for t in topical])
        text = post.caption.removesuffix("\n\n" + "\n\n".join(footer)) if footer else post.caption
        return [{"text": text, "fact_ids": ids}] + ([{"text": " ".join(topical), "fact_ids": []}] if topical else [])
    if not composed(post.parts):
        parts.insert(0, {"text": platform_profile(settings, post.platform, paid=post.ad_only).lead_in,
                         "fact_ids": []})
    return parts


def context(db, settings, post):
    facts = facts_for(db, post)
    return {
        "edit_parts": editable_parts(settings, post, facts),
        "edit_facts": [f for f in facts.facts if f.product in {post.product, "company"} and active(f, now())],
    }


def form_parts(form):
    result = []
    for i, value in enumerate(form.getlist("part_text")):
        if text := str(value).strip():
            ids = list(dict.fromkeys(form.getlist(f"citations_{i}")))
            # A paragraph of only #Tags is the topical hashtags line, shown after the brand hashtag.
            kind = "claim" if ids else "hashtags" if hashtag_line(text) else "copy"
            result.append({"kind": kind, "text": text, "fact_ids": ids})
    if title := str(form.get("headline_text") or "").strip():
        ids = list(dict.fromkeys(form.getlist("citations_headline")))
        result.append({"kind": "headline", "text": title, "fact_ids": ids})
    for i, value in enumerate(form.getlist("search_headline")):
        if title := value.strip():
            result.append({"kind": "headline", "text": title, "fact_ids": list(dict.fromkeys(form.getlist(f"headline_facts_{i}")))})
    return result


def proposal(db, settings, post, instructions):
    """New wording from the caption writer for the editor. The post itself is not changed."""
    if len(instructions) > 2000:
        raise ValueError("Keep rewrite instructions under 2,000 characters.")
    if None in load_assets(db, post.asset_ids):
        raise ValueError("The original media record is missing. Restore it before requesting a rewrite.")
    try:
        parts, _ = caption_proposal(
            db,
            settings,
            post,
            revision_request=instructions or ("Rewrite this caption." if post.caption else ""),
            previous_caption=post.caption,
        )
    except (KeyError, TypeError) as exc:
        raise ValueError(
            "The writer returned an invalid caption. Try the rewrite again or enter your wording."
        ) from exc
    return parts


@usage.for_post
def suggest(db, settings, post, instructions):
    """An AI rewrite for a post that isn't approved yet. Saving it from the editor runs the checks."""
    if post.status not in EDITABLE:
        raise PostConflict("Stop scheduled delivery before changing a caption.")
    from .human_review import require_no_replacement

    require_no_replacement(db, post)
    parts = proposal(db, settings, post, instructions)
    db.commit()  # Keeps visual summaries made for the caption; the post is unchanged.
    return parts
