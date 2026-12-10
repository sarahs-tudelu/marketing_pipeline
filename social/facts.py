import re
from datetime import datetime
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from .models import FactSheet
from .security import digest
from .studio.generation.product_rules import VisualGuidance


class Fact(BaseModel):
    id: str
    kind: Literal["claim", "price", "offer", "testimonial"] = "claim"
    product: str
    text: str = Field(min_length=1)
    variants: list[str] = []
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    amount: str | None = None
    currency: str | None = None
    url: str | None = None

    @model_validator(mode="after")
    def dated_offers(self):
        if self.kind in {"price", "offer"} and (not self.valid_from or not self.valid_until):
            raise ValueError("Prices/offers require validity dates")
        if self.kind == "price" and (not self.amount or not self.currency or self.amount not in self.text):
            raise ValueError("Price requires matching literal amount and currency")
        if self.valid_from and self.valid_until and self.valid_until <= self.valid_from:
            raise ValueError("Invalid validity interval")
        return self


class Facts(BaseModel):
    version: str
    demo_only: bool = False
    products: list[dict] = []
    brand_voice: str
    banned_phrases: list[str] = []
    required_disclaimers: list[str] = []
    canonical_urls: list[str] = []
    hashtags: dict[str, list[str]]
    facts: list[Fact]
    visual_guidance: VisualGuidance | None = None

    @model_validator(mode="after")
    def unique_ids(self):
        if len({f.id for f in self.facts}) != len(self.facts):
            raise ValueError("Fact IDs must be unique")
        if self.visual_guidance:
            product_ids = {p.get("id") for p in self.products}
            if any(p.product_id not in product_ids for p in self.visual_guidance.products):
                raise ValueError("Visual profiles must refer to products in the facts sheet")
        return self


def save_facts(db, document):
    facts = Facts.model_validate(document)
    doc = facts.model_dump(mode="json")
    if facts.visual_guidance is None:
        # Existing immutable versions keep their exact content hashes.
        doc.pop("visual_guidance")
    key = digest(doc)
    existing = db.get(FactSheet, key)
    if existing:
        return existing
    from sqlalchemy import select

    if db.scalar(select(FactSheet).where(FactSheet.version == facts.version)):
        raise ValueError("Facts versions are immutable; use a new version")
    sheet = FactSheet(id=key, version=facts.version, document=doc)
    db.add(sheet)
    db.flush()
    return sheet


def load_facts(db, path):
    return save_facts(db, yaml.safe_load(path.read_text(encoding="utf-8")))


def product_index(products):
    """What media planners and visual reviewers need from the product records: names and availability.

    Each record's claim_provenance limits (and the company record's policy metadata) govern caption
    wording. Given to an image reviewer they read as picture bans, such as treating any rain scene as
    an implied weather-protection claim, so only the caption review receives them.
    """
    return [{k: p[k] for k in ("id", "name", "status") if k in p} for p in products if isinstance(p, dict)]


def active(fact, at):
    # Normalize explicit offsets rather than discarding them.
    from datetime import timezone

    def utc(value):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value and value.tzinfo else value

    return (not fact.valid_from or utc(fact.valid_from) <= at) and (
        not fact.valid_until or at < utc(fact.valid_until)
    )


def composed(parts):
    return any(isinstance(part, dict) and "kind" in part for part in parts)


def part_fact_ids(part):
    if not isinstance(part, dict):
        raise ValueError("Caption parts must be objects")
    ids = part.get("fact_ids", []) if "kind" in part else [part.get("fact_id")]
    if not isinstance(ids, list) or any(not isinstance(id, str) or not id for id in ids):
        raise ValueError("Caption citations must be a list of fact IDs")
    return list(dict.fromkeys(ids))


def caption_fact_ids(parts):
    if not isinstance(parts, list):
        raise ValueError("Caption parts must be a list")
    return list(dict.fromkeys(id for part in parts for id in part_fact_ids(part)))


def number_tokens(value):
    return set(re.findall(r"(?<!\w)\d+(?:[.,]\d+)*(?:%)?", value))


# A topical tag the writer chose: letters first, no digits (quantities need cited facts), 3 to 40 characters.
HASHTAG_RE = re.compile(r"[^\W\d_][^\W\d]{2,39}")


def hashtag_line(text):
    """True when text is only topical #Tags, the shape of a hashtags part."""
    tags = text.split()
    return bool(tags) and all(t.startswith("#") and HASHTAG_RE.fullmatch(t[1:]) for t in tags)


def hashtag_part(tags, brand, slots):
    """The writer's topical hashtags as a caption part, after the brand hashtags, within the platform's room."""
    taken = {t.casefold() for t in brand}
    chosen = []
    for tag in tags if isinstance(tags, list) else []:
        tag = tag.strip().lstrip("#") if isinstance(tag, str) else ""
        if HASHTAG_RE.fullmatch(tag) and tag.casefold() not in taken:
            taken.add(tag.casefold())
            chosen.append(tag)
    chosen = chosen[: max(slots, 0)]
    return {"kind": "hashtags", "text": " ".join("#" + t for t in chosen), "fact_ids": []} if chosen else None


def content_hashtags(parts):
    return [
        tag.lstrip("#")
        for part in parts
        if isinstance(part, dict) and part.get("kind") == "hashtags"
        for tag in part.get("text", "").split()
    ]


def headline(parts):
    """An ad's headline, which the ad shows beside its link instead of in the copy."""
    return next(
        (p["text"] for p in parts or [] if isinstance(p, dict) and p.get("kind") == "headline"), ""
    )


def title_and_body(caption):
    """A caption as a video platform shows it: the first paragraph is the title, the rest the description."""
    title, _, body = (caption or "").strip().partition("\n\n")
    return title.strip(), body.strip()


def title_problems(caption, limit):
    """Why a caption can't be posted where its first paragraph is the video's title; empty when it can."""
    title, _ = title_and_body(caption)
    problems = []
    if not title:
        problems.append("The caption needs a first paragraph to use as the video's title.")
    elif "\n" in title:
        problems.append("The first paragraph is the video's title, so it must be a single line.")
    elif len(title) > limit:
        problems.append(
            f"The first paragraph is the video's title: it has {len(title)} characters and the limit is {limit}."
        )
    if "<" in (caption or "") or ">" in (caption or ""):
        problems.append("The platform doesn't accept the characters < and > in a title or description.")
    return problems


def validate_parts(parts, facts, *, search_ad=False):
    if search_ad and (not isinstance(parts, list) or not 1 <= len(parts) <= 19):
        raise ValueError("A responsive search ad can contain up to 15 headlines and four descriptions.")
    if not search_ad and (not isinstance(parts, list) or not parts or len(parts) > 12):
        raise ValueError("A caption needs between one and twelve source-linked parts")
    by_id = {f.id: f for f in facts.facts}
    creative = composed(parts)
    if sum(isinstance(p, dict) and p.get("kind") == "hashtags" for p in parts) > 1:
        raise ValueError("Topical hashtags must be one part of #Tags with no citations")
    if not search_ad and sum(isinstance(p, dict) and p.get("kind") == "headline" for p in parts) > 1:
        raise ValueError("An ad has at most one headline")
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError("Caption parts must be objects")
        text = part.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 5000:
            raise ValueError("Caption parts need nonempty text within the supported length")
        ids = part_fact_ids(part)
        if any(id not in by_id for id in ids):
            raise ValueError("Caption cites an unknown fact")
        if not creative:
            fact = by_id[ids[0]]
            if text not in [fact.text, *fact.variants]:
                raise ValueError("Legacy caption parts must exactly match an approved fact/variant")
            continue
        if (
            part.get("kind") not in {"claim", "copy", "hashtags", "headline"}
            or "fact_id" in part
            or "fact_ids" not in part
        ):
            raise ValueError("Composed caption parts need kind, text and fact_ids")
        if part["kind"] == "hashtags":
            if ids or not hashtag_line(text):
                raise ValueError("Topical hashtags must be one part of #Tags with no citations")
            continue
        # A headline cites the facts behind any product statement in it, like a claim, or none, like copy.
        if part["kind"] != "headline" and (part["kind"] == "claim") != bool(ids):
            raise ValueError("Claims require fact IDs; nonfactual copy must use an empty citation list")
        cited = [by_id[id] for id in ids]
        # Financial terms, offers and real customer quotations keep their approved wording.
        if any(f.kind in {"price", "offer", "testimonial"} for f in cited):
            if len(cited) != 1 or text not in [cited[0].text, *cited[0].variants]:
                raise ValueError("Prices, offers and testimonials must keep exact approved wording")
        evidence = " ".join(wording for f in cited for wording in [f.text, *f.variants])
        if not number_tokens(text) <= number_tokens(evidence):
            raise ValueError("Caption contains a quantity absent from its cited facts")
    if not caption_fact_ids(parts):
        raise ValueError("Caption needs approved fact content")


def render(parts, profile, facts, platform, settings, *, paid=False):
    from .ads.promotions.console import SEARCH

    validate_parts(parts, facts, search_ad=paid and platform in SEARCH)
    kinds = {part.get("kind") for part in parts}
    if paid and composed(parts):
        # The ad attaches its own tracked link and button. A link or hashtag in the copy would
        # take clicks away from the paid destination, uncounted.
        if "hashtags" in kinds:
            raise ValueError("Ads don't carry hashtags. Remove the hashtag paragraph.")
        texts = [part["text"] for part in parts if part.get("kind") != "headline"]
        return "\n\n".join([*texts, *facts.required_disclaimers])
    if "headline" in kinds:
        raise ValueError("Only ads have a headline.")
    texts = [part["text"] for part in parts if part.get("kind") != "hashtags"]
    # Existing saved captions keep their original rendering. New copy has its own opening and rhythm.
    lines = texts if composed(parts) else [profile.lead_in, " ".join(texts)]
    lines.extend(caption_footer(caption_fact_ids(parts), profile, facts, platform, settings,
                                content_hashtags(parts)))
    return "\n\n".join(lines)


def caption_footer(fact_ids, profile, facts, platform, settings, topical=()):
    by_id = {f.id: f for f in facts.facts}
    lines = []
    if profile.allow_links and (platform != "x" or settings.x_include_links):
        links = [by_id[id].url for id in fact_ids if id in by_id and by_id[id].url]
        lines.extend(dict.fromkeys(links))
    lines.extend(facts.required_disclaimers)
    # Brand hashtags first; the writer's topical ones follow and the hashtag check enforces the limit.
    tags = list(dict.fromkeys(facts.hashtags.get(platform, [])[: profile.hashtag_limit] + list(topical)))
    if tags:
        lines.append(" ".join("#" + t.lstrip("#") for t in tags))
    return lines


def content_digest(post, assets):
    return digest(
        {
            "caption": post.caption,
            "parts": post.parts,
            "facts": post.facts_id,
            "platform": post.platform,
            "assets": [
                (a.id, a.checksum, a.source, a.rights, a.rights_expire_at, a.generator, a.prompt, a.tags,
                 a.owner, a.customer_permission, a.permission_reference)
                for a in assets
            ],
            "ai": post.ai_disclosure,
            "campaign": post.campaign,
            "product": post.product,
        }
    )
