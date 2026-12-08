"""JSON decoding and strict schemas shared by generation and review clients."""

import json
import re


def parse_json(text):
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    return json.loads(text)


def response_json(response):
    """Decode the completed Responses API message, including text split across parts."""
    text = "".join(
        part["text"]
        for output in response.get("output", [])
        if output.get("type") == "message"
        for part in output.get("content", [])
        if part.get("type") == "output_text"
    )
    return parse_json(text)


def strict_schema(schema):
    """OpenAI's strict JSON schema: every object closed, every field required, no defaults."""
    if isinstance(schema, dict):
        if "properties" in schema:
            schema["additionalProperties"] = False
            schema["required"] = list(schema["properties"])
            for field in schema["properties"].values():
                field.pop("default", None)
        for value in schema.values():
            strict_schema(value)
    elif isinstance(schema, list):
        for value in schema:
            strict_schema(value)
    return schema
