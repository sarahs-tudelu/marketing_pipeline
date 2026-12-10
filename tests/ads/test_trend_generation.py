import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select

from social.ads import jobs
from social.ads.data import policy
from social.ads.models import AdAudit, AdLine
from social.ads.optimization import experiments, ideas, research
from social.ads.optimization.trends import recent_signals, record_signal, trends
from social.app import create_app
from social.db import now
from social.facts import save_facts
from social.models import Account, FactSheet, MediaCampaign, MediaJob, Post
from social.studio import media_studio
from social.studio.generation.prompting import gather_sources
from social.worker import advance_queue


def signal(db, day):
    record_signal(db, "Sales", "Teams ask about flexible meeting rooms", day)
    return recent_signals(db, day)[0]["id"]


def render(db, settings, job):
    for _ in range(24):
        media_studio.process_jobs(db, settings)
        db.refresh(job)
        if job.state == "complete":
            return
        assert job.state not in {"failed", "uncertain"}, job.error
    pytest.fail(f"Media job remained {job.state}")


@pytest.mark.parametrize(("platform", "media_format"), [("facebook", "image"), ("tiktok", "video")])
def test_independent_concept_without_campaign_uses_media_worker(
    db, settings, post, house_logo, monkeypatch, platform, media_format
):
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda *args: pytest.fail("Unexpected external call")
    )
    sheet = db.get(FactSheet, post.facts_id)
    save_facts(db, sheet.document | {"version": "test-approved", "demo_only": False})
    today = now().date()
    args = {
        "direction": "Show an original view of a flexible meeting room.",
        "platform": platform,
        "format": media_format,
        "product": "demo",
        "signal_ids": [signal(db, today)],
    }
    result = research.dispatch(db, settings, "queue_trend_draft", args, today)
    db.commit()
    assert research.dispatch(db, settings, "queue_trend_draft", args, today) == result
    job = db.get(MediaJob, result["media_job_id"])
    assert not job.campaign_id and not db.scalar(select(MediaCampaign.id))
    assert (
        job.brief["prompt"] == args["direction"]
        and job.brief["trend_idea"]["signals"][0]["source"] == "Sales"
    )
    render(db, settings, job)
    advance_queue(db, settings)
    new_post = db.get(Post, job.post_id)
    assert new_post.ad_only and new_post.asset_ids == [job.output_asset_id] and not new_post.scheduled_at
    with TestClient(create_app(settings)) as client:
        page = client.get("/admin/ads?tab=experiments")
        assert page.status_code == 200 and args["direction"] in page.text and new_post.id in page.text
    with pytest.raises(ValueError, match="30 days"):
        ideas.evidence(db, ideas.IndependentIdea(**args), today + timedelta(days=31))


def test_generated_experiment_joins_completed_media_to_variant(db, settings, post):
    today = now().date()
    policy(db).monthly_cents = 100_000
    spec = experiments.ExperimentInput(
        source_id=post.id,
        tag="visual",
        value="meeting room at dusk",
        hypothesis="A room in use will attract more qualified inquiries.",
        cap_cents=1000,
        generate_visual={
            "direction": "Show a meeting room at dusk.",
            "format": "image",
            "signal_ids": [signal(db, today)],
        },
    )
    row = experiments.propose_experiment(db, spec, today, "weekly-agent", settings=settings)
    db.commit()
    assert experiments.propose_experiment(db, spec, today, "weekly-agent", settings=settings).id == row.id
    experiments.request_variants(db, settings, row)
    assert row.status == "generating" and "variant" not in row.arms
    job = db.get(MediaJob, row.arms["media_job_id"])
    render(db, settings, job)
    experiments.finish_generated_variants(db, settings)
    arms = dict(row.arms)
    assert row.status == "drafted" and not job.post_id
    control, variant = [db.get(Post, arms[key]) for key in ("control", "variant")]
    assert control.asset_ids == post.asset_ids and variant.asset_ids == [job.output_asset_id]
    assert control.ad_only and variant.ad_only and not variant.scheduled_at
    experiments.finish_generated_variants(db, settings)
    assert arms == row.arms and db.scalar(select(func.count()).select_from(MediaJob)) == 1


def test_campaign_consumes_scene_once_and_preserves_original_brief(db, settings, post):
    today = now().date()
    brief = media_studio.CreativeBrief(
        campaign="Regular",
        prompt="Show the product in a workplace",
        ad_only=True,
        platforms=["linkedin"],
        facts_id=post.facts_id,
        website=False,
        rights="public",
        product="demo",
    )
    campaign = MediaCampaign(name="Regular", enabled=True, brief=brief.model_dump())
    db.add(campaign)
    db.flush()
    args = {
        "campaign_id": campaign.id,
        "direction": "Frame the system from the conference table.",
        "signal_ids": [signal(db, today)],
    }
    assert (
        research.dispatch(db, settings, "direct_next_campaign", args, today)["status"]
        == "queued for next batch"
    )
    db.commit()
    settings.ai_mode, settings.runway_api_key = "live", SecretStr("fixture")
    media_studio.replenish_campaigns(db, settings)
    job = db.scalar(select(MediaJob))
    assert (
        job
        and job.brief["prompt"] == brief.prompt
        and job.brief["trend_idea"]["direction"] == args["direction"]
    )
    assert campaign.brief["prompt"] == brief.prompt and "next_trend_direction" not in campaign.brief
    assert (
        research.dispatch(db, settings, "direct_next_campaign", args, today)["status"] == "already recorded"
    )
    settings.ai_mode = "fixture"
    context, _ = gather_sources(db, settings, job)
    assert args["direction"] in context["direction"]
    job.state = "complete"
    job.post_id = post.id
    post.ad_only, post.status = True, "awaiting_review"
    campaign.next_run_at = now() - timedelta(minutes=1)
    db.commit()
    settings.ai_mode = "live"
    media_studio.replenish_campaigns(db, settings)
    second = db.scalar(select(MediaJob).where(MediaJob.id != job.id))
    assert second and not second.brief.get("trend_direction") and "trend_idea" not in second.brief


def test_trend_feeds_keep_market_evidence_and_survive_partial_failure(db, settings):
    today = now().date()
    db.add(
        AdLine(
            platform="facebook",
            network="meta",
            account="act_111",
            budget_id="222",
            report_id="222",
            daily_cents=1200,
        )
    )
    db.flush()
    settings.ads_tiktok_token = settings.meta_ads_token = settings.meta_ad_library_token = SecretStr("test")
    settings.ads_tiktok_trend_advertiser_id = "123"
    settings.ads_pinterest_token = SecretStr("expired")
    db.get(Account, "x").credentials = "invalid-grant"

    def reply(request):
        path, params = request.url.path, request.url.params
        if "pinterest.com" in request.url.host:
            return httpx.Response(403)
        if "discovery" in path:
            assert params["discovery_type"] == "HASHTAG" and request.headers["Access-Token"] == "test"
            return httpx.Response(
                200, json={"code": 0, "data": {"list": [{"hashtag_id": "1", "hashtag_name": "design"}]}}
            )
        if "insights" in path:
            assert path.endswith("/act_111/insights")
            assert params["level"] == "ad" and "time_ranges" in params
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "ad_id": "1",
                            "ad_name": "Space",
                            "date_start": str(today - timedelta(days=days)),
                            "impressions": "1000",
                            "clicks": clicks,
                        }
                        for days, clicks in [(7, "50"), (14, "25")]
                    ]
                },
            )
        assert path.endswith("/ads_archive") and params["ad_reached_countries"] == '["IE"]'
        return httpx.Response(
            200, json={"data": [{"id": "8", "ad_creative_link_titles": ["A flexible room"]}]}
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        trends(db, settings, client, today)
        trends(db, settings, client, today)
    signals = recent_signals(db, today)
    assert len(signals) == 3 and all(s["observed"] == str(today) and s["id"] for s in signals)
    assert any("5.00% CTR" in s["signal"] and "2.50% CTR" in s["signal"] for s in signals)
    assert any("US" in s["source"] and "#design" in s["signal"] for s in signals)
    assert any("IE" in s["source"] and "A flexible room" in s["signal"] for s in signals)
    assert set(db.scalars(select(AdAudit.subject).where(AdAudit.action == "trend_read_failed"))) == {
        "pinterest",
        "x",
    }


def test_weekly_agent_commissions_once_while_allocation_is_frozen(db, settings):
    today = now().date()
    signal_id = signal(db, today)
    campaign = MediaCampaign(name="Office", enabled=True, brief={"prompt": "Show the office partition."})
    db.add(campaign)
    db.commit()
    settings.ai_mode, settings.ads_agent_enabled = "live", True
    settings.anthropic_api_key = SecretStr("fixture")
    direction = "Show how a meeting room fits two team sizes."
    calls = []

    def reviewer(request):
        message = json.loads(request.content)["messages"][-1]
        calls.append(message)
        if len(calls) == 1:
            context = json.loads(message["content"])
            assert context["allocation_plan"]["data_health"]["status"] == "frozen"
            assert context["studio_context"]["trend_signals"][0]["id"] == signal_id
            assert context["studio_context"]["enabled_campaigns"][0]["id"] == campaign.id
            name, args = (
                "direct_next_campaign",
                {
                    "campaign_id": campaign.id,
                    "direction": direction,
                    "signal_ids": [signal_id],
                },
            )
        else:
            assert len(calls) == 2 and "queued for next batch" in message["content"][0]["content"]
            name, args = (
                "write_report",
                {"text": "Queued the next scene. Hold budgets while reporting is incomplete."},
            )
        return httpx.Response(
            200, json={"content": [{"type": "tool_use", "id": str(len(calls)), "name": name, "input": args}]}
        )

    with httpx.Client(transport=httpx.MockTransport(reviewer)) as client:
        for _ in range(2):
            jobs.weekly_cycle(db, settings, client, today, lambda label, callback: callback())
    assert len(calls) == 2 and campaign.brief["next_trend_direction"]["direction"] == direction
    with pytest.raises(ValueError, match="reporting issues"):
        research.dispatch(db, settings, "propose_experiment", {}, today)
