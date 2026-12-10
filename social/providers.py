"""Provider selection and offline fixtures for generation and review."""

import base64
import hashlib
import math
import re
from typing import Protocol

import httpx
from botocore.exceptions import BotoCoreError, ClientError

from .ai.claude import Claude
from .ai.openai import OpenAI
from .ai.review_models import AudioObservation as AudioObservation
from .ai.review_models import AudioReview as AudioReview
from .ai.review_models import AudioSegment as AudioSegment
from .ai.review_models import PartCheck as PartCheck
from .ai.review_models import Review as Review
from .ai.review_models import VideoDefect as VideoDefect
from .ai.review_models import VisionReview as VisionReview
from .ai.review_models import vision_context as vision_context
from .ai.structured import parse_json as parse_json
from .facts import composed, hashtag_part, part_fact_ids
from .prompts.publishing.captions import AD_COPY_INSTRUCTIONS as AD_COPY_INSTRUCTIONS
from .prompts.publishing.captions import CAPTION_EVIDENCE_RULES as CAPTION_EVIDENCE_RULES
from .prompts.publishing.captions import MARKETING_LATITUDE as MARKETING_LATITUDE
from .prompts.publishing.captions import PAID_DESTINATION
from .provider_errors import ProviderError
from .storage import ingest
from .studio.generation.product_rules import PRODUCT_CONSTRAINTS_VERSION


class CaptionGenerator(Protocol):
    def generate(self, context: dict) -> list[dict]: ...


class ImageGenerator(Protocol):
    def generate(self, prompt: str) -> tuple[bytes, str, str]: ...


class VideoGenerator(Protocol):
    def generate(self, prompt: str) -> tuple[bytes, str, str]: ...


FIXTURE_HOOKS = {
    "linkedin": ["A different way to look at it.", "Let's take a closer look."],
    "instagram": ["A closer look 👀", "Pause. Take it in."],
    "facebook": ["Something to explore together.", "Here's a little inspiration!"],
    "x": ["Worth a closer look?", "Look closer. Stay curious."],
    "tiktok": ["Wait—take a look.", "Your next scroll can wait 👀"],
    "pinterest": ["An idea worth saving.", "Save this for your next project."],
    "google": ["Explore the possibilities.", "See the options."],
    "microsoft": ["Find a project idea.", "Browse the possibilities."],
    "youtube": ["Watch it in motion.", "See the details."],
    "chatgpt": ["Explore the details.", "Consider the options."],
    "reddit": ["A closer look at the design.", "Something for your next project."],
}
FIXTURE_CTAS = ["Explore Tudelu.", "What catches your eye?", "Take another look."]
FIXTURE_AD_HEADLINE = "See what Tudelu makes."
FIXTURE_HASHTAGS = ["ArchitecturalDesign", "DesignInspiration"]


class HttpVideo:
    """Provider-neutral contract; activate only after a provider is selected."""

    def __init__(self, settings):
        self.s = settings

    def generate(self, prompt):
        from .security import public_url

        public_url(self.s.video_provider_url)
        with httpx.Client(timeout=self.s.ai_timeout_seconds) as client:
            response = client.post(
                self.s.video_provider_url,
                json={"prompt": prompt},
                headers={"Authorization": "Bearer " + self.s.video_provider_key.get_secret_value()},
            )
            response.raise_for_status()
            result = response.json()
        return base64.b64decode(result["media_base64"], validate=True), "generated.mp4", result["model"]


class Providers:
    def __init__(self, settings):
        self.s = settings

    def caption(self, context):
        if self.s.ai_mode == "fixture":
            facts = context["facts"]
            variant = context.get("style_brief", {}).get("variant", 0)
            hooks = FIXTURE_HOOKS[context["platform"]]
            if context.get("previous_caption", "").startswith(hooks[variant % len(hooks)]):
                variant += 1
            if context.get("content_destination") == PAID_DESTINATION:
                # Short enough for the tightest ad text limit.
                heading = (context.get("ad_format") or {}).get("headline_limit", 0)
                if (context.get("ad_format") or {}).get("responsive_search"):
                    return [{"kind": "claim", "text": facts[0]["text"], "fact_ids": [facts[0]["id"]]},
                            {"kind": "copy", "text": hooks[0], "fact_ids": []},
                            *[{"kind": "headline", "text": t, "fact_ids": []} for t in
                              [FIXTURE_AD_HEADLINE, hooks[1], FIXTURE_CTAS[0]]]]
                return [
                    {"kind": "copy", "text": hooks[variant % len(hooks)], "fact_ids": []},
                    *[{"kind": "claim", "text": f["text"], "fact_ids": [f["id"]]} for f in facts[:1]],
                    {"kind": "copy", "text": FIXTURE_CTAS[0], "fact_ids": []},
                    *([{"kind": "headline", "text": FIXTURE_AD_HEADLINE, "fact_ids": []}] if heading else []),
                ]
            rules = context.get("hashtag_rules") or {}
            tags = hashtag_part(FIXTURE_HASHTAGS, rules.get("brand", []), rules.get("content_slots", 0))
            return [
                {"kind": "copy", "text": hooks[variant % len(hooks)], "fact_ids": []},
                *[{"kind": "claim", "text": f["text"], "fact_ids": [f["id"]]} for f in facts[:2]],
                {"kind": "copy", "text": FIXTURE_CTAS[variant % len(FIXTURE_CTAS)], "fact_ids": []},
                *([tags] if tags else []),
            ]
        return Claude(self.s).generate(context)

    def review(self, context):
        if self.s.ai_mode == "fixture":
            checks = []
            parts = context.get("caption_parts", [])
            facts = {f["id"]: f for f in context.get("facts", {}).get("facts", [])}
            safe_copy = {text for choices in FIXTURE_HOOKS.values() for text in choices} | set(FIXTURE_CTAS)
            safe_copy.add(FIXTURE_AD_HEADLINE)
            if composed(parts):
                for index, part in enumerate(parts):
                    ids = part_fact_ids(part)
                    fact = facts.get(ids[0]) if len(ids) == 1 else None
                    if part.get("kind") == "hashtags":
                        supported = not ids and all(t.lstrip("#") in FIXTURE_HASHTAGS for t in part["text"].split())
                    else:
                        supported = (
                            bool(fact) and part["text"] in [fact["text"], *fact.get("variants", [])]
                            if ids
                            else part["text"] in safe_copy
                        )
                    checks.append(
                        PartCheck(
                            part_index=index,
                            fact_ids=ids,
                            supported=supported,
                            reasons=[
                                "SIMULATED: exact fixture wording only; paraphrases require live review"
                            ],
                        )
                    )
            return Review(
                score=1 if all(c.supported for c in checks) else 0,
                reasons=["SIMULATED review: fixture only, not an LLM judgment"],
                part_checks=checks,
            )
        return Claude(self.s).review(context)

    def vision(self, assets, context):
        if self.s.ai_mode == "fixture":
            return VisionReview(
                passed=True,
                reasons=["SIMULATED vision: fixture only"],
                product_rules_version=(context.get("facts", {}).get("visual_guidance") or {}).get("version", ""),
                product_constraints_version=PRODUCT_CONSTRAINTS_VERSION,
                garbled_text=False,
                misused_logos=False,
                unexpected_people=False,
            )
        return OpenAI(self.s).vision(assets, context)

    def listen(self, wav):
        if self.s.ai_mode == "fixture":
            return AudioObservation(
                summary="SIMULATED audio observation; no listening model was called.",
                has_speech=False, has_lyrics=False, has_music=False, uncertain=False,
                segments=[], limitations=["Fixture only; not an assessment of the real soundtrack."],
            )
        return OpenAI(self.s).listen(wav)

    def review_audio(self, context):
        if self.s.ai_mode == "fixture":
            checks = []
            for part in context["audio_parts"]:
                ids = [f["id"] for f in context["approved_audio_facts"]
                       if part["text"] in [f["text"], *f.get("variants", [])]]
                checks.append(PartCheck(part_index=part["part_index"], fact_ids=ids, supported=bool(ids),
                                        reasons=["SIMULATED exact-wording audio review"]))
            return AudioReview(score=1 if all(c.supported for c in checks) else 0,
                               reasons=["SIMULATED audio review"], unsupported_claims=[], part_checks=checks)
        return Claude(self.s).review_audio(context)

    def embedding(self, text):
        if self.s.ai_mode == "live" and self.s.embedding_provider == "openai":
            return OpenAI(self.s).embedding(text), self.s.openai_embedding_model
        vector = [0.0] * 512
        # Offline feature-hashing embedding; explicitly not a semantic model.
        words = re.findall(r"\w+", text.lower())
        for token in words + [" ".join(words[i : i + 2]) for i in range(len(words) - 1)]:
            index = int(hashlib.sha256(token.encode()).hexdigest()[:8], 16) % len(vector)
            vector[index] += 1
        norm = math.sqrt(sum(v * v for v in vector)) or 1
        return [v / norm for v in vector], "fixture-hash-v1"

    def generate_asset(self, db, prompt, kind, rights, tags, owner=""):
        if not prompt.strip() or not rights.strip() or not isinstance(tags, dict):
            raise ValueError("A prompt, usage rights and a JSON object for tags are required")
        if self.s.ai_mode != "live":
            raise ValueError("Asset generation requires AI_MODE=live and configured provider credentials")
        if (kind == "image" and self.s.image_provider == "runway") or (
            kind == "video" and self.s.video_provider == "runway"
        ) or kind == "audio":
            from sqlalchemy import select

            from .models import FactSheet
            from .studio.media_studio import CreativeBrief, queue_jobs

            facts = db.scalar(select(FactSheet).order_by(FactSheet.created_at.desc()).limit(1))
            if not facts:
                raise ValueError("Select approved facts in Media Studio before generating")
            return queue_jobs(db, self.s, CreativeBrief(
                campaign=str(tags.get("campaign") or "Custom media"), product=str(tags.get("product") or "company"),
                prompt=prompt, operation=kind, platforms=["linkedin"], facts_id=facts.id,
                rights=rights, owner=owner, create_posts=False,
            ))[0]
        if kind == "image":
            provider = OpenAI(self.s)
        elif kind == "video" and self.s.video_provider == "http":
            provider = HttpVideo(self.s)
        else:
            raise ValueError("Video generation provider has not been selected")
        data, name, model = provider.generate(prompt)
        try:
            return ingest(
                db,
                self.s,
                data,
                name,
                source="ai_generated",
                generator=model,
                prompt=prompt,
                rights=rights,
                owner=owner,
                tags=tags,
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "NoSuchBucket":
                hint = (
                    "The configured media bucket was not found. Check S3_BUCKET against the exact Spaces "
                    "bucket name and S3_ENDPOINT_URL against its regional endpoint."
                )
            elif code in {"AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch"}:
                hint = "Storage denied access. Check the Spaces credentials and bucket write permissions."
            else:
                hint = "Storage could not save the media. Check the bucket, regional endpoint and write permissions."
            raise ProviderError(
                hint + " The generated media was not saved; generation may have been charged.",
                provider="Media storage",
                category="storage",
            ) from None
        except (BotoCoreError, OSError):
            raise ProviderError(
                "The media was generated but could not be saved. Check the storage connection, bucket "
                "and write permissions before generating again. The generation may have been charged.",
                provider="Media storage",
                category="storage",
            ) from None
