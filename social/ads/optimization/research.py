"""Bounded weekly research. Only deterministic services can change a budget."""

import json
from datetime import timedelta
from importlib.resources import files

from sqlalchemy import select

from social.db import uid
from social.facts import headline
from social.models import Control, FactSheet, MediaCampaign, Post
from social.reporting import usage
from social.reporting.analytics import published_with_metrics

from .. import targeting
from ..audiences import AUDIENCES, EMPHASES
from ..data import locked_policy, policy
from ..models import AdCreative, AdExperiment, AdLine, AdReport
from ..switches import AGENT_TOOLS, on
from . import advice, ideas, winners
from .allocation import monday, plan_week
from .experiments import (
    ExperimentInput,
    audience_playbooks,
    conclude,
    playbook,
    propose_experiment,
    propose_playbook,
    request_variants,
    style,
    tested,
)
from .review import ReviewInput, allocation_plan, convention_calendar, save_review
from .trends import recent_signals


def allocation_instructions():
    """Load the same reviewed system prompt in a checkout and an installed wheel."""
    return files("social.prompts.ads").joinpath("ad_allocation.md").read_text(encoding="utf-8")


def tool(name, description, properties=None, required=()):
    return dict(
        name=name,
        description=description,
        input_schema={
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
    )


TOOLS = [
    tool(
        "get_allocation_plan", "Read saved policy, health, posterior estimates and eligible weekly proposals."
    ),
    tool("get_convention_calendar", "Read the next 14 days of organizer listings and venue flight plans."),
    tool("get_performance", "Read paid campaign and organic style results for the week."),
    tool("get_trend_signals", "Read recent observed trends."),
    tool(
        "get_playbook",
        "Read human-approved style guidance for a platform. Give an audience to include the guidance "
        "proven with that audience.",
        {"platform": {"type": "string"}, "audience": {"type": "string"}},
        ["platform"],
    ),
    dict(name="queue_trend_draft", description="Create an original paid-only Studio image or video outside any campaign, "
         "grounded in recent signal IDs. Returns its durable media job.", input_schema=ideas.IndependentIdea.model_json_schema()),
    dict(name="direct_next_campaign", description="Specify a scene for the next batch of an enabled campaign using "
         "recent signal IDs. The reviewed brief and normal cadence still apply.", input_schema=ideas.CampaignDirection.model_json_schema()),
    dict(
        name="propose_experiment",
        description="Reserve two equal test arms with one change: a style tag, or the audience, location, "
        "placement or schedule of the variant's test line. copy_brief tells the ad writer how the variant's copy "
        "carries out that change. For a visual test, generate_visual can commission new media. With platform "
        "set to google, chatgpt or reddit, each arm's ad is made there from the social source post, and the test "
        "changes its wording (emphasis, angle, hook, tone, length, cta) or its line's audience, location, "
        "placement or schedule.",
        input_schema=ExperimentInput.model_json_schema(),
    ),
    *[
        tool(name, desc, {"id": {"type": "string"}}, ["id"])
        for name, desc in [
            ("request_variants", "Generate and check two ad-only Studio drafts."),
            ("conclude_experiment", "Apply the fixed Bayesian stop rule."),
            ("propose_playbook_change", "Propose a winning style for human review."),
            ("promote_experiment", "Carry a winning experiment into core lines. A winning audience, location, "
             "placement or schedule keeps its test line running as a core line, if the core budget has room and no "
             "core line reaches the same people the same way. A winning ad is added to the platform's core lines "
             "for its audience, then reviewed, placed and started. Returns what was done, or why not yet."),
        ]
    ],
    tool(
        "get_platform_targeting",
        "Read what a platform's registered lines target as the platform reports it, the saved and custom "
        "audiences its ad account already holds, and whether Studio can create test lines there. Each line's "
        "targets say who and where it reaches, where its ads show and when they run. Every platform with ad "
        "lines; Studio creates test lines only where can_create_lines is true.",
        {"platform": {"type": "string"}},
        ["platform"],
    ),
    tool(
        "find_targeting",
        "Search a platform's own targeting options and get refs for create_test_line. kind is location or "
        "another kind get_platform_targeting lists under search_kinds. LinkedIn's job_function, seniority "
        "and company_size are short lists: an empty query returns all of them.",
        {"platform": {"type": "string"}, "kind": {"type": "string"}, "query": {"type": "string"}},
        ["platform", "kind", "query"],
    ),
    dict(
        name="create_test_line",
        description="Create one paused test line on Meta, LinkedIn, X, TikTok, Pinterest, Google Ads, ChatGPT Ads or Reddit for an "
        "experiment arm: a copy of a "
        "registered line with who it reaches or where replaced. With nothing replaced it is an exact copy, "
        "for a test of the ad itself. Call it once for each arm, with arm set to control and then variant. "
        "A person turns the line on before it can run.",
        input_schema=targeting.LineSpec.model_json_schema(),
    ),
    dict(
        name="recommend_targeting",
        description="Ask an administrator to set up targeting Studio can't create itself, so a later review can "
        "test it: a custom audience in the ad account (a customer or company list, website visitors, a "
        "lookalike), or a test line on a platform where create_test_line can't make one. Where "
        "create_test_line can make the line, use that instead. Asking again for the same name returns the "
        "first request.",
        input_schema=advice.Advice.model_json_schema(),
    ),
    dict(
        name="write_report",
        description="Finish this review, selecting exact proposals and recording holds.",
        input_schema=ReviewInput.model_json_schema(),
    ),
]


def performance(db, today):
    report = db.get(AdReport, monday(today))
    posts = []
    for p, m in db.execute(
        published_with_metrics()
        .order_by(None)
        .where(Post.dry_run.is_(False))
        .order_by(Post.published_at.desc())
        .limit(300)
    ):
        if m and not m.simulated:
            posts.append(
                {
                    "id": p.id,
                    "platform": p.platform,
                    "campaign": p.campaign,
                    "tags": style(db, p),
                    "metrics": m.metrics,
                }
            )
    tests = [
        {
            "id": e.id,
            "status": e.status,
            "platform": e.platform,
            "source": e.source_id,
            "hypothesis": e.hypothesis,
            "tests": tested(e),
            "audience": e.control.get("audience", "general"),
            "change": {k: v for k, v in e.variant.items() if e.control.get(k) != v},
            "from": {k: e.control.get(k) for k, v in e.variant.items() if e.control.get(k) != v and k != "copy_brief"},
            "result": e.result,
            "promoted": e.arms.get("promoted") or None,
            "retest_due": e.status in {"winner", "retired"} and today >= e.starts + timedelta(days=90),
        }
        for e in db.scalars(select(AdExperiment).order_by(AdExperiment.starts.desc()).limit(100))
    ]
    from ..data import campaign_names
    from .allocation import totals

    paid_lines = []
    for line in db.scalars(select(AdLine).where(AdLine.deleted_at.is_(None))):
        observed = totals(db, line, today - timedelta(days=28), today - timedelta(days=1))
        website = observed["website_clicks"]
        observed.update(
            # Website clicks measure how well the ads do; clicks of every kind are context.
            website_click_rate=website / observed["website_impressions"]
            if website is not None and observed["website_impressions"] else None,
            cost_per_website_click_cents=observed["website_spend"] / website if website else None,
            ctr=observed["clicks"] / observed["impressions"] if observed["impressions"] else None,
            cpm_cents=1000 * observed["spend"] / observed["impressions"] if observed["impressions"] else None,
            cpc_cents=observed["spend"] / observed["clicks"] if observed["clicks"] else None,
        )
        creatives = list(
            db.scalars(select(AdCreative).where(AdCreative.line_id == line.id, AdCreative.remote_id != ""))
        )
        paid_lines.append(
            {
                "line": line.id,
                "platform": line.platform,
                "pool": line.pool,
                "campaigns": campaign_names(db, line.campaign_ids),
                "audience": line.audience,
                "location": line.location,
                # The platform's own account of the line's targeting, where Studio reads it.
                "targets": (line.targeting or {}).get("summary"),
                "daily_cents": line.daily_cents if line.active else 0,
                "event_id": line.event_id,
                "metrics": observed,
                "creatives": [
                    {
                        "post": c.post_id,
                        "tags": style(db, ad),
                        "copy": ad.caption,
                        "headline": headline(ad.parts),
                        "review": c.evidence.get("delivery_state"),
                    }
                    for c in creatives
                    for ad in [db.get(Post, c.post_id)]
                ],
                "attribution": "line-level aggregate",
            }
        )
    from ..reporting.insights import campaigns

    # The same 28 days, added up by who the lines target and where.
    targeting = {
        field: [
            {"value": g["key"] if field == "audience" else g["name"] if g["key"] else "",
             "lines": g["lines"], "spend": g["spend"], "impressions": g["impressions"],
             "website_clicks": g["website_clicks"], "website_click_rate": g["website_click_rate"],
             "cost_per_website_click_cents": g["cost_per_website_click"],
             "clicks": g["clicks"], "ctr": g["ctr"], "qualified_leads": g["leads"], "qualified_cpa_cents": g["cpl"]}
            for g in groups
        ]
        for field, groups in campaigns(db, policy(db), today, 28)["targeting"].items()
    }
    return {
        "paid": {k: v for k, v in report.data.items() if k not in {"allocation_review", "reviewed_decisions"}}
        if report
        else {},
        "paid_lines": paid_lines,
        "paid_by_targeting": targeting,
        "organic": posts,
        "experiments": tests,
    }


def offered_tools(db):
    """The tools administrators leave on for the weekly review."""
    return [t for t in TOOLS if not (key := AGENT_TOOLS.get(t["name"])) or on(db, key)]


def dispatch(db, settings, name, args, today, client=None):
    if (key := AGENT_TOOLS.get(name)) and not on(db, key):
        if name == "create_test_line":
            return {"status": "not_created", "reason": "Administrators have turned off creating test lines. "
                    "Say in the report which test line the operator must create."}
        raise ValueError("An administrator has turned this off.")
    if name == "get_allocation_plan":
        return allocation_plan(db, today)
    if name == "get_platform_targeting":
        try:
            found = targeting.overview(db, settings, args["platform"], today)
        except ValueError as exc:  # Another platform: the agent reads why, and asks an administrator for the line.
            found = {"can_create_lines": False, "why_not": str(exc)}
        # What the review asked an administrator to set up here, and what has come of it.
        return found | {"recommended": advice.listing(db, args["platform"])}
    if name == "recommend_targeting":
        # Why it wasn't recorded is the agent's to act on, so it is returned, not raised.
        try:
            row = advice.recommend(db, advice.Advice.model_validate(args), "weekly-agent")
        except ValueError as exc:
            return {"status": "not_recorded", "reason": str(exc)[:600]}
        told = next(item for item in advice.listing(db, row.platform) if item["id"] == row.id)
        if row.kind == "line" and targeting.network_of(row.platform) in targeting.CREATES and (
                targeting.overview(db, settings, row.platform, today)["can_create_lines"]):
            told["note"] = ("Studio can create test lines on this platform. Use create_test_line unless the "
                            "targeting needs something it can't set.")
        return told
    if name in {"find_targeting", "create_test_line"} and (client is None or not settings.ads_enabled):
        raise ValueError("Ad platform access is off.")
    if name == "find_targeting":
        try:
            found = targeting.search(db, settings, client, args["platform"], args["kind"], args.get("query", ""))
        except ValueError as exc:
            return {"options": [], "problem": str(exc)[:300]}
        return {"options": [{"ref": t.id, "kind": t.kind, "name": t.name, "detail": t.detail, "people": t.size}
                            for t in found]}
    if name == "create_test_line":
        # The reason a line wasn't made is the agent's to report, so it is returned, not raised.
        try:
            if allocation_plan(db, today)["data_health"]["status"] != "ok":
                raise ValueError("Resolve reporting issues before creating test lines.")
            made = targeting.create_line(db, settings, client, targeting.LineSpec.model_validate(args),
                                         "weekly-agent", today)
        except ValueError as exc:
            return {"status": "not_created", "reason": str(exc)[:600]}
        waits = ("Created paused. Studio turns it on once it is planned for an experiment."
                 if on(db, "line_on") else
                 "Created paused. A person turns it on under Advertising lines before it can carry an experiment arm.")
        return {"status": made.state, "line": made.line_id, "name": made.plan.get("name"),
                "targets": made.plan.get("summary"), "next": made.detail or waits}
    if name == "get_convention_calendar":
        return convention_calendar(db, today)
    if name == "get_performance":
        return performance(db, today)
    if name == "get_trend_signals":
        return recent_signals(db, today)
    if name in {"queue_trend_draft", "direct_next_campaign"}:
        state = locked_policy(db)
        if state.killed or db.get(Control, 1).killed:
            raise ValueError("Studio or Ads automation is paused.")
        if name == "direct_next_campaign":
            return {"status": ideas.direct_campaign(db, ideas.CampaignDirection.model_validate(args), today)}
        job = ideas.independent_draft(db, settings, ideas.IndependentIdea.model_validate(args), today)
        return {"media_job_id": job.id, "status": job.state, "post_id": job.post_id}
    if name == "get_playbook":
        return playbook(db, args["platform"], args.get("audience", ""))
    if name in {"propose_experiment", "request_variants", "conclude_experiment", "propose_playbook_change",
                "promote_experiment"}:
        locked_policy(db)
        if allocation_plan(db, today)["data_health"]["status"] != "ok":
            raise ValueError("Resolve reporting issues before making experiment changes.")
    if name == "propose_experiment":
        return {"id": propose_experiment(db, ExperimentInput.model_validate(args), today, "weekly-agent", settings=settings).id}
    if name in {"request_variants", "conclude_experiment", "propose_playbook_change", "promote_experiment"}:
        row = db.get(AdExperiment, args["id"])
        if not row:
            raise ValueError("Experiment not found.")
        if name == "promote_experiment":
            # Why it wasn't carried over is the agent's to report, so it is returned, not raised.
            try:
                return {"status": "promoted"} | winners.promote(db, settings, client, row, "weekly-agent", today)
            except ValueError as exc:
                db.rollback()
                return {"status": "not_promoted", "reason": str(exc)[:600]}
        if name == "request_variants":
            return request_variants(db, settings, row).arms
        if name == "conclude_experiment":
            return conclude(db, row, today).result
        return {"revision": propose_playbook(db, row).id}
    raise ValueError("Unknown research tool.")


def weekly_agent(db, settings, client, today):
    report = plan_week(db, today)
    run_id = uid()
    report.data = report.data | {"reviewed_decisions": {}, "review_run_id": run_id, "allocation_review": None}
    report.narrative = ""
    plan = allocation_plan(db, today)
    calendar = convention_calendar(db, today)
    offered = {a["decision_id"]: [a["from"], a["to"]] for a in plan["actions"] if a["eligible_for_review"]}
    db.commit()  # Release the shared rollout lock before the model's network calls.
    signals = recent_signals(db, today)
    if (settings.ai_mode != "live" or not settings.ads_agent_enabled
            or (plan["data_health"]["status"] == "frozen" and not signals)):
        count = len(calendar["events"])
        summary = (
            f"The planner found {len(offered)} proposed budget {'change' if len(offered) == 1 else 'changes'} "
            f"and {count} upcoming {'convention' if count == 1 else 'conventions'}. "
            + report.data.get("issue", "Weekly allocations are available for review.")
        )
        save_review(db, today, ReviewInput(text=summary), calendar, {}, live=False, run_id=run_id)
        db.commit()
        return report
    token = settings.anthropic_api_key.get_secret_value()
    if not token:
        raise ValueError("Connect Studio's Anthropic API key.")
    domains = [v.strip() for v in settings.ads_web_domains.split(",") if v.strip()]
    allowed = offered_tools(db)
    tools = list(allowed)
    if domains:
        tools.append(dict(type="web_search_20260318", name="web_search", max_uses=3, allowed_domains=domains))
    facts = db.scalar(select(FactSheet).order_by(FactSheet.created_at.desc()).limit(1))
    from social.config import PLATFORMS

    stable = {
        "facts": facts.document if facts else {},
        "trend_signals": signals,
        "recent_generated_ideas": [
            {"job_id": j.id, "post_id": j.post_id, "platform": j.platform, "campaign_id": j.campaign_id,
             "state": j.state, "direction": j.brief["trend_idea"]["direction"]}
            for j in ideas.recent_jobs(db)
        ],
        "enabled_campaigns": [
            {"id": c.id, "name": c.name, "brief": c.brief.get("prompt"), "product": c.brief.get("product"),
             "operation": c.brief.get("operation"), "platforms": c.brief.get("platforms"),
             "pending_direction": c.brief.get("next_trend_direction"),
             "previous_direction": c.brief.get("last_trend_direction")}
            for c in db.scalars(select(MediaCampaign).where(MediaCampaign.enabled.is_(True)).order_by(MediaCampaign.id))
        ],
        "approved_playbooks": {p: playbook(db, p) for p in PLATFORMS},
        # Guidance proven with one audience only, and what each audience's ads lean into by default.
        "audience_playbooks": {p: found for p in PLATFORMS if (found := audience_playbooks(db, p))},
        "audiences": AUDIENCES,
        "emphases": EMPHASES,
        # Targeting earlier reviews asked an administrator to set up, and whether it is ready to test.
        "recommended_targeting": advice.listing(db),
    }
    system = [
        {
            "type": "text",
            "text": allocation_instructions(),
            "cache_control": {"type": "ephemeral"},
        }
    ]
    messages = [
        {
            "role": "user",
            "content": json.dumps(
                {
                    "review_date": str(today),
                    "studio_context": stable,
                    "allocation_plan": plan,
                    "seasonality_calendar": calendar,
                },
                default=str,
            ),
        }
    ]
    calls = 0
    searches = 0
    for _ in range(10):
        payload = dict(
            model=settings.ads_agent_model,
            max_tokens=64000,
            thinking={"type": "adaptive"},
            output_config={"effort": "xhigh"},
            tools=tools,
            system=system,
            messages=messages,
        )
        response = client.post(
            "https://api.anthropic.com/v1/messages",
            json=payload,
            headers={"x-api-key": token, "anthropic-version": settings.anthropic_api_version},
            timeout=settings.ai_timeout_seconds,
        )
        if not response.is_success:
            raise ValueError(f"Weekly Claude research returned HTTP {response.status_code}.")
        data = response.json()
        usage.record_tokens(
            "anthropic", "ads_weekly", data.get("model", settings.ads_agent_model), data.get("usage", {})
        )
        usage.flush(db)
        blocks = data["content"]
        searches += sum(b.get("type") == "server_tool_use" and b.get("name") == "web_search" for b in blocks)
        if domains:
            tools = list(allowed)
            if searches < 3:
                tools.append(
                    dict(
                        type="web_search_20260318",
                        name="web_search",
                        max_uses=3 - searches,
                        allowed_domains=domains,
                    )
                )
        messages.append({"role": "assistant", "content": blocks})
        results = []
        for b in blocks:
            if b["type"] != "tool_use":
                continue
            calls += 1
            if calls > 24:
                raise ValueError("Weekly research tool limit reached.")
            try:
                if b["name"] == "write_report":
                    save_review(
                        db,
                        today,
                        ReviewInput.model_validate(b["input"]),
                        calendar,
                        offered,
                        live=True,
                        run_id=run_id,
                    )
                    db.commit()
                    return report
                value = dispatch(db, settings, b["name"], b["input"], today, client)
                db.commit()
                results.append(
                    {"type": "tool_result", "tool_use_id": b["id"], "content": json.dumps(value, default=str)}
                )
            except (ValueError, KeyError, TypeError):
                db.rollback()
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": b["id"],
                        "is_error": True,
                        "content": "Check the tool schema, current eligible IDs, data health and the 150-word summary limit.",
                    }
                )
        if results:
            messages.append({"role": "user", "content": results})
        elif data.get("stop_reason") == "end_turn":
            raise ValueError("Weekly research ended without submitting a valid allocation review.")
        elif data.get("stop_reason") != "pause_turn":
            raise ValueError("Weekly research stopped before completing its report.")
    raise ValueError("Weekly research turn limit reached.")
