"""Paid ad copy: its own writer brief, limits and payload fields, and copy experiments for the optimizer."""

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.datastructures import FormData

from social.ads.demo import seed
from social.ads.models import AdExperiment
from social.ads.optimization import experiments, research
from social.ads.promotions import trafficking
from social.app import create_app
from social.config import profiles
from social.db import now
from social.facts import Facts, headline, load_facts, render
from social.models import Account, FactSheet, Post
from social.providers import AD_COPY_INSTRUCTIONS, PAID_DESTINATION, Claude, Providers
from social.publishing import caption_editing
from social.publishing.gate import evaluate
from social.publishing.pipeline import draft, generate


class Capture(Providers):
    def __init__(self, settings):
        super().__init__(settings)
        self.contexts = []

    def caption(self, context):
        self.contexts.append(context)
        return super().caption(context)


def ad(db, settings, assets, platform, providers=None):
    facts = load_facts(db, settings.facts_path)
    post = draft(db, platform, "Ads", [a.id for a in assets], facts.id, product="demo", ad_only=True)
    generate(db, settings, post, providers=providers)
    return post


def checks(db, settings, post):
    results, _ = evaluate(db, settings, post)
    return {c.name: c for c in results}


def set_parts(db, settings, post, parts):
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    post.parts = parts
    post.fact_ids = [i for p in parts for i in p["fact_ids"]]
    post.caption = render(parts, profiles(settings)[post.platform], facts, post.platform, settings, paid=post.ad_only)


def test_ad_copy_has_its_own_brief_and_no_hashtags_or_links(db, settings, assets):
    provider = Capture(settings)
    post = ad(db, settings, assets, "facebook", provider)
    context = provider.contexts[-1]
    assert context["content_destination"] == PAID_DESTINATION
    assert context["hashtag_rules"] == {"brand": [], "content_slots": 0}
    guidance = profiles(settings)["facebook"].ad_guidance
    assert context["ad_format"] == {
        "primary_text_limit": 5000, "shown_before_more": 125, "headline_limit": 40, "button": "Learn more",
        "platform_guidance": guidance,
    }
    # Each network has its own ad guidance, kept out of the shared profile.
    assert "Homeowners" in guidance and "ad_guidance" not in context["profile"]
    assert len({p.ad_guidance for p in profiles(settings).values()}) == len(profiles(settings))
    approach = context["style_brief"]["approach"]
    assert approach["audience"] == {"value": "general", "means": experiments.AD_COPY["audience"]["general"]}
    assert approach["angle"]["value"] in experiments.AD_COPY["angle"]
    assert "structure" not in context["style_brief"]
    # The organic voice settings come along, beside the ad settings.
    assert set(context["style_brief"]["voice"]) == set(experiments.AD_VOICE)
    assert all(context["style_brief"]["voice"].values())
    # The ad records the approach it was written with, so results can be compared by style.
    assert all(post.style_tags[dim] == approach[dim]["value"] for dim in approach)
    assert post.status == "generated" and headline(post.parts)
    assert "#" not in post.caption and headline(post.parts) not in post.caption
    assert post.caption.endswith("Internal demo.")
    assert checks(db, settings, post)["grounding"].passed


def test_organic_captions_keep_their_voice_and_try_new_shapes(db, settings, assets, monkeypatch):
    settings.ads_enabled = True
    monkeypatch.setattr(experiments, "playbook", lambda db, platform, audience="": {"tone": "technical"})
    provider = Capture(settings)
    facts = load_facts(db, settings.facts_path)
    post = draft(db, "facebook", "Organic", [a.id for a in assets], facts.id, product="demo")
    generate(db, settings, post, providers=provider)
    brief = provider.contexts[-1]["style_brief"]
    assert {"structure", "focus", "tone", "angle", "opening"} <= brief.keys()
    # The paid playbook guides ads only.
    assert "approved_playbook" not in brief and "assigned_style" not in brief
    assert "content_destination" not in provider.contexts[-1]
    assert "ad_guidance" not in provider.contexts[-1]["profile"]
    assert post.style_tags["tone"] == "plain" and "#Tudelu" in post.caption


def test_ad_styles_rotate_then_follow_the_playbook_and_the_post(db, monkeypatch):
    monkeypatch.setattr(experiments, "playbook", lambda db, platform, audience="": {})
    styles = [experiments.copy_style(db, SimpleNamespace(id=c, platform="x", style_tags={})) for c in "abcdefghij"]
    for dim in experiments.ROTATED:
        assert len({s[dim] for s in styles}) > 1
    assert {s["audience"] for s in styles} == {"general"}
    monkeypatch.setattr(
        experiments, "playbook",
        lambda db, platform, audience="": {"angle": "problem", "copy_brief": "Name the product.", "visual": "x"},
    )
    post = SimpleNamespace(id="a", platform="x", style_tags={"tone": "technical", "studio_ad": True})
    chosen = experiments.copy_style(db, post)
    assert chosen["angle"] == "problem" and chosen["copy_brief"] == "Name the product."
    assert chosen["tone"] == "technical" and "visual" not in chosen and "studio_ad" not in chosen
    brief = experiments.writer_brief(chosen | {"hook": "a riddle"})
    assert brief["approach"]["hook"] == {"value": "a riddle", "means": "a riddle"}
    assert brief["copy_brief"] == "Name the product."


def test_ads_start_in_the_warm_voice_and_leave_plainer_tones_to_experiments(db, monkeypatch, settings):
    from social.prompts.publishing.captions import VOICE_EXAMPLE

    assert "VOICE. Sound like a designer who loves this project" in AD_COPY_INSTRUCTIONS
    assert VOICE_EXAMPLE in AD_COPY_INSTRUCTIONS and "style_brief.voice" in AD_COPY_INSTRUCTIONS
    assert "START FROM THE MEDIA" in AD_COPY_INSTRUCTIONS and "need not describe" not in AD_COPY_INSTRUCTIONS
    # Plain and technical tones stay available to experiments and the playbook, not the rotation.
    assert set(experiments.ROTATION["tone"]) == {"warm", "confident"}
    assert {"plain", "technical", "light humor"} <= set(experiments.AD_COPY["tone"])
    monkeypatch.setattr(experiments, "playbook", lambda db, platform, audience="": {"tone": "technical"})
    assert experiments.copy_style(db, SimpleNamespace(id="a", platform="linkedin", style_tags={}))["tone"] == "technical"
    linkedin = profiles(settings)["linkedin"].ad_guidance
    assert "Warm, confident and specific" in linkedin and "plain" not in linkedin


@pytest.mark.parametrize(
    "platform,parts,passed",
    [
        ("x", [{"kind": "copy", "text": "A" * 250, "fact_ids": []}], False),
        ("x", [{"kind": "copy", "text": "A" * 200, "fact_ids": []}], True),
        ("tiktok", [{"kind": "copy", "text": "A" * 80, "fact_ids": []}], False),
        ("facebook", [{"kind": "headline", "text": "H" * 41, "fact_ids": []}], False),
        ("facebook", [{"kind": "headline", "text": "H" * 40, "fact_ids": []}], True),
        ("linkedin", [{"kind": "headline", "text": "Headline", "fact_ids": []}], False),
    ],
)
def test_ad_text_and_headline_limits(db, settings, assets, platform, parts, passed):
    post = ad(db, settings, assets, platform)
    set_parts(db, settings, post, [*parts, {"kind": "claim", "text": "Tudelu.", "fact_ids": ["company.name"]}])
    result = checks(db, settings, post)["length"]
    assert result.passed is passed and result.details["limit"] == (profiles(settings)[platform].ad_max_length
                                                                   or profiles(settings)[platform].max_length)


def test_links_and_hashtags_stay_out_of_ad_copy(db, settings, assets):
    post = ad(db, settings, assets, "facebook")
    set_parts(db, settings, post, [{"kind": "claim", "text": "Tudelu. See https://tudelu.com", "fact_ids": ["company.name"]}])
    assert not checks(db, settings, post)["mentions_links"].passed
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    profile = profiles(settings)["facebook"]
    tags = [{"kind": "claim", "text": "Tudelu.", "fact_ids": ["company.name"]},
            {"kind": "hashtags", "text": "#PergolaDesign", "fact_ids": []}]
    with pytest.raises(ValueError, match="hashtags"):
        render(tags, profile, facts, "facebook", settings, paid=True)
    with pytest.raises(ValueError, match="Only ads"):
        render([tags[0], {"kind": "headline", "text": "Hi", "fact_ids": []}], profile, facts, "facebook", settings)
    with pytest.raises(ValueError, match="at most one headline"):
        render([tags[0], *[{"kind": "headline", "text": "Hi", "fact_ids": []}] * 2], profile, facts, "facebook",
               settings, paid=True)
    with pytest.raises(ValueError, match="quantity"):
        render([tags[0], {"kind": "headline", "text": "Save 40%", "fact_ids": []}], profile, facts, "facebook",
               settings, paid=True)


@pytest.mark.parametrize("platform", ["facebook", "pinterest"])
def test_ad_payload_carries_the_headline_and_button(db, settings, assets, monkeypatch, platform):
    post = ad(db, settings, assets, platform if platform == "facebook" else "facebook")
    post.platform = platform
    db.get(Account, "facebook").external_id = "page"
    url = "https://tudelu.com/pergolas?utm_medium=paid_social"
    monkeypatch.setattr(trafficking, "destination", lambda *args: url)
    calls = []

    class API:
        def request(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            return {"images": {"photo": {"hash": "abc"}}} if "adimages" in path else {"id": "99"}

    line = SimpleNamespace(network="meta" if platform == "facebook" else "pinterest", account="100", report_id="7")
    payload = trafficking.dark_payload(db, settings, API(), SimpleNamespace(id="row"), line, post)
    title = headline(post.parts)
    if platform == "facebook":
        link = json.loads(payload["object_story_spec"])["link_data"]
        assert link["name"] == title and link["message"] == post.caption and link["link"] == url
        assert link["call_to_action"] == {"type": "LEARN_MORE", "value": {"link": url}}
    else:
        assert calls[-1][2]["body"]["title"] == title and calls[-1][2]["body"]["description"] == post.caption


def test_optimizer_experiments_can_direct_ad_copy(db, settings):
    today = now().date()
    seed(db, settings, today)
    source = db.get(Post, db.scalar(select(AdExperiment.source_id)))
    brief = "Open on the scheduling headache an estimator knows, then show the system as the answer."
    spec = experiments.ExperimentInput(
        source_id=source.id, hypothesis="A problem-first angle earns more inquiries.", tag="angle",
        value="problem", cap_cents=2000, copy_brief=brief,
    )
    assert "copy_brief" in next(t for t in research.TOOLS if t["name"] == "propose_experiment")["input_schema"]["properties"]
    row = experiments.propose_experiment(db, spec, today, "weekly-agent")
    assert row.control["angle"] == "scene" and row.variant["angle"] == "problem"
    assert row.variant["copy_brief"] == brief and "copy_brief" not in row.control
    experiments.request_variants(db, settings, row)
    control, variant = (db.get(Post, row.arms[arm]) for arm in ("control", "variant"))
    assert variant.ad_only and variant.style_tags["copy_brief"] == brief and variant.style_tags["angle"] == "problem"
    assert control.style_tags["angle"] == "scene" and "copy_brief" not in control.style_tags
    # The arms differ only in the tested change, not in a rotating style.
    for dim in experiments.ROTATED:
        if dim != "angle":
            assert control.style_tags[dim] == variant.style_tags[dim]
    tests = research.performance(db, today)["experiments"]
    assert next(t for t in tests if t["id"] == row.id)["change"] == {"angle": "problem", "copy_brief": brief}
    row.status = "winner"
    assert experiments.propose_playbook(db, row).tags == {"angle": "problem", "copy_brief": brief}


def test_editor_keeps_an_ads_headline_in_its_own_field(db, settings, assets):
    post = ad(db, settings, assets, "facebook")
    facts = Facts.model_validate(db.get(FactSheet, post.facts_id).document)
    parts = caption_editing.editable_parts(settings, post, facts)
    assert [p for p in parts if p.get("kind") == "headline"] == [
        {"text": headline(post.parts), "fact_ids": [], "kind": "headline"}
    ]
    form = FormData([("part_text", "Tudelu."), ("citations_0", "company.name"), ("headline_text", " See it "),
                     ("citations_headline", "company.name")])
    assert caption_editing.form_parts(form) == [
        {"kind": "claim", "text": "Tudelu.", "fact_ids": ["company.name"]},
        {"kind": "headline", "text": "See it", "fact_ids": ["company.name"]},
    ]
    from social.publishing.gate import run_gate

    run_gate(db, settings, post)
    assert post.status == "awaiting_review"
    with TestClient(create_app(settings)) as client:
        page = client.get(f"/posts/{post.id}").text
        assert "Ad headline:" in page and "Ad copy approach" in page and 'name="headline_text"' in page
        assert "Ads don’t carry links or hashtags" in page


def test_writer_routes_ads_to_the_ad_brief(settings, monkeypatch):
    calls = []

    def call(self, system, context):
        calls.append(system)
        if context.get("ad_format", {}).get("responsive_search"):
            return {"parts": [{"kind": "claim", "text": "Tudelu.", "fact_ids": ["company.name"]}],
                    "headlines": [{"text": " Tudelu ", "fact_ids": ["company.name"]},
                                  {"text": "Learn more", "fact_ids": []}, {"text": "See the options", "fact_ids": []}]}
        return {"parts": [{"kind": "claim", "text": "Tudelu.", "fact_ids": ["company.name"]}],
                "headline": {"text": " See it ", "fact_ids": []}, "hashtags": ["Pergolas"]}

    monkeypatch.setattr(Claude, "call", call)
    writer = Claude(settings)
    paid = {"content_destination": PAID_DESTINATION, "ad_format": {"headline_limit": 40}}
    assert writer.generate(paid)[-1] == {"kind": "headline", "text": "See it", "fact_ids": []}
    assert calls[-1] == AD_COPY_INSTRUCTIONS
    assert all(p["kind"] != "headline" for p in writer.generate(paid | {"ad_format": {"headline_limit": 0}}))
    search = writer.generate(paid | {"ad_format": {"responsive_search": True}})
    assert [p["text"] for p in search if p["kind"] == "headline"] == ["Tudelu", "Learn more", "See the options"]
    assert search[1]["fact_ids"] == ["company.name"]
    organic = writer.generate({"hashtag_rules": {"brand": [], "content_slots": 2}})
    assert organic[-1]["kind"] == "hashtags" and "style_brief.structure and style_brief.focus" in calls[-1]
    assert "warm, descriptive voice" in calls[-1]
