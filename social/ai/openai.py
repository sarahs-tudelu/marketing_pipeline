"""OpenAI image generation, media review and embeddings."""

import base64
import hashlib
import io
import json

import av
import httpx

from social.prompts.publishing.review import AUDIO_OBSERVATION
from social.prompts.publishing.visual_review import visual_review
from social.reporting.usage import openai_purpose, record_tokens
from social.studio.generation.product_rules import (
    depiction_instruction,
)

from ..provider_errors import ProviderError, request_json
from ..storage import storage
from .review_models import AudioObservation, VisionReview, vision_context
from .structured import parse_json, response_json, strict_schema


class OpenAI:
    def __init__(self, settings, client=None):
        self.s = settings
        self.client = client or httpx.Client(timeout=settings.ai_timeout_seconds)

    def call(self, endpoint, payload):
        if not self.s.openai_api_key.get_secret_value():
            raise ProviderError(
                "OPENAI_API_KEY is missing. Configure its Secret Manager reference and restart the app.",
                provider="OpenAI",
                category="configuration",
                status=400,
            )
        result = request_json(
            self.client,
            "OpenAI",
            "https://api.openai.com/v1/" + endpoint,
            headers={"Authorization": "Bearer " + self.s.openai_api_key.get_secret_value()},
            payload=payload,
        )
        if isinstance(result, dict):
            record_tokens("openai", openai_purpose(endpoint, payload), result.get("model") or payload.get("model"),
                          result.get("usage"))
        return result

    def generate(self, prompt):
        result = self.call(
            "images/generations",
            {
                "model": self.s.openai_image_model,
                "prompt": prompt,
                "size": "1024x1024",
                "quality": "high",
                "output_format": "jpeg",
                "n": 1,
            },
        )
        try:
            data = base64.b64decode(result["data"][0]["b64_json"], validate=True)
            if not data:
                raise ValueError
        except (KeyError, IndexError, TypeError, ValueError):
            raise ProviderError(
                "OpenAI did not return a usable image. No asset was saved.",
                provider="OpenAI",
                category="response",
            ) from None
        return data, "generated.jpg", self.s.openai_image_model

    def listen(self, wav):
        result = self.call("chat/completions", {
            "model": self.s.openai_audio_review_model,
            "store": False,
            "modalities": ["text"],
            "max_completion_tokens": 6000,
            "messages": [
                {"role": "system", "content": (
                    AUDIO_OBSERVATION
                    + json.dumps(AudioObservation.model_json_schema())
                )},
                {"role": "user", "content": [
                    {"type": "text", "text": "Review this complete audio track, including its ending."},
                    {"type": "input_audio", "input_audio": {
                        "data": base64.b64encode(wav).decode(), "format": "wav",
                    }},
                ]},
            ],
        })
        choices = result.get("choices", [])
        if len(choices) != 1 or choices[0].get("finish_reason") != "stop":
            raise ValueError("Audio listening was incomplete; recheck the post to retry")
        message = choices[0].get("message", {})
        if message.get("refusal") or not message.get("content"):
            raise ValueError("Audio listening returned no usable assessment")
        return AudioObservation.model_validate(parse_json(message["content"]))

    def vision(self, assets, context):
        images = []
        media_inputs = []
        store = storage(self.s)
        for asset in assets:
            first_image = len(images) + 1
            seconds = []
            data = store.read(asset.storage_key)
            still_image = asset.media["mime"].startswith("image/")
            if still_image:
                images.append((asset.media["mime"], data))
            else:
                # Review one frame per second. This is sampled visual review, not proof
                # that every frame is artifact-free; the limitation is recorded.
                duration = asset.media["duration"]
                if duration > 90.1:
                    raise ValueError("AI video longer than supported vision review envelope")
                with av.open(io.BytesIO(data)) as video:
                    next_second = 0
                    last_frame = None
                    for frame in video.decode(video=0):
                        last_frame = frame
                        if float(frame.time or 0) >= next_second:
                            output = io.BytesIO()
                            preview = frame.to_image()
                            preview.thumbnail((768, 768))
                            preview.save(output, format="JPEG")
                            images.append(("image/jpeg", output.getvalue()))
                            seconds.append(round(float(frame.time or 0), 2))
                            next_second += 1
                    if last_frame:
                        output = io.BytesIO()
                        last_frame.to_image().save(output, format="JPEG")
                        images.append(("image/jpeg", output.getvalue()))
                        seconds.append(round(float(last_frame.time or 0), 2))
            media_inputs.append(
                {
                    "asset_id": asset.id,
                    "source_mime": asset.media["mime"],
                    "input_kind": "still_image" if still_image else "sampled_video_frames",
                    "image_numbers": list(range(first_image, len(images) + 1)),
                }
                # Lets the review say where a problem is, so the post page can open that clip.
                | ({} if still_image else {"frame_seconds": seconds})
            )
        # These are comparison inputs, not frames of the output under review. Keep their
        # numbering separate so an original logo/person is never attributed to a generated clip.
        reference_inputs, reference_seen, design_plans, accepted = [], {}, [], []
        scale_anchors = []
        for asset in assets:
            plans = [(asset.tags.get("reference_plan"), {})]
            plans.extend((s.get("reference_plan"), {k: s[k] for k in ("index", "start", "duration") if k in s})
                         for s in asset.tags.get("video_sequence", []))
            for plan, interval in plans:
                if not plan:
                    continue
                if plan.get("scale_anchor"):
                    scale_anchors.append({"output_asset_id": asset.id, "shot": interval, "system": plan["system"],
                                          "anchor": plan["scale_anchor"], "cue": plan.get("scale_cue", "")})
                if approval := (plan.get("scene_check") or {}).get("admin_approval"):
                    # An admin animated this scene after reading these findings; another take isn't wanted.
                    accepted.append({"output_asset_id": asset.id, "shot": interval,
                                     "findings": plan["scene_check"].get("reasons", []), "note": approval.get("note", "")})
                if plan.get("design_rules"):
                    design_plans.append({"output_asset_id": asset.id, "shot": interval, "system": plan["system"],
                                         "builder_version": plan["builder_version"],
                                         "rules": {rid: depiction_instruction(rid, text) for rid, text in plan["design_rules"].items()},
                                         "requested_scene": plan["scene_prompt"]})
                records = [("product_construction", r) for r in plan.get("references", [])]
                if plan.get("scene_reference"):
                    records.append(("generated_scene", plan["scene_reference"]))
                for role, record in records:
                    if record["checksum"] not in reference_seen:
                        if len(reference_seen) >= 24:
                            raise ValueError("Too many product references for one visual review")
                        data = store.read(record["storage_key"])
                        if hashlib.sha256(data).hexdigest() != record["checksum"]:
                            raise ValueError("Product reference integrity failed before visual review")
                        images.append((record["media"]["mime"], data))
                        reference_seen[record["checksum"]] = len(images)
                    reference_inputs.append({"image_number": reference_seen[record["checksum"]], "system": plan["system"],
                                             "output_asset_id": asset.id, "shot": interval, "reference_id": record.get("asset_id"),
                                             "role": role, "requested_scene": plan.get("scene_prompt", ""),
                                             "creative_changes": plan.get("creative_changes", ""),
                                             "request_intent": plan.get("request_intent"),
                                             "visual_direction": plan.get("visual_direction", ""),
                                             "origin": record["origin"], "source_url": record.get("source_url", ""),
                                             "physical_description": plan["physical_description"]})
        has_video = any(item["input_kind"] == "sampled_video_frames" for item in media_inputs)
        content = [
            {
                "type": "input_text",
                "text": visual_review(has_scale=bool(scale_anchors), has_video=has_video)
                + json.dumps(vision_context(context) | {"media_inputs": media_inputs, "reference_inputs": reference_inputs,
                                                        "design_plans": design_plans,
                                                        "scale_anchors": scale_anchors,
                                                        "accepted_scene_findings": accepted}, default=str),
            }
        ]
        content.extend(
            {
                "type": "input_image",
                "image_url": f"data:{mime};base64,{base64.b64encode(data).decode()}",
                "detail": "high",
            }
            for mime, data in images
        )
        vision_schema = strict_schema(VisionReview.model_json_schema())
        result = self.call(
            "responses",
            {
                "model": self.s.openai_vision_model,
                "store": False,
                "input": [{"role": "user", "content": content}],
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "vision_review",
                        "strict": True,
                        "schema": vision_schema,
                    }
                },
                "max_output_tokens": 5000,
            },
        )
        if result.get("status") != "completed":
            raise ValueError("Vision review incomplete")
        return VisionReview.model_validate(response_json(result))

    def embedding(self, text):
        result = self.call("embeddings", {"model": self.s.openai_embedding_model, "input": text})
        return result["data"][0]["embedding"]
