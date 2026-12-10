import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr

from social.config import profiles
from social.facts import Facts, caption_fact_ids, render, validate_parts
from social.models import FactSheet
from social.providers import Claude, Providers, Review
from social.publishing.gate import run_gate
from social.publishing.pipeline import draft, generate


def render_parts(db, settings, post, parts):
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    post.caption = render(parts, profiles(settings)[post.platform], facts, post.platform, settings)
    post.parts, post.fact_ids = parts, caption_fact_ids(parts)


def composed_parts():
    return [
        {"kind": "copy", "text": "Curious? Take a closer look!", "fact_ids": []},
        {"kind": "claim", "text": "Meet Tudelu.", "fact_ids": ["company.name"]},
    ]


def complete_review(parts):
    return {
        "score": 1,
        "reasons": ["Supported by approved facts"],
        "unsupported_claims": [],
        "part_checks": [
            {"part_index": i, "fact_ids": part["fact_ids"], "supported": True, "reasons": ["Supported"]}
            for i, part in enumerate(parts)
        ],
    }


def test_composed_caption_and_independent_review_with_mocked_claude(db, settings, post):
    calls = []
    parts = composed_parts()

    def handler(request):
        payload = json.loads(request.content)
        calls.append(payload)
        response = {"parts": parts} if len(calls) == 1 else complete_review(parts)
        return httpx.Response(
            200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(response)}]}
        )

    claude = Claude(
        settings.model_copy(update={"anthropic_api_key": SecretStr("fixture")}),
        httpx.Client(transport=httpx.MockTransport(handler)),
    )
    render_parts(db, settings, post, claude.generate({"platform": "linkedin"}))

    class Independent(Providers):
        def review(self, context):
            return claude.review(context)

    results = run_gate(db, settings, post, providers=Independent(settings))
    assert post.status == "approved"
    assert all(check.passed for check in results)
    assert post.caption.startswith("Curious? Take a closer look!\n\nMeet Tudelu.")
    assert "From the Tudelu team:" not in post.caption
    assert post.caption.endswith("#Tudelu")
    assert post.fact_ids == ["company.name"]
    assert len(calls) == 2
    assert all(len(call["messages"]) == 1 for call in calls)
    review_context = json.loads(calls[1]["messages"][0]["content"])
    assert review_context["caption_parts"] == parts


@pytest.mark.parametrize("failure", ["missing", "duplicate", "wrong_citations", "unsupported", "no_reason"])
def test_high_score_cannot_bypass_incomplete_or_failed_part_review(db, settings, post, failure):
    parts = composed_parts()
    render_parts(db, settings, post, parts)
    result = complete_review(parts)
    if failure == "missing":
        result["part_checks"] = []
    elif failure == "duplicate":
        result["part_checks"][1] = result["part_checks"][0]
    elif failure == "wrong_citations":
        result["part_checks"][1]["fact_ids"] = ["demo.context"]
    elif failure == "unsupported":
        result["part_checks"][0]["supported"] = False
    else:
        result["part_checks"][0]["reasons"] = []
    provider = Providers(settings)
    provider.review = Mock(return_value=Review.model_validate(result))
    checks = run_gate(db, settings, post, providers=provider)
    assert post.status == "held"
    assert not next(c for c in checks if c.name == "model_review").passed


@pytest.mark.parametrize(
    "part",
    [
        {"kind": "copy", "text": "Designed for effortless everyday comfort!", "fact_ids": []},
        {"kind": "claim", "text": "Tudelu makes your home more comfortable.", "fact_ids": ["company.name"]},
    ],
)
def test_fixture_review_cannot_approve_invented_claims_or_uncited_copy(db, settings, post, part):
    render_parts(db, settings, post, [*post.parts, part])
    results = run_gate(db, settings, post)
    assert post.status == "held"
    assert not next(c for c in results if c.name == "model_review").passed


@pytest.mark.parametrize(
    "bad_part",
    [
        {"kind": "claim", "text": "Tudelu saves 50%.", "fact_ids": ["company.name"]},
        {"kind": "copy", "text": "Tudelu", "fact_ids": ["company.name"]},
        {"kind": "claim", "text": "Tudelu", "fact_ids": []},
        {"kind": "claim", "text": "Tudelu", "fact_ids": ["unknown"]},
        {"kind": "claim", "text": "Tudelu", "fact_ids": "company.name"},
    ],
)
def test_composed_caption_rejects_invalid_citations_and_new_quantities(db, settings, post, bad_part):
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    with pytest.raises(ValueError):
        validate_parts([bad_part], facts)


def test_prices_keep_exact_approved_wording(db, settings, post):
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    facts = Facts.model_validate(
        facts.model_dump()
        | {
            "facts": [
                {
                    "id": "price",
                    "product": "demo",
                    "kind": "price",
                    "text": "Price: USD 100.",
                    "amount": "100",
                    "currency": "USD",
                    "valid_from": "2026-01-01",
                    "valid_until": "2027-01-01",
                }
            ]
        }
    )
    part = {"kind": "claim", "fact_ids": ["price"], "text": "Only USD 100 for a limited time!"}
    with pytest.raises(ValueError, match="exact approved wording"):
        validate_parts([part], facts)
    part["text"] = "Price: USD 100."
    validate_parts([part], facts)


def test_legacy_saved_caption_rendering_remains_unchanged(db, settings, post):
    render_parts(db, settings, post, [{"fact_id": "company.name", "text": "Tudelu."}])
    assert post.caption == "From the Tudelu team:\n\nTudelu.\n\nInternal demo.\n\n#Tudelu"
    run_gate(db, settings, post)
    assert post.status == "approved"


def test_generation_uses_different_style_briefs_and_recent_captions(db, settings, post, assets, monkeypatch):
    contexts = []

    class Capture(Providers):
        def caption(self, context):
            contexts.append(context)
            return super().caption(context)

    provider = Capture(settings)
    for index in range(5):
        selected = draft(
            db, "linkedin", f"Variation {index}", [a.id for a in assets], post.facts_id, product="demo"
        )
        monkeypatch.setattr(
            "social.publishing.pipeline.hashlib",
            SimpleNamespace(sha256=Mock(return_value=SimpleNamespace(hexdigest=lambda: f"{index * 31:08x}"))),
        )
        generate(db, settings, selected, providers=provider)
        assert selected.status == "generated"
    assert all(post.caption in context["recent_captions"] for context in contexts)
    for key in ("opening", "tone", "angle", "punctuation", "rhythm"):
        assert len({context["style_brief"][key] for context in contexts}) > 1


def test_caption_context_describes_media_without_production_notes(db, settings, post, assets):
    contexts = []

    class Capture(Providers):
        def caption(self, context):
            contexts.append(context)
            return super().caption(context)

    assets[0].tags = assets[0].tags | {
        "creative_brief": {"prompt": "Dinner on a rooftop terrace", "concept": "", "kind": "promotional"},
        "video_sequence": [
            {"index": 0, "duration": 4, "prompt": "Rods above the roof run up to higher wall anchors",
             "shot": {"setting": "a rooftop terrace at dusk", "system": "Pergolas",
                      "configuration": "fixed louvers at 45 degrees"}},
            {"index": 1, "duration": 3, "original_asset_id": "original", "original_kind": "video"},
        ],
        "end_card": {"seconds": 3},
    }
    selected = draft(db, "linkedin", "Media story", [assets[0].id], post.facts_id, product="demo")
    generate(db, settings, selected, providers=Capture(settings))
    context = contexts[0]
    [media] = context["media"]
    assert media["idea"] == "Dinner on a rooftop terrace" and media["product"] == "demo"
    assert media["scenes"] == [
        {"seconds": 4, "setting": "a rooftop terrace at dusk", "system": "Pergolas"},
        {"seconds": 3, "footage": "original company video"},
    ]
    assert media["ends_with"] == "the Tudelu logo"
    sent = json.dumps(context)
    assert "wall anchors" not in sent and "45 degrees" not in sent
    # Company media is described for the writer too, not only AI media.
    assert context["visual_context"][0]["asset_id"] == assets[0].id
    assert context["hashtag_rules"] == {"brand": ["Tudelu"], "content_slots": 2}
    assert context["banned_phrases"]


def test_writer_receives_each_facts_review_limits(db, settings, post):
    from social.publishing.pipeline import fact_limits

    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    facts.products = [{"id": "demo", "claim_provenance": {"demo.context": {"limits": "No performance claim."}}}]
    assert fact_limits(facts) == {"demo.context": "No performance claim."}


def test_topical_hashtags_follow_the_brand_hashtag_and_pass_the_gate(db, settings, post):
    assert post.parts[-1] == {"kind": "hashtags", "text": "#ArchitecturalDesign #DesignInspiration", "fact_ids": []}
    assert post.caption.endswith("\n\n#Tudelu #ArchitecturalDesign #DesignInspiration")
    results = run_gate(db, settings, post)
    assert post.status == "approved"
    assert next(c for c in results if c.name == "hashtags").details["topical"] == [
        "ArchitecturalDesign", "DesignInspiration"
    ]


def test_writer_hashtags_are_cleaned_and_kept_within_the_platform_limit(settings):
    parts = composed_parts()
    response = {"parts": parts, "hashtags": ["#OutdoorLiving", "tudelu", "3DDesign", "two words", "PergolaDesign",
                                            "OneTooMany"]}
    claude = Claude(
        settings.model_copy(update={"anthropic_api_key": SecretStr("fixture")}),
        httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(response)}]}
        ))),
    )
    written = claude.generate({"platform": "linkedin", "hashtag_rules": {"brand": ["Tudelu"], "content_slots": 2}})
    assert written == [*parts, {"kind": "hashtags", "text": "#OutdoorLiving #PergolaDesign", "fact_ids": []}]
    assert claude.generate({"platform": "pinterest", "hashtag_rules": {"brand": [], "content_slots": 0}}) == parts


@pytest.mark.parametrize(
    "tags",
    [
        {"kind": "hashtags", "text": "#Patio", "fact_ids": ["company.name"]},
        {"kind": "hashtags", "text": "#Patio2026", "fact_ids": []},
        {"kind": "hashtags", "text": "Patio", "fact_ids": []},
    ],
)
def test_hashtag_parts_are_uncited_letter_tags(db, settings, post, tags):
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    with pytest.raises(ValueError, match="Topical hashtags"):
        validate_parts([*composed_parts(), tags], facts)
    with pytest.raises(ValueError, match="Topical hashtags"):
        validate_parts([*composed_parts(), *[{"kind": "hashtags", "text": "#Patio", "fact_ids": []}] * 2], facts)


@pytest.mark.parametrize("tags", ["#BestInClass", "#Guaranteed", "#Patio #Garden #Terrace"])
def test_hashtag_check_holds_banned_phrases_and_too_many_tags(db, settings, post, tags):
    render_parts(db, settings, post, [*composed_parts(), {"kind": "hashtags", "text": tags, "fact_ids": []}])
    results = run_gate(db, settings, post)
    assert post.status == "held"
    assert not next(c for c in results if c.name == "hashtags").passed


def test_caption_editor_keeps_the_hashtags_line(db, settings, post):
    from starlette.datastructures import FormData

    from social.publishing.caption_editing import editable_parts, form_parts

    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    rows = editable_parts(settings, post, facts)
    form = FormData([("part_text", r["text"]) for r in rows]
                    + [(f"citations_{i}", id) for i, r in enumerate(rows) for id in r["fact_ids"]])
    assert form_parts(form) == post.parts
    assert form_parts(FormData([("part_text", "#Patio2026")]))[0]["kind"] == "copy"


def test_caption_editor_separates_topical_hashtags_when_parts_are_missing(db, settings, post):
    from social.publishing.caption_editing import editable_parts

    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    post.parts = []
    body, tags = editable_parts(settings, post, facts)
    assert "#" not in body["text"] and "Internal demo." not in body["text"]
    assert tags == {"text": "#ArchitecturalDesign #DesignInspiration", "fact_ids": []}


def test_writer_and_reviewer_share_the_marketing_latitude(settings):
    from social.providers import MARKETING_LATITUDE

    systems = []

    def handler(request):
        systems.append(json.loads(request.content)["system"])
        parts = composed_parts()
        response = {"parts": parts} if len(systems) == 1 else complete_review(parts)
        return httpx.Response(
            200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(response)}]}
        )

    claude = Claude(
        settings.model_copy(update={"anthropic_api_key": SecretStr("fixture")}),
        httpx.Client(transport=httpx.MockTransport(handler)),
    )
    claude.generate({"platform": "linkedin"})
    claude.review({"caption_parts": composed_parts()})
    assert all(MARKETING_LATITUDE in system for system in systems)
    # Qualifications are optional; a friendly invitation is not a commitment.
    assert "leave out a fact's hedges, conditions and qualifications" in MARKETING_LATITUDE
    assert "we'll work with you to bring it to life" in MARKETING_LATITUDE
    assert "keeps its meaning" not in systems[1] and "every qualification" not in " ".join(systems)
