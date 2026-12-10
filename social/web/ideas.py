"""Plan and submit a post idea with library files, uploads or generated media."""

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from social.assets.rights import owner_value, usage_rights
from social.assets.upload_errors import describe_upload_error, upload_error_details
from social.studio.editing.real_edit import plan_real_idea
from social.studio.generation.video_rules import has_sound
from social.studio.planning.creative_brief import CreativeBrief
from social.studio.planning.idea_plan import logo_assets, plan_idea, uploaded_plan
from social.studio.planning.idea_signals import default_title, read_signals
from social.studio.planning.media_planning import queue_prompt

from .. import crm_access
from ..config import PLATFORMS, REAL_MEDIA_ONLY
from ..models import Asset, FactSheet
from ..monitoring import event
from ..storage import ingest, load_assets, storage
from ..website_context import website_snapshot
from .dependencies import DB, mutation
from .forms import friendly
from .idea_forms import idea_values, plan_from_form, real_idea_plan, real_selection
from .studio_pages import MAX_IDEA_UPLOADS


def install(app, settings, page):
    async def save_idea_uploads(db, form, values, actor):
        """Save files added with an idea to the asset library as real company media."""
        files = [f for f in form.getlist("files") if isinstance(f, UploadFile) and f.filename]
        if len(values["upload_ids"]) + len(files) > MAX_IDEA_UPLOADS:
            raise ValueError(f"Add at most {MAX_IDEA_UPLOADS} files to one idea")
        for file in files:
            try:
                if file.size is not None and file.size > settings.max_upload_bytes:
                    raise ValueError(
                        f"It's larger than the {settings.max_upload_bytes / 1_000_000:g} MB upload limit"
                    )
                data = await file.read(settings.max_upload_bytes + 1)
                asset = await run_in_threadpool(
                    ingest,
                    db,
                    settings,
                    data,
                    file.filename,
                    rights=usage_rights(values["rights"]),
                    owner=owner_value(values["owner"]),
                    tags={
                        "product": values["product"] or "company",
                        "uploaded_with_idea": True,
                        "submitted_by": actor,
                    },
                )
                db.commit()
            except Exception as exc:
                db.rollback()
                event("asset_upload_failed", stage="idea", **upload_error_details(exc))
                raise ValueError(f"{file.filename}: {describe_upload_error(exc)[1]}") from None
            finally:
                data = None  # Release this upload before reading the next file in the batch.
                await file.close()
            # Kept even if a later step fails, so the file isn't uploaded twice.
            values["upload_ids"].append(asset.id)

    def idea_uploads(db, values):
        """The idea's media: files chosen from the library, then files added with the idea."""
        picks = load_assets(db, values.get("reference_ids", []))
        if any(a is None or a.removed_at is not None for a in picks):
            raise ValueError(
                "A file you chose was deleted from the asset library. Choose it again or pick another."
            )
        uploads = load_assets(db, values.get("upload_ids", []))
        if any(a is None or a.removed_at is not None for a in uploads):
            raise ValueError("A file you added is no longer in the asset library. Add it again.")
        return picks + [a for a in uploads if a.id not in values.get("reference_ids", [])]

    def check_editor_inputs(request, db, form, values):
        if not request.state.editor:
            return
        actor = request.state.actor
        upload_ids = set(values["upload_ids"])
        for asset in load_assets(db, values["reference_ids"] + values["upload_ids"]):
            if not crm_access.editor_asset(asset, actor):
                raise HTTPException(404, "Media not found")
            if asset.id in upload_ids and asset.tags.get("submitted_by") != actor:
                raise HTTPException(404, "Upload not found")
        if logo_id := form.get("logo_id"):
            asset = db.get(Asset, logo_id)
            if not crm_access.editor_asset(asset, actor) or not logo_assets([asset]):
                raise HTTPException(404, "Logo not found")

    @app.post("/forms/ideas/plan", dependencies=mutation)
    async def plan_from_idea(request: Request, db: DB):
        form = await request.form()
        values = idea_values(form)
        check_editor_inputs(request, db, form, values)
        try:
            idea = " ".join(values["prompt"].split())
            if not idea:
                raise ValueError("Describe your idea first")
            if len(idea) > 1000:
                raise ValueError("Keep the idea under 1,000 characters")
            if not values["platforms"] or set(values["platforms"]) - set(PLATFORMS):
                raise ValueError("Choose at least one platform")
            usage_rights(values["rights"])
            owner_value(values["owner"])
            values["facts_id"] = values["facts_id"] or (
                db.scalar(select(FactSheet.id).order_by(FactSheet.created_at.desc()).limit(1)) or ""
            )
            if not db.get(FactSheet, values["facts_id"]):
                raise ValueError("Save an approved facts version first")
            await save_idea_uploads(db, form, values, request.state.actor)
            uploads = idea_uploads(db, values)
            signals = read_signals(idea)
            # A real project post edits the company's own media: the files added with the idea, or the
            # library's matches for an idea about real work, such as an installation process.
            real = (
                values["format"] == "real"
                or (uploads and values["upload_use"] == "real")
                or (values["format"] in {"", "auto"} and signals["real"] and not uploads)
            )
            if set(values["platforms"]) & REAL_MEDIA_ONLY and not real:
                raise ValueError(
                    "Pinterest only posts real photos and videos from Google Drive. Choose Real project, or "
                    "choose Create post in the Asset library for Pinterest."
                )
            if real:
                actor = request.state.actor
                kind = (
                    values["kind"]
                    if values["kind"] in {"promotional", "non_promotional"}
                    else ("non_promotional" if signals["editorial"] else "promotional")
                )
                found = await run_in_threadpool(
                    plan_real_idea,
                    db,
                    settings,
                    idea=idea,
                    title=default_title(idea),
                    uploads=uploads,
                    platforms=values["platforms"],
                    product=values["product"] or "company",
                    kind=kind,
                    rights=values["rights"],
                    requested="",
                    signals=signals,
                    allowed=(lambda a: crm_access.editor_asset(a, actor)) if request.state.editor else None,
                )
                plan = real_idea_plan(found, default_title(idea), kind)
                return page(request, db, "plan", idea_form=values | {"prompt": idea}, plan=plan)
            if uploads and values["upload_use"] == "as_is":
                videos = [a for a in uploads if a.media["mime"].startswith("video/")]
                silent = len(videos) == 1 and not await run_in_threadpool(
                    has_sound, storage(settings).read(videos[0].storage_key)
                )
                plan = uploaded_plan(idea, uploads, requested_style=values["kind"] or "auto", silent=silent)
                return page(request, db, "plan", idea_form=values | {"prompt": idea}, plan=plan)
            references = uploads  # Chosen and added files guide the new AI media.
            snapshot = await run_in_threadpool(website_snapshot, settings) if values["website"] else {}
            assets = db.scalars(
                select(Asset).where(Asset.removed_at.is_(None)).order_by(Asset.created_at.desc())
            ).all()
            plan = await run_in_threadpool(
                plan_idea,
                db,
                settings,
                idea=idea,
                requested_format=values["format"] or "auto",
                requested_style=values["kind"] or "auto",
                product=values["product"] or "company",
                facts_id=values["facts_id"],
                snapshot=snapshot,
                has_video_reference=any(a.media["mime"].startswith("video/") for a in references),
                has_logo=bool(logo_assets(assets)),
                platforms=values["platforms"],
            )
        except ValueError as exc:
            db.rollback()
            return page(request, db, "create", error_message=friendly(exc), idea_form=values, status_code=400)
        return page(request, db, "plan", idea_form=values | {"prompt": idea}, plan=plan)

    def check_real_picks(request, db, chosen):
        if not chosen:
            raise ValueError("Tick at least one photo or video to use")
        for asset in load_assets(db, chosen):
            if asset is None or asset.removed_at is not None:
                raise ValueError("A chosen file is no longer in the asset library. Plan the idea again.")
            if request.state.editor and not crm_access.editor_asset(asset, request.state.actor):
                raise HTTPException(404, "Media not found")

    async def replan_real(request, db, form, values, plan):
        """Plan the real project edit again on the plan page with the media ticked there, the length and
        format chosen there, and the admin's description of what to change."""
        chosen, _, duration, trimmed = real_selection(settings, form, plan)
        check_real_picks(request, db, chosen)
        change = " ".join(str(form.get("edit_request", "")).split())
        if len(change) > 1000:
            raise ValueError("Keep the changes under 1,000 characters")
        planned_ids = {i.get("asset_id") for i in trimmed.get("items", []) if isinstance(i, dict)}
        # Files ticked in the library list are added to the edit the admin sees, trims included; with no
        # changes described and nothing added, the edit is planned afresh.
        request_text = change or (
            "Add the newly ticked files where they fit best, and keep the rest of the edit."
            if set(chosen) - planned_ids
            else ""
        )
        actor = request.state.actor
        idea = values["prompt"]
        found = await run_in_threadpool(
            plan_real_idea,
            db,
            settings,
            idea=idea,
            title=plan.title,
            uploads=load_assets(db, chosen),
            platforms=values["platforms"],
            product=values["product"] or "company",
            kind=plan.kind,
            rights=values["rights"],
            requested=plan.real_format,
            signals=read_signals(idea) | {"seconds": duration},
            allowed=(lambda a: crm_access.editor_asset(a, actor)) if request.state.editor else None,
            revision={"request": request_text, "previous_edit": trimmed}
            if request_text and trimmed.get("items")
            else None,
            replanning=True,
        )
        # The search's matches stay first in the library list.
        found["matches"] = plan.real_matches
        if change:
            request.session["notice"] = f"Planned again with your changes: {change}"
        result = real_idea_plan(found, plan.title, plan.kind)
        return page(request, db, "plan", idea_form=values, plan=result)

    @app.post("/forms/ideas/create", dependencies=mutation)
    async def create_from_plan(request: Request, db: DB):
        form = await request.form()
        values = idea_values(form)
        check_editor_inputs(request, db, form, values)
        mode = str(form.get("mode", "once"))
        if mode == "back":
            return page(request, db, "create", idea_form=values)
        plan = None
        try:
            plan = plan_from_form(form)
            if mode == "replan" and plan.operation == "real":
                return await replan_real(request, db, form, values, plan)
            if mode not in {"once", "next"}:
                raise ValueError("Choose Create now or Use for next automatic post")
            video = plan.operation in {"video", "video_edit"} or plan.real_format == "video"
            # Blank picks the newest logo; with none in the library, queueing explains how to add it.
            logo_id = str(form.get("logo_id", "")) if video else ""
            if video and request.state.editor and not logo_id:
                allowed_logos = logo_assets(
                    [
                        a
                        for a in db.scalars(
                            select(Asset).where(Asset.removed_at.is_(None)).order_by(Asset.created_at.desc())
                        )
                        if crm_access.editor_asset(a, request.state.actor)
                    ]
                )
                if not allowed_logos:
                    raise ValueError("Ask an admin to add a company logo before creating a video")
                logo_id = allowed_logos[0].id
            uploads = idea_uploads(db, values)
            sounds = [a.id for a in uploads if a.media["mime"].startswith("audio/")]
            pictures = [a.id for a in uploads if a.id not in sounds]
            options = {"website": False}
            duration = plan.duration
            if plan.operation == "real":
                pictures, prepared, duration, _ = real_selection(settings, form, plan)
                check_real_picks(request, db, pictures)
                sounds = [s for s in plan.real_sounds if s in sounds]
                options.update(real_format=plan.real_format, prepared_edit=prepared)
            elif plan.as_uploaded:
                options.update(as_uploaded=True, ambient_music=video and plan.ambient_music and not sounds)
            else:
                options.update(
                    website=values["website"] == "on",
                    audio_prompt=plan.soundtrack.strip() if video else "",
                    shots=plan.shots if plan.operation == "video" else [] if video else plan.shots[:1],
                )
            brief = CreativeBrief(
                campaign=plan.title,
                prompt=values["prompt"],
                operation=plan.operation,
                platforms=values["platforms"],
                facts_id=values["facts_id"],
                product=values["product"] or "company",
                kind=plan.kind,
                rights=values["rights"],
                owner=values["owner"],
                reference_ids=pictures,
                audio_reference_ids=sounds if video else [],
                duration=duration if video else 5,
                create_posts=True,
                workflow={"once": "immediate", "next": "next"}[mode],
                end_card_asset_id=logo_id,
                ad_only=bool(values["ad_only"]),
                **options,
            )
            await run_in_threadpool(queue_prompt, db, settings, brief, request.state.prompt_account)
            db.commit()
        except ValueError as exc:
            db.rollback()
            return page(
                request,
                db,
                "plan" if plan is not None else "create",
                error_message=friendly(exc),
                idea_form=values,
                plan=plan,
                status_code=400,
            )
        return RedirectResponse(
            "/admin/create#my-posts" if request.state.editor else "/admin/media-queue", status_code=303
        )
