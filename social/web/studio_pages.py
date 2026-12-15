"""Data used by the Studio pages and their polling endpoints."""

import json

import yaml
from fastapi import HTTPException
from sqlalchemy import func, select

from social.ads.promotions.promotion_content import draft_promotions
from social.assets.asset_edit import form_values as asset_edit_values
from social.assets.drive_import import panel as drive_panel
from social.assets.library import (
    KINDS,
    ORIGINS,
    SORTS,
    can_compose_with,
    clock,
    is_copy,
    library_page,
    pickable,
    picker,
    products,
)
from social.assets.rights import RIGHTS, rights_label
from social.publishing.availability import LABELS
from social.publishing.delivery_privacy import requires_simulation
from social.publishing.editorial import REVIEW_STATES
from social.publishing.human_review import require_no_replacement, require_unpublished
from social.publishing.retries import block_reason, original_post
from social.reporting import website
from social.reporting.analytics import dashboard as performance_dashboard
from social.reporting.analytics import report
from social.reporting.usage import dashboard as usage_dashboard
from social.studio.editing.clip_replace import clip_options, needs_runway_music, source_job
from social.studio.editing.media_changes import options as change_options
from social.studio.generation.video_rules import music_tracks
from social.studio.media_queue import campaign_destinations, in_progress_count, queue_contents
from social.studio.planning.idea_plan import (
    FORMATS,
    STYLES,
    logo_assets,
    plan_summary,
    shot_seconds,
    work_summary,
)
from social.studio.planning.idea_signals import END_CARD_SECONDS, MAX_CLIPS
from social.studio.recovery import held_reason, retry_option, task_failed

from .. import connections, crm_access
from ..attention import attention_details, attention_query
from ..config import PLATFORMS, REAL_MEDIA_ONLY
from ..facts import content_digest
from ..models import (
    Account,
    Alert,
    Asset,
    AssetEdit,
    AvailabilityCheck,
    CheckResult,
    Control,
    FactSheet,
    MediaCampaign,
    MediaJob,
    Post,
    PostAvailability,
    PostRetry,
    RequestRecord,
    Transition,
)
from ..publishing import caption_editing, published, reposts
from ..publishing.gate import URL_RE, post_link
from ..storage import load_assets
from .post_views import published_groups

# One photo or video and a soundtrack to post as they are, or up to three images
# and three audio references for new AI media.
MAX_IDEA_UPLOADS = 6
# Files chosen from the asset library for one idea; a real project post edits up to 12.
MAX_IDEA_PICKS = 12


def recent_alerts(db, *, paid):
    advertising = Alert.kind.startswith("ad_", autoescape=True) | Alert.kind.startswith("ads_", autoescape=True) | (
        Alert.kind == "convention_flight"
    )
    query = select(Alert).where(advertising if paid else ~advertising).order_by(Alert.created_at.desc()).limit(15)
    return db.scalars(query).all()


def recent_posts(db, *, actor=None, limit=200):
    query = select(Post).where(Post.status != "deleted")
    if actor is not None:
        query = query.where(Post.prompted_by == actor)
    return db.scalars(query.order_by(Post.created_at.desc()).limit(limit)).all()


def availability_by_post(db, posts):
    if not posts:
        return {}
    query = select(PostAvailability).where(PostAvailability.post_id.in_([p.id for p in posts]))
    return {row.post_id: row for row in db.scalars(query)}


def last_batch_destinations(db, campaigns):
    """Read the jobs that were queued, even if the campaign's platform list has since changed."""
    batches = {c.id: f"{c.id}:{c.sequence - 1}:" for c in campaigns if c.sequence and not c.brief.get("ad_only")}
    if not batches:
        return {}
    keys = [prefix + platform for prefix in batches.values() for platform in PLATFORMS]
    queued = set(db.scalars(select(MediaJob.batch_key).where(MediaJob.batch_key.in_(keys))))
    return {key: [p for p in PLATFORMS if prefix + p in queued] for key, prefix in batches.items()}


def post_revision(db, post_id):
    transition = select(func.max(Transition.id)).where(Transition.post_id == post_id).scalar_subquery()
    check = (
        select(func.max(AvailabilityCheck.id)).where(AvailabilityCheck.post_id == post_id).scalar_subquery()
    )
    return db.scalar(select(func.coalesce(transition, 0) + func.coalesce(check, 0)))


def _connection_states(db, settings):
    states = []
    live_available = connections.live_controls_available(settings)
    for account in db.scalars(select(Account).where(Account.platform.in_(PLATFORMS))):
        connected = connections.account_connected(settings, account)
        live_enabled = settings.wants_live(account.platform, account)
        states.append(
            {
                "account": account,
                "connected": connected,
                "permission_error": connections.saved_pinterest_scope_error(settings, account),
                "dry": not (connected and live_enabled),
                "oauth_ready": connections.ready(settings, account.platform),
                "live_enabled": live_enabled,
                "live_available": live_available,
            }
        )
    return states


def post_context(db, settings, post, *, editor):
    assets = load_assets(db, post.asset_ids)
    context = {"post": post, "posting_assets": [asset for asset in assets if asset is not None]}
    if editor:
        return context
    from social.ads.promotions import console, creative

    # A paid review holds the ad, not the post, so the post can be approved while its ad waits.
    context["paid_holds"] = creative.paid_holds(db, post)
    context["promotion"] = draft_promotions(db, [post]).get(post.id)
    if post.ad_only and post.platform in console.CONSOLES:
        context["console_ad"] = console.material(db, post, assets)
    if post.status in REVIEW_STATES:
        context["reviewed_digest"] = content_digest(post, assets) if assets and None not in assets else ""
        context["post_wants_live"] = not requires_simulation(db, post) and settings.wants_live(post.platform, db.get(Account, post.platform))
        if context["reviewed_digest"] and post.caption.strip():
            try:
                require_unpublished(db, post)
                require_no_replacement(db, post)
            except ValueError:
                pass  # The in-progress delivery or replacement has its own controls.
            else:
                context["can_approve_anyway"] = True
    if post.status in caption_editing.EDITABLE:
        context.update(caption_editing.context(db, settings, post))
    if post.status == "published":
        context.update(published.context(db, settings, post))
        context["availability"] = db.get(PostAvailability, post.id)
        if not post.dry_run:
            links = URL_RE.findall(post.caption)
            destination = links[0] if links else "https://tudelu.com/"
            tagged = post_link(post, destination)
            if tagged != destination:
                context["tracked_link"] = tagged
            context["repost_existing"] = reposts.existing(db, post)
            context["availability_history"] = db.scalars(
                select(AvailabilityCheck)
                .where(AvailabilityCheck.post_id == post.id)
                .order_by(AvailabilityCheck.id.desc())
                .limit(20)
            ).all()
    else:
        context["repost_sources"] = reposts.sources(db, post)
    if post.status == "failed":
        retry = db.get(PostRetry, post.id)
        context.update(
            retry_existing=retry, retry_block_reason="" if retry else block_reason(db, settings, post)
        )
    else:
        context["retry_original"] = original_post(db, post)
    return context | {
        "post_revision": post_revision(db, post.id),
        "held": held_reason(db, post),
        "clip_fix": clip_options(db, post),
        "media_changes": change_options(db, post),
        "finish_runway": post.status == "held" and needs_runway_music(db, post),
        "checks": db.scalars(
            select(CheckResult).where(CheckResult.post_id == post.id).order_by(CheckResult.id.desc())
        ).all(),
        "history": db.scalars(
            select(Transition).where(Transition.post_id == post.id).order_by(Transition.id)
        ).all(),
        "requests": db.scalars(select(RequestRecord).where(RequestRecord.post_id == post.id)).all(),
    }


def _idea_from_post(db, source_id, actor):
    post = db.get(Post, source_id)
    if not post or (actor is not None and post.prompted_by != actor):
        raise HTTPException(404)
    source = source_job(db, post)
    brief = source.brief if source else {}
    if brief.get("as_uploaded"):
        use = "as_is"
    elif brief.get("operation") == "real":
        use = "real"
    else:
        use = "reference"  # The post's media guide new AI media, as they did for this post.
    return {
        "upload_use": use,
        "ad_only": "on" if post.ad_only else "",
        "prompt": brief.get("prompt", post.campaign),
        "platforms": [post.platform],
        "product": post.product,
        "kind": post.kind,
        "rights": brief.get("rights", "public"),
        "owner": brief.get("owner", ""),
        "reference_ids": brief.get("reference_ids", [] if source else post.asset_ids),
    }


def _real_picker(db, form, plan, by_id, allowed):
    """The plan page's library picker for a real project post: every file this post can use that the
    plan doesn't, with the search's matches first."""
    from social.assets.media_search import library_media

    platforms = form.get("platforms", [])
    media = library_media(
        db,
        product=form.get("product") or "company",
        public=form.get("rights") != "not_public",
        drive_only=bool(set(platforms) & REAL_MEDIA_ONLY),
        allowed=allowed,
    )
    planned = {i.get("asset_id") for i in plan.real_edit.get("items", []) if isinstance(i, dict)}
    matches = {
        m["asset_id"]: (rank, m.get("why", ""))
        for rank, m in enumerate(plan.real_matches)
        if isinstance(m, dict) and m.get("asset_id") not in planned
    }
    # Files added with the idea are shown too, even when they aren't library matches.
    extra = [by_id[i] for i in form.get("reference_ids", []) + form.get("upload_ids", []) if i in by_id]
    seen, files = set(), []
    for asset in media + extra:
        if asset.id not in planned and asset.id not in seen and not asset.media["mime"].startswith("audio/"):
            seen.add(asset.id)
            files.append(asset)
    return picker(files, matches=matches)


def _idea_context(db, settings, assets, form, plan, allowed=None):
    upload_ids = form.get("upload_ids", [])
    # On the plan page the idea's media are the files chosen from the library and the files added.
    media_ids = list(dict.fromkeys(form.get("reference_ids", []) + upload_ids)) if plan is not None else upload_ids
    by_id = {asset.id: asset for asset in assets} if plan is not None or upload_ids else {}
    context = {
        "formats": FORMATS,
        "styles": STYLES,
        "idea_form": form,
        "idea_uploads": [by_id[key] for key in media_ids if key in by_id],
        "max_idea_uploads": MAX_IDEA_UPLOADS,
        "max_idea_picks": MAX_IDEA_PICKS,
        "logos": logo_assets(assets),
    }
    if plan is None:
        context["library_picker"] = picker([a for a in assets if pickable(a)])
    elif plan.operation == "real":
        context["real_picker"] = _real_picker(db, form, plan, by_id, allowed)
    if plan is not None:
        platforms, model = form.get("platforms", []), settings.runway_video_model
        context.update(
            plan=plan,
            plan_assets=by_id,
            plan_summary=plan_summary(plan, platforms, model),
            work_summary=work_summary(plan, platforms, model),
            clip_seconds=shot_seconds(plan, model),
            max_clips=MAX_CLIPS,
            end_card_seconds=END_CARD_SECONDS,
            music_tracks=music_tracks(db),
        )
    return context


def page_context(
    request,
    db,
    settings,
    view,
    *,
    asset_form=None,
    upload_form=None,
    bucket_form=None,
    drive_form=None,
    editing_asset=None,
    editing_campaign=None,
    media_edit_values=None,
    idea_form=None,
    plan=None,
):
    editor = request.state.editor
    actor = request.state.actor if editor else None
    context = {
        "view": view,
        "editor": editor,
        "settings": settings,
        "json": json,
        "yaml": yaml,
        "media_base_url": (settings.media_base_url or "/media").rstrip("/"),
        "availability_labels": LABELS,
        "platforms": PLATFORMS,
        "real_media_only": REAL_MEDIA_ONLY,
        "rights_choices": RIGHTS,
        "rights_label": rights_label,
        "asset_form": asset_form or {},
    }
    if not editor or view == "create":
        states = _connection_states(db, settings)
        context.update(connections=states, any_live=any(not state["dry"] for state in states))
    if not editor:
        control = db.get(Control, 1)
        context.update(control=control, automation_enabled=settings.automates_posts(control))
        context["active_jobs"] = in_progress_count(db)
        if view != "queues":
            context["attention_count"] = db.scalar(attention_query(func.count(Post.id)))

    allowed = (lambda a: crm_access.editor_asset(a, actor)) if editor else None
    if view == "ads":
        from social.ads.web import tab_of
        from social.ads.workspace.views import dashboard as ads_dashboard

        tab = tab_of(request.query_params.get("tab", "connections" if request.query_params.get("crm_stages") else ""))
        context["ads"] = ads_dashboard(
            db, settings, tab, days=request.query_params.get("days"),
            line=request.query_params.get("line"), filters=request.query_params,
        )
        context["ads_queue"] = context["ads"]["queue"]
        if tab == "overview":
            period = context["ads"]["insights"]
            context["website"] = website.report(db, period["start"], period["end"], paid=True)
        if tab == "activity":
            context["alerts"] = recent_alerts(db, paid=True)
        if request.query_params.get("crm_stages") == "1":
            import httpx

            from ..ads import crm

            try:
                with crm.client() as client:
                    context["crm_stages"] = crm.stage_choices(settings, request.cookies.get(settings.crm_session_cookie), client)
            except (ValueError, httpx.HTTPError):
                context["crm_stage_error"] = "Lead stages could not be loaded. Check the CRM admin session."
    elif view == "assets":
        context["library"] = library_page(db, request.query_params, allowed=allowed)
        context["assets"] = context["library"]["assets"]
        context.update(
            library_kinds=KINDS,
            library_origins=ORIGINS,
            library_sorts=SORTS,
            library_products=products,
            library_is_copy=is_copy,
            library_clock=clock,
            can_compose_with=can_compose_with,
        )
    elif view in {"compose", "media-studio", "create", "plan"}:
        assets = db.scalars(select(Asset).where(Asset.removed_at.is_(None)).order_by(Asset.created_at.desc()))
        context["assets"] = [a for a in assets if allowed is None or allowed(a)]
    if view in {"facts", "compose", "media-studio", "create"}:
        facts = db.scalars(select(FactSheet).order_by(FactSheet.created_at.desc())).all()
        context["facts"] = facts
        if view == "create":
            context["default_facts_id"] = next(
                (f.id for f in facts if not f.document.get("demo_only")), facts[0].id if facts else ""
            )

    if view in {"dashboard", "queues"}:
        if view == "queues":
            query = attention_query(Post)
            if actor is not None:
                query = query.where(Post.prompted_by == actor)
            posts = db.scalars(query.order_by(Post.created_at.desc(), Post.id.desc())).all()
            context["attention_count"] = len(posts)
        else:
            posts = recent_posts(db, actor=actor)
        availability = availability_by_post(db, posts)
        if view == "queues":
            context["attention"] = attention_details(db, posts, availability)
        context.update(
            posts=posts,
            draft_promotions=draft_promotions(db, posts),
            availability_by_post=availability,
            alerts=recent_alerts(db, paid=False),
        )
    elif view in {"create", "plan"}:
        form = idea_form or {}
        if view == "create" and not form and (source_id := request.query_params.get("from_post")):
            form = _idea_from_post(db, source_id, actor)
        if not form and view == "create" and request.query_params.get("destination") == "ad":
            form = {"ad_only": "on", "rights": "public"}
        context.update(_idea_context(db, settings, context["assets"], form, plan, allowed))
        if editor and view == "create":
            context["posts"] = recent_posts(db, actor=actor)
            context["my_jobs"] = db.scalars(
                select(MediaJob)
                .where(MediaJob.brief["prompted_by"].as_string() == actor, MediaJob.post_id.is_(None))
                .order_by(MediaJob.created_at.desc())
                .limit(100)
            ).all()
    elif view == "posts":
        destination = request.query_params.get("destination", "")
        query = select(Post.id, Post.campaign, Post.platform, Post.ad_only, Post.status, Post.created_at).where(
            Post.status != "deleted"
        )
        if destination in {"social", "ad"}:
            query = query.where(Post.ad_only.is_(destination == "ad"))
        else:
            destination = ""
        try:
            page_number = max(1, min(1_000_000, int(request.query_params.get("page", "1"))))
        except ValueError:
            page_number = 1
        page_size = 50
        rows = db.execute(query.order_by(Post.created_at.desc(), Post.id)
                          .offset((page_number - 1) * page_size).limit(page_size + 1)).all()
        context.update(posts=rows[:page_size], draft_promotions=draft_promotions(db, rows[:page_size]),
                       next_page=len(rows) > page_size,
                       page_number=page_number, post_destination=destination)
    elif view in {"media-queue", "published-posts"}:
        campaign_id = request.query_params.get("campaign_id")
        if campaign_id:
            context["queue_campaign"] = db.get(MediaCampaign, campaign_id)
            if not context["queue_campaign"]:
                raise HTTPException(404, "Campaign not found")
        if view == "media-queue":
            context.update(queue_contents(db, campaign_id), retry_option=retry_option, task_failed=task_failed)
        else:
            context["published_groups"] = published_groups(db, campaign_id)
    elif view == "conventions":
        from social.events.convention_web import context as convention_context

        context.update(convention_context(db, settings, request.query_params))
    elif view == "compose":
        context["compose_picker"] = picker([a for a in context["assets"] if can_compose_with(a)])
    elif view == "media-studio":
        if asset_form is None and not editing_campaign and request.query_params.get("destination") == "ad":
            context["asset_form"] = {"ad_only": "on", "mode": "recurring"}
        context["editing_campaign"] = editing_campaign
        if not editing_campaign:
            from social.studio.series import series_status, series_templates

            campaigns = db.scalars(select(MediaCampaign).order_by(MediaCampaign.created_at.desc())).all()
            context["media_campaigns"] = campaigns
            context["last_batch_destinations"] = last_batch_destinations(db, campaigns)
            saved_series = {c.brief["series"]["id"] for c in campaigns if c.brief.get("series")}
            context["add_series"] = set(series_templates()) - saved_series
            context["series_status"] = {c.id: series_status(db, c) for c in campaigns if c.brief.get("series")}
            # Reconnecting or clearing a single platform can release the next batch.
            context["campaign_errors"] = {
                c.id: (campaign_destinations(db, settings, c)[1]
                       if "previous batch" in c.error or c.error.startswith("Waiting for ") else c.error)
                for c in campaigns
            }
        selected = (asset_form or {}).get("reference_ids", [])
        context["campaign_picker"] = picker([a for a in context["assets"] if pickable(a) or a.id in selected])
        if editing_campaign:
            available = {a.id for a in context["assets"]}
            available_audio = {a.id for a in context["assets"] if a.media["mime"].startswith("audio/")}
            context["missing_references"] = [i for i in selected if i not in available]
            context["missing_audio"] = [i for i in (asset_form or {}).get("audio_reference_ids", []) if i not in available_audio]
    elif view == "assets":
        context.update(drive=drive_panel(db, settings), drive_form=drive_form)
    elif view == "upload":
        context.update(upload_form=upload_form or {}, bucket_form=bucket_form or {})
    elif view == "asset-edit":
        context.update(
            editing_asset=editing_asset,
            media_edit_values=asset_edit_values(editing_asset)
            if media_edit_values is None
            else media_edit_values,
            asset_history=db.scalars(
                select(AssetEdit)
                .where(AssetEdit.asset_id == editing_asset.id)
                .order_by(AssetEdit.created_at.desc(), AssetEdit.id.desc())
                .limit(30)
            ).all(),
        )
    elif view == "analytics":
        days = request.query_params.get("days", "")
        context["analytics"] = report(db, settings)
        context["performance"] = performance_dashboard(db, int(days) if days.isdigit() else 30)
        period = context["performance"]
        context["website"] = website.report(db, period["start"], period["end"])
    elif view == "usage":
        days = request.query_params.get("days", "30")
        context["usage"] = usage_dashboard(db, settings, int(days) if days.isdigit() else 30)
    if view in {"conventions", "usage"}:
        from social.ads.promotions.promotion_content import promotion_queue

        context["ads_queue"] = promotion_queue(db)  # The side menu counts pending promotions.
    return context
