"""Ads workspace. Uses Studio authentication, CSRF, DB sessions and shared templates."""

import json
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import select

from ..config import PLATFORMS
from ..connections import ready, x_ads_allowed, x_ads_grant
from ..db import now
from ..models import MediaCampaign, Post
from ..post_views import STUDIO_REVIEW_STATES, studio_review_url
from ..storage import load_assets
from . import (
    ad_results,
    advice,
    allocation,
    automatic,
    autopilot,
    creative,
    crm,
    events,
    experiments,
    flights,
    jobs,
    line_status,
    research,
    review_view,
    switches,
    targeting,
)
from .audiences import AUDIENCES, EMPHASES
from .data import (
    LeadBatch,
    LineInput,
    PolicyInput,
    audit,
    delete_line,
    import_leads,
    locked_policy,
    policy,
    register,
    set_line_campaigns,
    set_line_targeting,
    set_policy,
    tracking,
)
from .ideas import recent_jobs
from .models import (
    AdAccountSync,
    AdAudit,
    AdAuthorization,
    AdCreative,
    AdDecision,
    AdEvent,
    AdExperiment,
    AdLine,
    AdLineRequest,
    AdPlaybook,
    AdReport,
    AdTarget,
    PostPromotion,
    PromotionRule,
)
from .platforms import AD_OAUTH, AD_PLATFORMS, PAID_ONLY
from .promotion_content import promotion_queue, recent_groups
from .providers import AdsAPI
from .trends import recent_signals, record_signal

# Each tab is one page of the Ads Optimizer, opened from the side menu.
TABS = {
    "overview": "Overview",
    "budgets": "Weekly budgets", "monthly": "Monthly budget",
    "campaigns": "Ad campaigns", "promotions": "Promotions", "report": "Ad report", "downloads": "Downloads",
    "pending": "Pending promotions", "automatic": "Automatic promotion", "creative": "Ad drafts",
    "experiments": "Experiments", "events": "Events",
    "lines": "Advertising lines", "automation": "Automation", "connections": "Connections & CRM",
    "guide": "How it works", "activity": "Activity log",
}
# Pages of their own that sit in the Ads Optimizer's side menu.
PAGES = {"conventions": ("/admin/conventions", "Convention ads"), "usage": ("/admin/usage", "Usage & costs")}
MENU = (
    ("", ("overview",)),
    ("Budgets", ("budgets", "monthly")),
    ("Results", ("campaigns", "promotions", "report", "downloads")),
    ("Promote", ("pending", "automatic", "creative", "experiments", "events", "conventions")),
    ("Setup", ("lines", "automation", "connections", "guide", "activity", "usage")),
)
# Tabs that were renamed keep their old address.
ALIASES = {"reporting": "lines"}


def tab_of(name):
    name = ALIASES.get(name, name)
    return name if name in TABS else "overview"


def required(db, model, key):
    row = db.get(model, key)
    if row is None or (model is AdLine and row.deleted_at is not None):
        raise ValueError("This Ads workspace record could not be found.")
    return row


# Activity log wording for the recorded action codes.
ACTIONS = {
    "delete_line": "Advertising line deleted from Studio",
    "line_campaigns": "Line campaigns changed",
    "line_targeting": "Line audience or location changed",
    "line_create_claim": "Test line sent to the ad platform",
    "line_created": "Test line created, paused",
    "line_create_refused": "Test line refused by the ad platform",
    "line_create_unverified": "Test line unconfirmed",
    "line_on_claim": "Line turn-on sent",
    "line_on": "Line turned on",
    "line_on_unverified": "Line turn-on unconfirmed",
    "line_off_claim": "Line turn-off sent",
    "line_off": "Line turned off",
    "line_off_unverified": "Line turn-off unconfirmed",
    "switch_on": "Automation switch turned on",
    "switch_off": "Automation switch turned off",
    "switches_all_on": "Every automation switch turned on",
    "switches_all_off": "Every automation switch turned off",
    "ad_start_claim": "Experiment ad start sent",
    "ad_started": "Experiment ad started",
    "ad_start_unverified": "Experiment ad start unconfirmed",
    "ad_media_sent": "Ad media sent to LinkedIn",
    "targeting_advised": "Targeting recommended for you to set up",
    "targeting_advice_added": "Recommended targeting set up",
    "targeting_advice_dismissed": "Recommended targeting dismissed",
    "allocation_review": "Weekly review saved",
    "budget_claim": "Budget change sent",
    "budget_unverified": "Budget change unconfirmed",
    "creative_claim": "Creative sent to provider",
    "creative_proposed": "Creative proposed",
    "creative_readback": "Creative confirmed",
    "creative_reconciled": "Creative reconciled",
    "creative_review": "Creative reviewed for paid use",
    "start_meta": "Meta ad started",
    "pause_meta": "Meta ad paused",
    "meta_ad_status": "Meta delivery status confirmed",
    "meta_status_unconfirmed": "Meta delivery change unconfirmed",
    "creative_unverified": "Creative unconfirmed",
    "crm_import": "CRM leads imported",
    "crm_qualification": "CRM qualification updated",
    "daily": "Daily reporting run",
    "declined": "Proposal declined",
    "event_draft": "Event draft created",
    "event_stage_claim": "Event placement sent",
    "event_stage_unverified": "Event placement unconfirmed",
    "event_staged": "Event placement confirmed",
    "experiment_proposed": "Experiment proposed",
    "flight_pause_claim": "Flight pause sent",
    "flight_pause_verified": "Flight pause confirmed",
    "human_comparison": "Your budget recorded",
    "pause_proposed": "Pause proposed",
    "playbook_approved": "Style guidance approved",
    "policy": "Budget controls saved",
    "readback": "Provider budget read back",
    "register": "Advertising line registered",
    "resume": "Ad changes resumed",
    "split_bound": "Experiment started",
    "stop": "Ad changes stopped",
    "trend_read_failed": "Trend source unavailable",
    "weekly_report": "Weekly report completed",
}


def action_label(code):
    if code.startswith("event_") and code not in ACTIONS:
        return "Event " + code.removeprefix("event_").replace("_", " ")
    return ACTIONS.get(code, code.replace("_", " ").capitalize())


def mature_results(report, lag_days):
    """Account totals for the 28 mature days the week's proposals were computed from."""
    stats = (report.data.get("stats") or {}) if report else {}
    if not stats:
        return None
    total = {k: sum(s.get(k, 0) for s in stats.values()) for k in ("spend", "leads", "impressions", "clicks")}
    end = date.fromisoformat(report.data["as_of"]) - timedelta(days=lag_days + 1)
    return total | {
        "start": end - timedelta(days=27),
        "end": end,
        "cpa_cents": total["spend"] / total["leads"] if total["leads"] else None,
        "leads_per_100": 10000 * total["leads"] / total["spend"] if total["spend"] else None,
        "ctr": total["clicks"] / total["impressions"] if total["impressions"] else None,
    }


def report_filters(query):
    """The Promotions tab's filters from the page address. Anything unexpected means no filter."""
    from .insights import NETWORK_LABELS

    query = query or {}
    return {
        "network": query.get("platform", "") if query.get("platform") in NETWORK_LABELS else "",
        "status": "running" if query.get("status") == "running" else "",
        "source": query.get("source", "") if query.get("source") in {"studio", "other"} else "",
        "show_all": query.get("all") == "1",
    }


def view_options(query):
    """The metric a chart or the content grid shows, the platform it's sorted by and whether every figure is open."""
    query = query or {}
    return {"metric": str(query.get("metric", ""))[:40], "sort": str(query.get("sort", ""))[:20],
            "expand": query.get("expand") == "1"}


def dashboard(db, settings, tab="overview", days=None, line=None, filters=None):
    from . import insights
    from .allocation import monday
    from .review import allocation_plan, convention_calendar

    today = now().date()
    state = policy(db)
    report = db.scalar(select(AdReport).order_by(AdReport.week.desc()).limit(1))
    plan = allocation_plan(db, today) if tab in {"budgets", "monthly", "guide"} else {}
    campaigns = db.scalars(select(MediaCampaign).order_by(MediaCampaign.name)).all()
    lines = db.scalars(select(AdLine).where(AdLine.deleted_at.is_(None)).order_by(AdLine.platform, AdLine.location)).all()
    registered = select(AdLine.id).where(AdLine.deleted_at.is_(None))
    # A deleted line keeps its history, so its results stay readable.
    selected = db.get(AdLine, line) if tab == "campaigns" and line else None
    studio_ads = {}
    candidate_groups = []
    options = view_options(filters)
    content = None
    if tab == "promotions":
        found = ad_results.report(db, state, today, insights.period(days), **report_filters(filters))
        content = found | {"matrix": ad_results.content_matrix(found["content"], options["metric"], options["sort"]),
                           "expand": options["expand"]}
    summary_report = None
    if tab == "report":
        from . import summary

        summary_report = summary.build(db, state, today, *summary.period_of(filters, today))
    if tab == "creative":
        drafts = db.scalars(
            select(Post).where(Post.ad_only.is_(True), Post.status != "deleted",
                               Post.style_tags["studio_ad"].as_boolean().is_(True),
                               Post.style_tags["automatic_promotion"].as_string().is_(None))
            .order_by(Post.created_at.desc())
        ).all()
        memberships = creative.campaign_membership(db, drafts)
        candidate_groups = creative.candidate_groups(db)
        keys, _ = ad_results.content_keys(db, drafts)
        for post in drafts:
            campaign_ids = memberships[post.id]
            matching = [line for line in lines if line.platform == post.platform and line.pool == "core"
                        and creative.carries(db, line, post, campaign_ids) and creative.audience_fits(line, post)]
            studio_ads.setdefault(keys[post.id], []).append((post, matching))
    promotions = recent_groups(db) if tab == "pending" else []
    linkedin_targets = {}
    li_rule = db.get(PromotionRule, "linkedin") if any(line.platform == "linkedin" for line in lines) else None
    linkedin_formats = {}
    if li_rule and (image_line := (li_rule.destination_options or {}).get("image_line_id")):
        linkedin_formats = {li_rule.line_id: "Video campaign", image_line: "Image campaign"}
    if li_rule and li_rule.enabled:
        for group in promotions:
            for job, _, _ in group["placements"]:
                if job.platform == "linkedin":
                    source = group["sources"][job.source_id]
                    linkedin_targets[job.id] = automatic.destination_for(li_rule, load_assets(db, source.asset_ids))[0]
    x_grant = x_ads_grant(db, settings) if tab == "connections" else {}
    return {
        "tabs": TABS,
        "tab": tab,
        # The Overview's figures; Monthly budget reads its pacing and Ad campaigns its networks.
        "insights": insights.overview(db, state, today, insights.period(days), options["metric"] or insights.DEFAULT_METRIC)
        if tab in {"overview", "monthly", "campaigns"}
        else None,
        # The Ad report: a general summary of the ad results for any dates, to read, print or save as a PDF.
        "summary": summary_report,
        "setup": insights.setup(db, settings, state, lines, today) if tab in {"overview", "guide"} else None,
        "campaign_results": insights.campaigns(db, state, today, insights.period(days)) if tab == "campaigns" else None,
        "campaign": insights.campaign(db, state, selected, today, insights.period(days)) if selected else None,
        "ad_results": content,
        "campaign_ads": db.execute(select(AdCreative, Post).join(Post, Post.id == AdCreative.post_id)
                                   .where(AdCreative.line_id == selected.id)
                                   .order_by(Post.created_at.desc()).limit(50)).all() if selected else [],
        "studio_ads": studio_ads,
        # Lines that promote a published post in place. A YouTube line takes a reviewed ad draft instead.
        "promotion_lines": [(source, line) for line in lines if line.platform in PLATFORMS
                            and line.platform not in PAID_ONLY and line.pool == "core"
                            and line.active and line.daily_cents > 0 for source in automatic.source_platforms(line)],
        "native_promotion_lines": {p: [line for line in lines if line.platform == p and line.pool == "core"
                                       and line.active and line.daily_cents > 0] for p in PAID_ONLY} if tab == "automatic" else {},
        "social_platforms": PLATFORMS,
        "promotion_rules": [(rule, automatic.destination_issue(db, settings, state, db.get(AdLine, rule.line_id),
                                                               rule.daily_cents, rule.platform) if rule.enabled else "")
                            for rule in db.scalars(select(PromotionRule).where(PromotionRule.line_id.in_(registered))
                                                   .order_by(PromotionRule.platform))]
                           if tab in {"automatic", "pending"} else [],
        "promotions": promotions,
        "linkedin_targets": linkedin_targets,
        "linkedin_formats": linkedin_formats,
        "queue": promotion_queue(db),
        "today": today,
        "yesterday": today - timedelta(days=1),
        "spend_start": today - timedelta(days=insights.period(days)),
        "rollout_from": state.started + timedelta(days=14) if state.started else None,
        "week": monday(today),
        "plan": plan,
        "actions": {a["decision_id"]: a for a in plan.get("actions", [])},
        "results": mature_results(report, state.lag_days),
        "campaign_names": {c.id: c.name for c in campaigns},
        "conventions": convention_calendar(db, today) if tab == "events" else {},
        "ad_platforms": AD_PLATFORMS,
        "network_labels": insights.NETWORK_LABELS | {"account": "Whole account"},
        "ad_connections": [
            (key, label, ready(settings, key), db.get(AdAuthorization, key))
            for key, label in AD_OAUTH.items() if key != "linkedin_ads"
        ],
        "chatgpt_key_set": bool(settings.openai_ads_api_key.get_secret_value()),
        "x_ready": ready(settings, "x"),
        "x_ads_read": x_ads_allowed(x_grant),
        "x_ads_write": x_ads_allowed(x_grant, write=True),
        "linkedin_ready": ready(settings, "linkedin_ads"),
        "linkedin_auth": db.get(AdAuthorization, "linkedin_ads"),
        "linkedin_static": bool(settings.ads_linkedin_token.get_secret_value()),
        "policy": state,
        "campaigns": campaigns,
        "lines": lines,
        "decisions": db.scalars(select(AdDecision).where(AdDecision.line_id.in_(registered)).order_by(AdDecision.week.desc()).limit(100)).all(),
        "report": report,
        # The latest weekly review in words: its analysis, and its recommendations apart from it.
        "weekly": review_view.view(db, report) if tab == "budgets" else None,
        "events": db.scalars(
            select(AdEvent).where(AdEvent.ends >= today).order_by(AdEvent.starts).limit(100)
        ).all() if tab == "events" else [],
        "candidate_groups": candidate_groups,
        "flights": events.event_flights(db, today) if tab == "events" else [],
        "experiments": db.scalars(select(AdExperiment).order_by(AdExperiment.starts.desc()).limit(100)).all() if tab in {"guide", "experiments"} else [],
        "playbook": db.scalars(select(AdPlaybook).order_by(AdPlaybook.id.desc()).limit(50)).all() if tab == "experiments" else [],
        "creatives": db.execute(select(AdCreative, Post.status).join(Post, Post.id == AdCreative.post_id)
                                .where(AdCreative.line_id.in_(registered)).limit(100)).all() if tab == "creative" else [],
        "audit": db.scalars(select(AdAudit).order_by(AdAudit.id.desc()).limit(60)).all() if tab == "activity" else [],
        "action_label": action_label,
        # What an experiment can change: the targeting of its test lines, or one thing about the ad.
        "test_tags": {"Who sees the ad and where": ["audience", "location"],
                      "The ad itself": sorted(experiments.STYLE_FIELDS - {"audience"})},
        "tested": experiments.tested,
        "targeting_test": experiments.targeting_test,
        "audiences": AUDIENCES,
        "emphases": EMPHASES,
        "locations": sorted({line.location for line in lines if line.location}),
        # What Meta and LinkedIn hold: each account's saved and custom audiences, and the lines Studio made there.
        "platform_audiences": db.scalars(
            select(AdTarget).where(AdTarget.kind.in_(targeting.ACCOUNT_KINDS))
            .order_by(AdTarget.network, AdTarget.kind.desc(), AdTarget.name).limit(200)
        ).all() if tab == "lines" else [],
        "audience_reads": db.scalars(
            select(AdAccountSync).where(AdAccountSync.network.in_(targeting.NETWORKS), AdAccountSync.audiences_at.is_not(None))
            .order_by(AdAccountSync.network, AdAccountSync.account)
        ).all() if tab == "lines" else [],
        "line_requests": db.scalars(
            select(AdLineRequest).order_by(AdLineRequest.created_at.desc()).limit(20)
        ).all() if tab == "lines" else [],
        # Targeting the weekly review asks a person to set up on an ad platform.
        "advice": advice.board(db, lines) if tab == "lines" else [],
        "turn_on": {line.id for line in lines if targeting.can_turn_on(db, line)} if tab in {"lines", "experiments"} else set(),
        # Lines a person turned off, or that stopped at a limit, which Studio can turn back on.
        "resumable": {line.id for line in lines if not line.active and line_status.can_resume(line)},
        "switchable": {line.id for line in lines if line_status.can_switch(line)},
        # What administrators let Studio do without a person.
        "switches": switches.grouped(db) if tab == "automation" else [],
        "auto": {switch.key: enabled for switch, enabled in switches.states(db)},
        "targeting_networks": targeting.NAMES,
        "trend_signals": recent_signals(db, today) if tab == "experiments" else [],
        "trend_jobs": recent_jobs(db) if tab == "experiments" else [],
    }


def install(app, settings, db_session, csrf):
    @app.get("/api/ads/advertisers/{network}")
    def advertiser_ids(network: str, db=Depends(db_session)):
        from .authorization import advertiser_token
        from .campaign_providers import ChatGPTAds

        if network != "chatgpt":
            raise HTTPException(404, "Unknown advertiser lookup.")
        with crm.client() as client:
            headers = {"Authorization": "Bearer " + advertiser_token(db, settings, client, network)}
            response = client.get(ChatGPTAds.base + "/ad_account", headers=headers)
            if response.is_success:
                row = response.json()
                return [{"account": row["id"], "name": row["name"], "currency": row["currency_code"]}]
        raise HTTPException(502, f"Advertiser lookup returned HTTP {response.status_code}.")

    @app.get("/api/ads/lines/{key}/tracking")
    def tracking_link(key: str, url: str, creative_id: str = "", db=Depends(db_session)):
        return {"url": tracking(required(db, AdLine, key), url, creative_id)}

    @app.get("/api/ads/reports/spending.csv", response_class=StreamingResponse)
    def download_spending(start: date, end: date):
        from .spending import spending_csv

        if start > end or end >= now().date():
            raise HTTPException(422, "Choose a date range that ends on or before yesterday and starts on or before its end.")
        return StreamingResponse(
            spending_csv(app.state.factory, start, end),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="tudelu-ad-spend_{start}_{end}.csv"'},
        )

    @app.get("/api/ads/reports/ads.csv", response_class=StreamingResponse)
    def download_ad_results(start: date, end: date):
        from .spending import ad_results_csv

        if start > end or end >= now().date():
            raise HTTPException(422, "Choose a date range that ends on or before yesterday and starts on or before its end.")
        return StreamingResponse(
            ad_results_csv(app.state.factory, start, end),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="tudelu-ad-results_{start}_{end}.csv"'},
        )

    @app.get("/api/ads/creatives/{key}/packet")
    def packet(key: str, db=Depends(db_session)):
        row = required(db, AdCreative, key)
        p = required(db, Post, row.post_id)
        line = required(db, AdLine, row.line_id)
        if row.status not in {"reviewed", "created_paused", "active"}:
            raise ValueError("Review this creative before preparing delivery.")
        from ..facts import content_digest
        from ..storage import load_assets

        assets = load_assets(db, p.asset_ids)
        if (
            None in assets or content_digest(p, assets) != row.evidence["digest"]
            or (not p.ad_only and not creative.eligible(db, p, now(), require_cta=not row.evidence.get("automatic_promotion")))
            or creative.paid_checks(db, p, line, assets)
        ):
            raise ValueError("Review the current post and media.")
        from .trafficking import flight as current_flight

        flight = current_flight(db, p, line) if p.ad_only else None
        console_fields = {}
        if line.platform in PAID_ONLY:
            from .console import material
            from .trafficking import destination

            prepared = material(db, p, assets)
            if not prepared["ready"] or row.evidence.get("review_mode") != "live":
                raise ValueError(prepared.get("issue", "Approve the current ad for console placement first."))
            console_fields = {"fields": prepared["fields"], "final_url": destination(db, p, line, row),
                              "console_url": prepared["console_url"], "source_post_id": p.style_tags.get("source_post_id"),
                              "ai_disclosure": p.ai_disclosure, "delivery_status": "manual_placement"}
        return {
            "creative": row.id,
            "platform": p.platform,
            "ad_only": p.ad_only,
            "campaign": p.campaign,
            ("campaign_id" if line.platform in {"google", "youtube", "microsoft", "chatgpt"} else "ad_group"): line.report_id,
            "account": line.account,
            "post_reference": creative.post_id(db, p),
            "caption": p.caption,
            "facts_id": p.facts_id,
            "assets": [
                {
                    "id": a.id,
                    "filename": a.original_name,
                    "checksum": a.checksum,
                    "media_url": f"/posts/{p.id}/media/{a.id}",
                }
                for a in assets
            ],
            "utm": {
                "utm_source": line.platform,
                "utm_medium": "paid_social",
                "utm_campaign": line.id,
                "utm_content": row.id,
            },
            "flight": flight,
            "delivery_status": "active" if row.status == "active" else "paused",
            "review": row.evidence,
            **console_fields,
        }

    @app.post("/forms/ads/{action}", dependencies=[Depends(csrf)])
    def form_action(action: str, request: Request, values=Depends(_form), db=Depends(db_session)):
        try:
            result = perform(db, settings, action, values, request)
            if isinstance(result, RedirectResponse):
                return result
            request.session["notice"] = str(result or "Ads workspace updated.")
            db.commit()
        except (ValueError, KeyError, TypeError) as exc:
            db.rollback()
            from pydantic import ValidationError

            if isinstance(exc, ValidationError):
                error = ", ".join(
                    ".".join(str(s) for s in e["loc"]) + " " + e["msg"]
                    for e in exc.errors(include_input=False)
                )
            elif isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError):
                error = str(exc)
            else:
                error = "Check the submitted fields."
            request.session["notice"] = "Could not complete the Ads action. " + error[:400]
        tab = ALIASES.get(values.get("tab"), values.get("tab"))
        return RedirectResponse("/admin/ads?tab=" + tab if tab in TABS else "/admin/ads", status_code=303)


def usd_cents(value):
    """A dollar amount typed in the form, as whole cents. Unreadable text is left for validation to report."""
    text = str(value).strip().replace(",", "").removeprefix("$")
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return text
    return str(int((amount * 100).to_integral_value(ROUND_HALF_UP))) if amount.is_finite() else text


def campaign_choice(f):
    """The campaigns ticked on a line form. All Studio campaigns is stored as an empty list."""
    if f.get("all_campaigns"):
        return []
    if not f.get("campaign_ids"):
        raise ValueError("Choose the Studio campaigns this line runs, or tick All Studio campaigns.")
    return f["campaign_ids"]


async def _form(request: Request):
    form = await request.form()
    values = dict(form)
    if "stage_choice" in form:
        values["stages"] = ",".join(form.getlist("stage_choice"))
    values["campaign_ids"] = form.getlist("campaign_ids")
    # Amounts are entered in dollars; the optimizer stores USD cents.
    for key in [k for k in values if k.startswith("usd_")]:
        values[key.removeprefix("usd_")] = usd_cents(values.pop(key))
    return values


def perform(db, settings, action, f, request):
    actor = request.state.actor
    today = now().date()
    key = f.get("id", "")
    with crm.client() as client:
        if action == "policy":
            values = {k: v for k, v in f.items() if k in PolicyInput.model_fields}
            # A target left empty means none: lines are then compared only with each other.
            values["target_cpa_cents"] = values.get("target_cpa_cents") or 0
            set_policy(db, PolicyInput.model_validate(values), actor, today)
        elif action == "stop":
            state = locked_policy(db)
            state.killed = f["stopped"] == "true"
            audit(db, actor, "stop" if state.killed else "resume", "ads")
        elif action == "line":
            row = register(
                db,
                LineInput.model_validate(
                    {k: v for k, v in f.items() if k in LineInput.model_fields and v != ""}
                    | {"campaign_ids": campaign_choice(f)}
                ),
                actor,
            )
            return "Registered line " + row.id
        elif action == "line_campaigns":
            set_line_campaigns(db, key, campaign_choice(f), actor)
            return "Line campaigns saved."
        elif action == "line_targeting":
            set_line_targeting(db, key, f.get("audience", "general"), f.get("location", ""), actor)
            return "Line audience and location saved. Ads written for this line from now on speak to that audience."
        elif action == "delete_line":
            delete_line(db, key, actor)
            return "Advertising line deleted from Studio."
        elif action == "audiences":
            if not settings.ads_enabled:
                raise ValueError("Enable ads reporting before reading audiences from the ad platforms.")
            problems = [p for found in targeting.accounts(db).values()
                        for p in targeting.sync_account(db, settings, found, client)]
            if not targeting.accounts(db):
                return "Register a Meta or LinkedIn line first. Studio reads the audiences of ad accounts with a line."
            return ("Audiences and line targeting read from Meta and LinkedIn." if not problems
                    else "Read what the platforms shared. Not read: " + " ".join(problems)[:300])
        elif action in {"advice_added", "advice_dismiss"}:
            row = advice.close(db, key, actor, line_id=f.get("line_id", ""), dismiss=action == "advice_dismiss")
            if action == "advice_dismiss":
                return "Recommendation dismissed. The weekly review won't ask for it again for 90 days."
            return ("Recorded. The next weekly review can plan an experiment on this line." if row.line_id else
                    "Recorded. The next weekly review can plan with this audience.")
        elif action == "line_on":
            line = required(db, AdLine, key)
            if targeting.can_turn_on(db, line):
                targeting.turn_on(db, settings, client, key, actor, today)
                return "The ad platform confirmed the line is on. It spends nothing until an experiment's ads start."
            if line_status.turn_on(db, settings, client, key, actor, today):
                return "The ad platform confirmed the line is on. The ads it holds are spending again."
            return "The line was already on at the ad platform. Studio's record now matches."
        elif action == "line_off":
            line_status.turn_off(db, settings, client, key, actor)
            return "The ad platform confirmed the line is off. Its ads and budget are kept."
        elif action == "switch":
            switch = switches.change(db, key, f.get("enabled") == "true", actor)
            return f"{switch.label}: {'on' if f.get('enabled') == 'true' else 'off'}."
        elif action == "switch_all":
            switches.change_all(db, f.get("enabled") == "true", actor)
            return ("Every automation switch is on." if f.get("enabled") == "true"
                    else "Every automation switch is off. Studio waits for a person at each step.")
        elif action == "automation_run":
            if not settings.ads_enabled:
                raise ValueError("Enable ads reporting before running experiment steps.")
            done = autopilot.advance(db, settings, client, today, force=True)
            return f"Studio took {len(done)} experiment {'step' if len(done) == 1 else 'steps'}." if done else (
                "Nothing was ready. Each experiment says what it is waiting for under Experiments.")
        elif action == "plan":
            row = allocation.plan_week(db, today)
            return row.data.get("issue", "Weekly proposals ready.")
        elif action == "report":
            research.weekly_agent(db, settings, client, today)
        elif action == "sync":
            if not settings.ads_enabled:
                raise ValueError("Enable ads reporting before connecting provider accounts.")
            errors = jobs.run_daily(db, settings, client, today)
            return (
                ("Advertiser reports queued. The worker checks every five minutes." if db.scalar(
                    select(AdLine.id).where(AdLine.pending_report.is_not(None)).limit(1)
                ) else "Daily reporting complete.")
                if not errors
                else "Check the activity log for " + ", ".join(errors)
            )
        elif action == "crm":
            stages = {int(s.strip()) for s in f["stages"].split(",")}
            count = crm.sync_session(
                db,
                settings,
                request.cookies.get(settings.crm_session_cookie),
                int(f["pipeline"]),
                stages,
                actor,
                client,
            )
            return f"Imported {count} CRM updates."
        elif action == "leads":
            count = import_leads(db, LeadBatch.model_validate_json(f["data"]), actor)
            return f"Imported {count} CRM updates."
        elif action == "compare":
            d = required(db, AdDecision, key)
            locked_policy(db)
            db.refresh(d)
            proposed = int(f["daily_cents"])
            if proposed < 0 or proposed > 2_000_000_000:
                raise ValueError("Enter a daily budget in dollars.")
            d.reason = d.reason | {"human_daily_cents": proposed, "compared_by": actor}
            audit(db, actor, "human_comparison", key, {"human": proposed, "optimizer": d.after})
        elif action in {"approve", "reconcile", "reject", "pause"}:
            d = required(db, AdDecision, key)
            if action == "reject":
                locked_policy(db)
                db.refresh(d)
                if d.status != "pending":
                    raise ValueError("Only pending proposals can be declined.")
                d.status, d.reviewer = "declined", actor
                audit(db, actor, "declined", key)
            elif action == "pause":
                locked_policy(db)
                db.refresh(d)
                if d.status not in {"pending", "hold"} or d.week != allocation.monday(today):
                    raise ValueError("Only the current open weekly decision can be paused.")
                if required(db, AdLine, d.line_id).platform == "youtube":
                    raise ValueError("Manage Video campaign pauses in Google Ads.")
                d.after, d.status = 0, "pending"
                audit(db, actor, "pause_proposed", key)
            else:
                api = AdsAPI(db, settings, required(db, AdLine, d.line_id), client)
                if action == "approve":
                    allocation.apply_budget(db, settings, d, api, today, actor, human=True)
                else:
                    allocation.reconcile(db, d, api, actor)
        elif action == "stage_flight":
            row = flights.stage(
                db, settings, flights.FlightInput.model_validate_json(f["data"]), actor, client
            )
            return "Provider confirmed paused event line " + row.id
        elif action == "event":
            # Official source attribution comes from a curated URL registry; a human can confirm manually.
            spec = events.EventInput.model_validate_json(f["data"])
            events.record_event(db, spec, actor, "manual", human=f.get("confirm") == "yes")
        elif action == "official":
            sources = json.loads(settings.ads_official_sources)
            events.official_event(db, settings, client, f["url"], key, sources)
        elif action == "event_draft":
            line = required(db, AdLine, f["line_id"])
            source = creative.promotion_source(db, f["post_id"], line, match_platform=False)
            p = creative.event_draft(
                db, settings, line, source, actor
            )
            return "Created ad-only Studio post " + p.id
        elif action == "promotion_rule":
            platform, line_id, daily = f["destination"].split("/")
            rule = automatic.configure(db, settings, required(db, AdLine, line_id), int(daily), f["selection"],
                                       f["caption_mode"], f.get("copy_brief", ""), actor, platform=platform,
                                       source_platform=f.get("source_platform", ""), group_id=f.get("group_id", "").strip(),
                                       logo_id=f.get("logo_id", "").strip(), profile_id=f.get("profile_id", "").strip(),
                                       image_destination=f.get("image_destination", ""), client=client)
            return f"Automatic promotion enabled for {rule.platform}."
        elif action == "disable_promotion_rule":
            automatic.disable(db, required(db, PromotionRule, key), actor)
        elif action == "retry_post_promotion":
            automatic.retry(db, required(db, PostPromotion, key), actor)
        elif action == "move_linkedin_promotion":
            automatic.move_linkedin(db, settings, required(db, PostPromotion, key), int(f["revision"]),
                                    f.get("checked_absent") == "yes", actor, client)
            return "Queued for the selected LinkedIn ad set. The worker will recheck the post before submission."
        elif action == "promote":
            line = required(db, AdLine, f["line_id"])
            source = creative.promotion_source(db, f["post_id"], line, match_platform=True)
            creative.propose(db, line, source, actor)
        elif action in {"creative_review", "deliver", "start_meta", "pause_meta", "refresh_meta"}:
            row = required(db, AdCreative, key)
            if action == "creative_review":
                post = required(db, Post, row.post_id)
                if post.ad_only and post.status in STUDIO_REVIEW_STATES:
                    return RedirectResponse(studio_review_url(post.id), status_code=303)
                creative.review(db, settings, row, actor)
            elif action == "deliver":
                line = required(db, AdLine, row.line_id)
                if line.platform in PAID_ONLY:
                    raise ValueError("Open the reviewed ad content and place it in the advertiser's console.")
                creative.deliver(db, settings, row, AdsAPI(db, settings, line, client), actor)
                if row.status == "created_paused":
                    return "Paused promotion created and confirmed."
                return "Promotion status: " + row.status
            else:
                api = AdsAPI(db, settings, required(db, AdLine, row.line_id), client)
                creative.control_meta_ad(db, settings, row, api, actor, action,
                                         int(f["daily_cents"]) if action == "start_meta" else None)
                return "Meta delivery status: " + str(row.evidence.get("delivery_state") or row.status)
        elif action == "experiment":
            if "data" in f:
                spec = experiments.ExperimentInput.model_validate_json(f["data"])
            else:
                fields = ("source_id", "hypothesis", "tag", "value", "cap_cents", "origin", "copy_brief",
                          "audience", "location")
                assets = [a.strip() for a in f.get("variant_asset_ids", "").split(",") if a.strip()]
                visual = None
                if f.get("visual_direction", "").strip():
                    visual = {"direction": f["visual_direction"].strip(), "format": f.get("visual_format"),
                              "signal_ids": [f.get("signal_id", "")]}
                spec = experiments.ExperimentInput.model_validate(
                    {k: f[k].strip() for k in fields if f.get(k, "").strip()} |
                    {"variant_asset_ids": assets, "generate_visual": visual}
                )
            experiments.propose_experiment(db, spec, today, actor, settings=settings)
        elif action in {"variants", "bind", "conclude", "playbook"}:
            e = required(db, AdExperiment, key)
            if action == "variants":
                experiments.request_variants(db, settings, e)
            elif action == "bind":
                experiments.bind(db, e, f["control_line"].strip(), f["variant_line"].strip(), actor)
            elif action == "conclude":
                experiments.conclude(db, e, today)
            else:
                experiments.propose_playbook(db, e)
        elif action == "approve_playbook":
            experiments.approve_playbook(db, required(db, AdPlaybook, int(key)), actor)
        elif action == "signal":
            record_signal(db, f["source"][:200], f["signal"][:1500], today)
        else:
            raise HTTPException(404)
