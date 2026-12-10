"""Ads workspace. Uses Studio authentication, CSRF, DB sessions and shared templates."""

import json
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import select

from social.web.post_views import STUDIO_REVIEW_STATES, studio_review_url

from ..db import now
from ..models import Post
from . import crm, events, flights, jobs, line_status, switches, targeting
from .data import (
    LeadBatch,
    LineInput,
    PolicyInput,
    audit,
    delete_line,
    import_leads,
    locked_policy,
    register,
    set_line_campaigns,
    set_line_targeting,
    set_policy,
    tracking,
)
from .models import (
    AdCreative,
    AdDecision,
    AdExperiment,
    AdLine,
    AdPlaybook,
    PostPromotion,
    PromotionRule,
)
from .optimization import advice, allocation, autopilot, experiments, research, winners
from .optimization.trends import record_signal
from .platforms import PAID_ONLY
from .promotions import automatic, creative
from .providers import AdsAPI
from .reporting.insights import credentials_ready
from .workspace.views import TABS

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
        from .promotions.trafficking import flight as current_flight

        flight = current_flight(db, p, line) if p.ad_only else None
        console_fields = {}
        if line.platform in PAID_ONLY:
            from .promotions.console import material
            from .promotions.trafficking import destination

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
            spec = LineInput.model_validate(
                {k: v for k, v in f.items() if k in LineInput.model_fields and v != ""}
                | {"campaign_ids": campaign_choice(f)}
            )
            if spec.platform == "reddit" and credentials_ready(db, settings, "reddit"):
                line = AdLine(network="reddit", platform="reddit", account=spec.account, report_id=spec.report_id)
                AdsAPI(db, settings, line, client).group()
            row = register(db, spec, actor)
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
            problems = [f"{targeting.NAMES[network]}: {p}" for (network, _), found in targeting.accounts(db).items()
                        for p in targeting.sync_account(db, settings, found, client)]
            if not targeting.accounts(db):
                return "Register an advertising line first. Studio reads the audiences of ad accounts with a line."
            return ("Line targeting and audiences read from every ad account with a line." if not problems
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
            job = required(db, PostPromotion, key)
            automatic.retry(db, job, actor)
            if job.status != "queued":
                return job.detail
            return ("Queued for a recheck. The worker checks it again on its next run, usually within 5 minutes. "
                    "If a check still fails, it comes back here as Needs a correction, with the reason.")
        elif action == "move_reddit_promotion":
            automatic.move_reddit(db, settings, required(db, PostPromotion, key), int(f["revision"]), actor)
            return "Queued for the corrected Reddit ad group. The worker will recheck the ad before submission."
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
                          "audience", "location", "platform")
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
        elif action == "promote_experiment":
            done = winners.promote(db, settings, client, required(db, AdExperiment, key), actor, today, person=True)
            if done.get("line"):
                return done.get("note") or ("The winning line is now a core line and keeps running. The weekly "
                                            "budget follows it from the next plan.")
            count = len(done.get("creatives") or {})
            return (f"The winning ad was added to {count} core {'line' if count == 1 else 'lines'}. "
                    + ("Studio reviews, places and starts it there." if switches.on(db, "agent_promote") else
                       "Review it and place it under Ad drafts."))
        elif action == "signal":
            record_signal(db, f["source"][:200], f["signal"][:1500], today)
        else:
            raise HTTPException(404)
