"""Build reporting filters, navigation and data for the Ads workspace."""

from datetime import date, timedelta

from sqlalchemy import select

from social.config import PLATFORMS
from social.connections import ready, x_ads_allowed, x_ads_grant
from social.db import now
from social.models import MediaCampaign, Post
from social.storage import load_assets

from .. import events, line_status, review_view, switches, targeting
from ..audiences import AUDIENCES, EMPHASES
from ..data import policy
from ..models import (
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
from ..optimization import advice, experiments
from ..optimization.ideas import recent_jobs
from ..optimization.trends import recent_signals
from ..platforms import AD_OAUTH, AD_PLATFORMS, PAID_ONLY, TARGETED_ONLY
from ..promotions import automatic, creative, line_ads
from ..promotions.promotion_content import promotion_queue, recent_groups
from ..reporting import ad_results

# Each tab is one page of the Ads Optimizer, opened from the side menu.
TABS = {
    "overview": "Overview",
    "budgets": "Weekly budgets",
    "monthly": "Monthly budget",
    "campaigns": "Ad campaigns",
    "promotions": "Promotions",
    "report": "Ad report",
    "downloads": "Downloads",
    "pending": "Pending promotions",
    "automatic": "Automatic promotion",
    "creative": "Ad drafts",
    "experiments": "Experiments",
    "events": "Events",
    "lines": "Advertising lines",
    "automation": "Automation",
    "connections": "Connections & CRM",
    "guide": "How it works",
    "activity": "Activity log",
}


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
    from ..reporting.insights import NETWORK_LABELS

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
    return {
        "metric": str(query.get("metric", ""))[:40],
        "sort": str(query.get("sort", ""))[:20],
        "expand": query.get("expand") == "1",
    }


def dashboard(db, settings, tab="overview", days=None, line=None, filters=None):
    from ..optimization.allocation import monday
    from ..optimization.review import allocation_plan, convention_calendar
    from ..reporting import insights

    today = now().date()
    state = policy(db)
    report = db.scalar(select(AdReport).order_by(AdReport.week.desc()).limit(1))
    plan = allocation_plan(db, today) if tab in {"budgets", "monthly", "guide"} else {}
    campaigns = db.scalars(select(MediaCampaign).order_by(MediaCampaign.name)).all()
    lines = db.scalars(
        select(AdLine).where(AdLine.deleted_at.is_(None)).order_by(AdLine.platform, AdLine.location)
    ).all()
    registered = select(AdLine.id).where(AdLine.deleted_at.is_(None))
    # A deleted line keeps its history, so its results stay readable.
    selected = db.get(AdLine, line) if tab == "campaigns" and line else None
    studio_ads = {}
    candidate_groups = []
    options = view_options(filters)
    content = None
    if tab == "promotions":
        found = ad_results.report(db, state, today, insights.period(days), **report_filters(filters))
        content = found | {
            "matrix": ad_results.content_matrix(found["content"], options["metric"], options["sort"]),
            "expand": options["expand"],
        }
    summary_report = None
    if tab == "report":
        from .. import summary

        summary_report = summary.build(db, state, today, *summary.period_of(filters, today))
    if tab == "creative":
        drafts = db.scalars(
            select(Post)
            .where(
                Post.ad_only.is_(True),
                Post.status != "deleted",
                Post.style_tags["studio_ad"].as_boolean().is_(True),
                Post.style_tags["automatic_promotion"].as_string().is_(None),
            )
            .order_by(Post.created_at.desc())
        ).all()
        memberships = creative.campaign_membership(db, drafts)
        candidate_groups = creative.candidate_groups(db)
        keys, _ = ad_results.content_keys(db, drafts)
        for post in drafts:
            campaign_ids = memberships[post.id]
            matching = [
                line
                for line in lines
                if line.platform == post.platform
                and line.pool == "core"
                and creative.carries(db, line, post, campaign_ids)
                and creative.audience_fits(line, post)
            ]
            studio_ads.setdefault(keys[post.id], []).append((post, matching))
    promotions = recent_groups(db) if tab == "pending" else []
    linkedin_targets = {}
    li_rule = (
        db.get(PromotionRule, "linkedin") if any(line.platform == "linkedin" for line in lines) else None
    )
    linkedin_formats = {}
    if li_rule and (image_line := (li_rule.destination_options or {}).get("image_line_id")):
        linkedin_formats = {li_rule.line_id: "Video campaign", image_line: "Image campaign"}
    if li_rule and li_rule.enabled:
        for group in promotions:
            for job, _, _ in group["placements"]:
                if job.platform == "linkedin":
                    source = group["sources"][job.source_id]
                    linkedin_targets[job.id] = automatic.destination_for(
                        li_rule, load_assets(db, source.asset_ids)
                    )[0]
    x_grant = x_ads_grant(db, settings) if tab == "connections" else {}
    rules = db.scalars(select(PromotionRule).where(PromotionRule.line_id.in_(registered))
                       .order_by(PromotionRule.platform)).all() if tab in {"automatic", "pending"} else []
    return {
        "tabs": TABS,
        "tab": tab,
        # The Overview's figures; Monthly budget reads its pacing and Ad campaigns its networks.
        "insights": insights.overview(
            db, state, today, insights.period(days), options["metric"] or insights.DEFAULT_METRIC
        )
        if tab in {"overview", "monthly", "campaigns"}
        else None,
        # The Ad report: a general summary of the ad results for any dates, to read, print or save as a PDF.
        "summary": summary_report,
        "setup": insights.setup(db, settings, state, lines, today) if tab in {"overview", "guide"} else None,
        "campaign_results": insights.campaigns(db, state, today, insights.period(days))
        if tab == "campaigns"
        else None,
        "campaign": insights.campaign(db, state, selected, today, insights.period(days))
        if selected
        else None,
        "ad_results": content,
        "campaign_ads": db.execute(
            select(AdCreative, Post, PostPromotion)
            .join(Post, Post.id == AdCreative.post_id)
            .outerjoin(PostPromotion, PostPromotion.creative_id == AdCreative.id)
            .where(AdCreative.line_id == selected.id)
            .order_by(Post.created_at.desc())
            .limit(50)
        ).all()
        if selected
        else [],
        "studio_ads": studio_ads,
        # Lines that promote a published post in place. A YouTube line takes a reviewed ad draft instead.
        "promotion_lines": [
            (source, line)
            for line in lines
            if line.platform in PLATFORMS
            and line.platform not in PAID_ONLY
            and line.pool == "core"
            and line.active
            and line.daily_cents > 0
            for source in automatic.source_platforms(line)
        ],
        "native_promotion_lines": {
            p: [
                line
                for line in lines
                if line.platform == p and line.pool == "core" and line.active and line.daily_cents > 0
            ]
            for p in PAID_ONLY
        }
        if tab == "automatic"
        else {},
        "social_platforms": PLATFORMS,
        "promotion_rules": [
            (
                rule,
                automatic.destination_issue(
                    db, settings, state, db.get(AdLine, rule.line_id), rule.daily_cents, rule.platform
                )
                if rule.enabled
                else "",
            )
            for rule in rules
        ],
        "latest_pending": {rule.platform: db.scalar(select(PostPromotion).where(
            PostPromotion.platform == rule.platform, PostPromotion.revision == rule.revision,
            PostPromotion.status.in_(("held", "queued", "unconfirmed")), PostPromotion.detail != "",
        ).order_by(PostPromotion.created_at.desc(), PostPromotion.id).limit(1))
                           for rule in rules if rule.enabled} if tab == "automatic" else {},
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
            for key, label in AD_OAUTH.items()
            if key != "linkedin_ads"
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
        "decisions": db.scalars(
            select(AdDecision)
            .where(AdDecision.line_id.in_(registered))
            .order_by(AdDecision.week.desc())
            .limit(100)
        ).all(),
        "report": report,
        # The latest weekly review in words: its analysis, and its recommendations apart from it.
        "weekly": review_view.view(db, report) if tab == "budgets" else None,
        "events": db.scalars(
            select(AdEvent).where(AdEvent.ends >= today).order_by(AdEvent.starts).limit(100)
        ).all()
        if tab == "events"
        else [],
        "candidate_groups": candidate_groups,
        "flights": events.event_flights(db, today) if tab == "events" else [],
        "experiments": db.scalars(select(AdExperiment).order_by(AdExperiment.starts.desc()).limit(100)).all()
        if tab in {"guide", "experiments"}
        else [],
        "playbook": db.scalars(select(AdPlaybook).order_by(AdPlaybook.id.desc()).limit(50)).all()
        if tab == "experiments"
        else [],
        "creatives": db.execute(
            select(AdCreative, Post.status, PostPromotion)
            .join(Post, Post.id == AdCreative.post_id)
            .outerjoin(PostPromotion, PostPromotion.creative_id == AdCreative.id)
            .where(AdCreative.line_id.in_(registered))
            .order_by(Post.created_at.desc(), AdCreative.id)
            .limit(100)
        ).all()
        if tab == "creative"
        else [],
        "audit": db.scalars(select(AdAudit).order_by(AdAudit.id.desc()).limit(60)).all()
        if tab == "activity"
        else [],
        "action_label": action_label,
        # What an experiment can change: the targeting of its test lines, or one thing about the ad.
        "test_tags": {
            "Who sees the ad, where and when": ["audience", "location", "placement", "schedule"],
            "The ad itself": sorted(experiments.STYLE_FIELDS - {"audience"}),
        },
        # Ads-only platforms whose experiments are made from a social post
        "targeted_only": {p: PAID_ONLY[p] for p in TARGETED_ONLY},
        # The square logo Google Demand Gen ads carry, and the Reddit profile Studio's ads post as
        "square_logo": line_ads.square_logo(db) if tab == "experiments" else None,
        "reddit_profile": settings.reddit_ads_profile,
        "tested": experiments.tested,
        "targeting_test": experiments.targeting_test,
        "audiences": AUDIENCES,
        "emphases": EMPHASES,
        "locations": sorted({line.location for line in lines if line.location}),
        # What the ad accounts hold: each one's saved and custom audiences, and the lines Studio made there.
        "platform_audiences": db.scalars(
            select(AdTarget)
            .where(AdTarget.kind.in_(targeting.ACCOUNT_KINDS))
            .order_by(AdTarget.network, AdTarget.kind.desc(), AdTarget.name)
            .limit(200)
        ).all()
        if tab == "lines"
        else [],
        "audience_reads": db.scalars(
            select(AdAccountSync)
            .where(AdAccountSync.network.in_(targeting.NETWORKS), AdAccountSync.audiences_at.is_not(None))
            .order_by(AdAccountSync.network, AdAccountSync.account)
        ).all()
        if tab == "lines"
        else [],
        "line_requests": db.scalars(
            select(AdLineRequest).order_by(AdLineRequest.created_at.desc()).limit(20)
        ).all()
        if tab == "lines"
        else [],
        # Targeting the weekly review asks a person to set up on an ad platform.
        "advice": advice.board(db, lines) if tab == "lines" else [],
        "turn_on": {line.id for line in lines if targeting.can_turn_on(db, line)}
        if tab in {"lines", "experiments"}
        else set(),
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
