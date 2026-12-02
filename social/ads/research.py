"""Bounded weekly research. Only deterministic services can change a budget."""

import json
import sysconfig
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from .. import usage
from ..analytics import published_with_metrics
from ..db import uid
from ..facts import headline
from ..models import Account, FactSheet, Post
from ..security import Vault
from .allocation import monday, plan_week
from .data import audit, locked_policy
from .events import signal_id
from .experiments import (
    ExperimentInput,
    conclude,
    playbook,
    propose_experiment,
    propose_playbook,
    request_variants,
    style,
)
from .models import AdCreative, AdExperiment, AdLine, AdReport, AdSignal
from .review import ReviewInput, allocation_plan, convention_calendar, save_review


def allocation_instructions():
    root = Path(__file__).resolve().parents[2]
    for path in (
        root / "ad_allocation.md",
        root / "share/tudelu-social/ad_allocation.md",
        Path(sysconfig.get_path("data")) / "share/tudelu-social/ad_allocation.md",
    ):
        if path.is_file():
            return path.read_text(encoding="utf-8")
    raise ValueError("The installed application is missing ad_allocation.md.")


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
        "get_playbook", "Read human-approved style guidance.", {"platform": {"type": "string"}}, ["platform"]
    ),
    dict(
        name="propose_experiment",
        description="Reserve two equal test arms with one changed style tag. copy_brief tells the ad "
        "writer how the variant's copy carries out that change.",
        input_schema=ExperimentInput.model_json_schema(),
    ),
    *[
        tool(name, desc, {"id": {"type": "string"}}, ["id"])
        for name, desc in [
            ("request_variants", "Generate and check two ad-only Studio drafts."),
            ("conclude_experiment", "Apply the fixed Bayesian stop rule."),
            ("propose_playbook_change", "Propose a winning style for human review."),
        ]
    ],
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
            "change": {k: v for k, v in e.variant.items() if e.control.get(k) != v},
            "result": e.result,
            "retest_due": e.status in {"winner", "retired"} and today >= e.starts + timedelta(days=90),
        }
        for e in db.scalars(select(AdExperiment).order_by(AdExperiment.starts.desc()).limit(100))
    ]
    from ..models import MediaCampaign
    from .allocation import totals

    paid_lines = []
    for line in db.scalars(select(AdLine)):
        observed = totals(db, line, today - timedelta(days=28), today - timedelta(days=1))
        observed.update(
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
                "campaign": db.get(MediaCampaign, line.campaign_id).name,
                "location": line.location,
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
    return {
        "paid": {k: v for k, v in report.data.items() if k not in {"allocation_review", "reviewed_decisions"}}
        if report
        else {},
        "paid_lines": paid_lines,
        "organic": posts,
        "experiments": tests,
    }


def record_signal(db, source, value, day):
    db.merge(AdSignal(id=signal_id(source, value), source=source, signal=value[:1500], observed=day))


def trends(db, settings, client, today):
    for platform in ("pinterest", "x"):
        account = db.get(Account, platform)
        saved = Vault(settings).decrypt(account.credentials) if account and account.credentials else {}
        token = saved.get("access_token")
        if platform == "pinterest":
            token = settings.ads_pinterest_token.get_secret_value() or token
            url = f"https://api.pinterest.com/{settings.ads_pinterest_version}/trends/keywords/US/top/growing"
            params = {"limit": 20}
        else:
            url = "https://api.x.com/2/trends/by/woeid/23424977"
            params = {"max_trends": 20}
        if not token:
            continue
        r = client.get(url, params=params, headers={"Authorization": "Bearer " + token})
        if r.is_success:
            data = r.json()
            for v in data.get("trends", data.get("data", [])):
                title = v.get("keyword") or v.get("trend_name")
                if title:
                    record_signal(db, platform, title, today)
        else:
            audit(db, "worker", "trend_read_failed", platform, {"http": r.status_code})


def dispatch(db, settings, name, args, today):
    if name == "get_allocation_plan":
        return allocation_plan(db, today)
    if name == "get_convention_calendar":
        return convention_calendar(db, today)
    if name == "get_performance":
        return performance(db, today)
    if name == "get_trend_signals":
        return [
            {"source": s.source, "signal": s.signal}
            for s in db.scalars(
                select(AdSignal)
                .where(AdSignal.observed >= today - timedelta(days=30))
                .order_by(AdSignal.observed.desc())
                .limit(100)
            )
        ]
    if name == "get_playbook":
        return playbook(db, args["platform"])
    if name in {"propose_experiment", "request_variants", "conclude_experiment", "propose_playbook_change"}:
        locked_policy(db)
        if allocation_plan(db, today)["data_health"]["status"] != "ok":
            raise ValueError("Resolve reporting issues before making experiment changes.")
    if name == "propose_experiment":
        return {"id": propose_experiment(db, ExperimentInput.model_validate(args), today, "weekly-agent").id}
    if name in {"request_variants", "conclude_experiment", "propose_playbook_change"}:
        row = db.get(AdExperiment, args["id"])
        if not row:
            raise ValueError("Experiment not found.")
        if name == "request_variants":
            return request_variants(db, settings, row).arms
        if name == "conclude_experiment":
            return conclude(db, row, today).result
        return {"revision": propose_playbook(db, row).id}
    raise ValueError("Unknown research tool.")


def weekly_agent(db, settings, client, today):
    report = plan_week(db, today, target_cents=settings.ads_target_cpa_cents)
    run_id = uid()
    report.data = report.data | {"reviewed_decisions": {}, "review_run_id": run_id, "allocation_review": None}
    report.narrative = ""
    plan = allocation_plan(db, today)
    calendar = convention_calendar(db, today)
    offered = {a["decision_id"]: [a["from"], a["to"]] for a in plan["actions"] if a["eligible_for_review"]}
    db.commit()  # Release the shared rollout lock before the model's network calls.
    if settings.ai_mode != "live" or not settings.ads_agent_enabled or plan["data_health"]["status"] == "frozen":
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
    tools = list(TOOLS)
    if domains:
        tools.append(dict(type="web_search_20260318", name="web_search", max_uses=3, allowed_domains=domains))
    facts = db.scalar(select(FactSheet).order_by(FactSheet.created_at.desc()).limit(1))
    from ..config import PLATFORMS

    stable = {
        "facts": facts.document if facts else {},
        "approved_playbooks": {p: playbook(db, p) for p in PLATFORMS},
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
            tools = list(TOOLS)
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
                value = dispatch(db, settings, b["name"], b["input"], today)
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
