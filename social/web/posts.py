"""Read, compose, review and revise Studio posts."""

import json

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from social.publishing.lifecycle import PostBusy, PostConflict
from social.publishing.post_actions import apply_action, compose_post
from social.studio.editing.clip_replace import replace_part
from social.studio.editing.media_changes import request_changes
from social.studio.media_queue import DELIVERY_STATES

from ..models import Asset, Post
from ..publishing import caption_editing, lifecycle, published
from ..storage import storage
from .dependencies import DB, mutation
from .post_views import (
    STUDIO_REVIEW_STATES,
    list_location,
    next_review,
    published_location,
    queue_location,
    source_query,
    studio_review_url,
)
from .studio_pages import availability_by_post, post_revision, recent_posts


class DraftInput(BaseModel):
    platform: str
    campaign: str
    asset_ids: list[str]
    facts_id: str
    product: str = "company"
    kind: str = "promotional"
    ad_only: bool = False


def visible_post(db, post_id, request):
    post = db.get(Post, post_id)
    if (
        not post
        or post.status == "deleted"
        or (request.state.editor and post.prompted_by != request.state.actor)
    ):
        raise HTTPException(404)
    return post


def install(app, settings, engine, page):
    @app.get("/api/posts/{post_id}/activity")
    def post_activity(post_id: str, request: Request, db: DB):
        post = visible_post(db, post_id, request)
        return {
            "processing": post.status == "publishing" or lifecycle.post_processing(engine, post_id),
            "status": post.status,
            "revision": post_revision(db, post_id),
        }

    @app.get("/posts/{post_id}", response_class=HTMLResponse)
    def detail(post_id: str, request: Request, db: DB):
        post = visible_post(db, post_id, request)
        if (request.query_params.get("source") == "ad-creative" and post.ad_only
                and post.status in STUDIO_REVIEW_STATES):
            return RedirectResponse(studio_review_url(post.id), status_code=303)
        return page(request, db, "post", post)

    @app.get("/posts/{post_id}/media/{asset_id}")
    def post_media(post_id: str, asset_id: str, request: Request, db: DB):
        post = visible_post(db, post_id, request)
        if asset_id not in post.asset_ids:
            raise HTTPException(404)
        asset = db.get(Asset, asset_id)
        if not asset:
            raise HTTPException(404)
        if settings.storage_backend == "local":
            return FileResponse(storage(settings).path(asset.storage_key), media_type=asset.media["mime"])
        from ..media import public_media

        return public_media(asset.storage_key, request)

    @app.get("/posts/{post_id}/repair-evidence/{clip}")
    def repair_evidence(post_id: str, clip: int, request: Request, db: DB):
        import io

        from fastapi.responses import Response
        from PIL import Image, ImageDraw

        from social.studio.editing.clip_replace import failed_vision, review_evidence, source_job
        from social.studio.editing.video_repair import evidence_frames

        post = visible_post(db, post_id, request)
        job = source_job(db, post)
        shot = (
            next((s for s in review_evidence(db, job, failed_vision(db, post)) if s["clip"] == clip), None)
            if job
            else None
        )
        if not shot:
            raise HTTPException(404)
        times = shot["times"]
        frames = evidence_frames(settings, db.get(Asset, shot["asset_id"]), times)
        if len(frames) != len(times):
            raise HTTPException(422, "Could not read the flagged frames")
        sheet = Image.new("RGB", (320 * len(times), 270), "#222222")
        draw = ImageDraw.Draw(sheet)
        for i, (at, frame) in enumerate(zip(times, frames, strict=True)):
            frame.thumbnail((320, 240))
            sheet.paste(frame, (i * 320 + (320 - frame.width) // 2, 0))
            draw.text((i * 320 + 6, 248), f"{at:g} s", fill="white")
        out = io.BytesIO()
        sheet.save(out, "JPEG", quality=88)
        return Response(
            out.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "private, no-store"}
        )

    @app.get("/api/posts")
    def list_posts(request: Request, db: DB):
        posts = recent_posts(db, actor=request.state.actor if request.state.editor else None, limit=500)
        availability = availability_by_post(db, posts)
        return [
            {
                "id": p.id,
                "platform": p.platform,
                "status": p.status,
                "ad_only": p.ad_only,
                "caption": p.caption,
                "prompted_by": p.prompted_by,
                "prompted_by_label": p.prompted_by_label,
                "scheduled_at": p.scheduled_at,
                "url": p.live_url,
                "dry_run": p.dry_run,
                "availability": (
                    {
                        "state": a.state,
                        "reason": a.reason,
                        "checked_at": a.checked_at,
                        "last_seen_at": a.last_seen_at,
                        "next_check_at": a.next_check_at,
                    }
                    if (a := availability.get(p.id))
                    else None
                ),
            }
            for p in posts
        ]

    @app.post("/api/posts", dependencies=mutation)
    def new_post(payload: DraftInput, db: DB):
        values = payload.model_dump()
        try:
            post = compose_post(db, settings, values)
        except ValueError as exc:
            db.rollback()
            raise HTTPException(400, str(exc)) from None
        return {"id": post.id, "status": post.status}

    @app.post("/api/posts/{post_id}/{action}", dependencies=mutation)
    def post_action(
        post_id: str,
        action: str,
        request: Request,
        db: DB,
        parts: list[dict] | None = None,
        revision_request: str = "",
        reviewed_digest: str = "",
        confirmed_removed: bool = False,
        ad_platform: str | None = None,
        source_asset_id: str | None = None,
        ad_audience: str | None = None,
        note: str = "",
    ):
        post = visible_post(db, post_id, request)
        return apply_action(
            db,
            settings,
            post,
            action,
            request.state.actor,
            parts,
            revision_request,
            reviewed_digest,
            confirmed_removed,
            ad_platform,
            source_asset_id,
            ad_audience,
            note,
        )

    @app.post("/forms/posts", dependencies=mutation)
    async def compose(request: Request, db: DB):
        form = await request.form()
        values = {k: str(form.get(k, "")) for k in ("campaign", "platform", "kind", "product", "facts_id")}
        values["asset_ids"] = form.getlist("asset_ids")
        values["ad_only"] = form.get("ad_only") == "on"
        try:
            post = await run_in_threadpool(compose_post, db, settings, values)
        except ValueError as exc:
            db.rollback()
            return page(request, db, "compose", error_message=str(exc), asset_form=values, status_code=400)
        return RedirectResponse(f"/posts/{post.id}", status_code=303)

    @app.post("/forms/posts/{post_id}/clips/{part}/regenerate", dependencies=mutation)
    @app.post("/forms/posts/{post_id}/parts/{part}/regenerate", dependencies=mutation)
    async def regenerate_part(post_id: str, part: str, request: Request, db: DB):
        post = visible_post(db, post_id, request)
        form = await request.form()
        try:
            if lifecycle.post_processing(engine, post_id):
                raise PostBusy("This post is being processed")
            await run_in_threadpool(
                replace_part, db, post, part, str(form.get("prompt", "")), request.state.actor
            )
        except PostBusy:
            db.rollback()
            return page(request, db, "post", post, post_busy=True, status_code=202)
        except PostConflict:
            db.rollback()
            query = source_query(request.query_params.get("source"), request.query_params.get("campaign_id"))
            return RedirectResponse(f"/posts/{post_id}{query}", status_code=303)
        except ValueError as exc:
            db.rollback()
            return page(request, db, "post", post, error_message=str(exc), status_code=400)
        return RedirectResponse(queue_location(request), status_code=303)

    @app.post("/forms/posts/{post_id}/change-media", dependencies=mutation)
    async def change_media(post_id: str, request: Request, db: DB):
        post = visible_post(db, post_id, request)
        form = await request.form()
        text = str(form.get("change_request", ""))
        picks = list(dict.fromkeys(str(i) for i in form.getlist("real_media")))
        try:
            if lifecycle.post_processing(engine, post_id):
                raise PostBusy("This post is being processed")
            await run_in_threadpool(request_changes, db, settings, post, text, request.state.actor, picks)
        except PostBusy:
            db.rollback()
            return page(request, db, "post", post, post_busy=True, status_code=202)
        except PostConflict:
            db.rollback()
            query = source_query(request.query_params.get("source"), request.query_params.get("campaign_id"))
            return RedirectResponse(f"/posts/{post_id}{query}", status_code=303)
        except ValueError as exc:
            db.rollback()
            return page(
                request,
                db,
                "post",
                post,
                error_message=str(exc),
                status_code=400,
                post_values={"change_request": text[:2000], "change_picks": picks},
            )
        return RedirectResponse(queue_location(request), status_code=303)

    @app.post("/forms/posts/{post_id}/published/{action}", dependencies=mutation)
    async def manage_published(post_id: str, action: str, request: Request, db: DB):
        post = db.get(Post, post_id)
        if not post:
            raise HTTPException(404)
        form = await request.form()
        actor, version = request.state.actor, str(form.get("version", ""))
        query = source_query(request.query_params.get("source"), request.query_params.get("campaign_id"))
        listing = list_location("published-posts", request.query_params.get("campaign_id"))
        confirmed = form.get("confirmed") == "on"
        x_id = str(form.get("x_id", "")).strip()
        values = {"manage_open": True}
        if post.status == "deleted":
            return RedirectResponse(listing, status_code=303)
        if post.status != "published":
            raise HTTPException(409, "This post has not been published.")
        try:
            if action == "rewrite":
                notes = str(form.get("instructions", ""))
                values["rewrite_notes"] = notes[:2000]
                parts = await run_in_threadpool(published.rewrite, db, settings, post, version, notes)
                values.update(edit_parts=parts, rewrite_ready=True, edit_version=version)
            elif action == "preview":
                parts = caption_editing.form_parts(form)
                values["edit_parts"] = parts
                entry = await run_in_threadpool(published.preview, db, settings, post, actor, version, parts)
                values.update(
                    caption_preview=entry.request["caption"], prepared_step=entry.step, edit_version=version
                )
            elif action == "resolve":
                if not confirmed:
                    raise ValueError("Confirm that you checked the post on its original platform.")
                await run_in_threadpool(
                    published.reconcile,
                    db,
                    settings,
                    post,
                    actor,
                    str(form.get("entry", "")),
                    str(form.get("outcome", "")),
                    x_id,
                )
                request.session["notice"] = "Saved the outcome you verified on the platform."
            elif action in {"apply-caption", "record-caption", "delete", "record-delete"}:
                caption = action.endswith("caption")
                step = str(form.get("entry", ""))
                await run_in_threadpool(
                    published.apply,
                    db,
                    settings,
                    post,
                    actor,
                    version,
                    "caption" if caption else "delete",
                    entry_id=step,
                    native=action.startswith("record-"),
                    confirmed=confirmed,
                    x_id=x_id,
                )
                request.session["notice"] = (
                    "Published caption updated." if caption else "Published post deleted."
                )
            else:
                raise HTTPException(404)
        except ValueError as exc:
            db.rollback()
            if post.status == "deleted":
                return RedirectResponse(listing, status_code=303)
            if action in {"apply-caption", "record-caption"} and version == published.revision(db, post):
                preview = published.saved_preview(db, post, actor, version, step)
                if preview:
                    values.update(
                        edit_parts=preview.request["parts"],
                        caption_preview=preview.request["caption"],
                        prepared_step=preview.step,
                        platform_declined=preview.state == "rejected",
                    )
            return page(
                request,
                db,
                "post",
                post,
                error_message=str(exc),
                post_values=values,
                status_code=409 if isinstance(exc, PostConflict) else 400,
            )
        if action in {"rewrite", "preview"}:
            return page(request, db, "post", post, post_values=values)
        return RedirectResponse(
            listing if post.status == "deleted" else f"/posts/{post_id}{query}#manage-publication",
            status_code=303,
        )

    @app.post("/forms/posts/{post_id}/suggest-caption", dependencies=mutation)
    async def suggest_caption(post_id: str, request: Request, db: DB):
        # The same editor as a published post: the suggestion fills the paragraphs; nothing is saved yet.
        post = visible_post(db, post_id, request)
        form = await request.form()
        notes = str(form.get("instructions", ""))
        values = {"rewrite_notes": notes[:2000]}
        try:
            if lifecycle.post_processing(engine, post_id):
                raise PostBusy("This post is being processed")
            parts = await run_in_threadpool(caption_editing.suggest, db, settings, post, notes)
            values.update(edit_parts=parts, rewrite_ready=True)
        except PostBusy:
            db.rollback()
            return page(request, db, "post", post, post_busy=True, status_code=202)
        except PostConflict:
            db.rollback()
            query = source_query(request.query_params.get("source"), request.query_params.get("campaign_id"))
            return RedirectResponse(f"/posts/{post_id}{query}", status_code=303)
        except ValueError as exc:
            db.rollback()
            return page(
                request, db, "post", post, error_message=str(exc), post_values=values, status_code=400
            )
        return page(request, db, "post", post, post_values=values)

    @app.post("/forms/posts/{post_id}/{action}", dependencies=mutation)
    async def form_action(post_id: str, action: str, request: Request, db: DB):
        form = await request.form()
        source = request.query_params.get("source")
        campaign_id = request.query_params.get("campaign_id")
        query = source_query(source, campaign_id)
        queue_delete = action == "delete" and form.get("return_to") == "/admin/media-queue"
        after_delete = list_location(source, campaign_id) if query else "/"
        if queue_delete:
            after_delete = queue_location(request)
        post = db.get(Post, post_id)
        if post and post.status == "deleted" and action == "delete" and (queue_delete or query):
            return RedirectResponse(after_delete, status_code=303)
        if not post or post.status == "deleted":
            raise HTTPException(404)
        parts = json.loads(form["parts"]) if "parts" in form else None
        if "part_text" in form:  # The paragraph caption editor.
            parts = caption_editing.form_parts(form)
        try:
            if lifecycle.post_processing(engine, post_id):
                raise PostBusy("This post is being processed")
            result = await run_in_threadpool(
                apply_action,
                db,
                settings,
                post,
                action,
                request.state.actor,
                parts,
                str(form.get("revision_request", "")),
                str(form.get("reviewed_digest", "")),
                form.get("confirmed_removed") == "on",
                form.get("ad_platform"),
                form.get("source_asset_id") or None,
                form.get("ad_audience") or None,
                str(form.get("note", "")),
            )
        except PostBusy:
            db.rollback()
            if queue_delete:
                return page(
                    request,
                    db,
                    "media-queue",
                    error_message="This post is being processed. Try again when it finishes.",
                    status_code=409,
                )
            return page(request, db, "post", post, post_busy=True, status_code=202)
        except PostConflict as exc:
            db.rollback()
            if db.get(Post, post_id).status == "deleted":
                return RedirectResponse(after_delete, status_code=303)
            if queue_delete:
                return page(request, db, "media-queue", error_message=str(exc), status_code=409)
            # Another tab or the worker completed the action; display its saved result.
            return RedirectResponse(f"/posts/{post_id}{query}", status_code=303)
        except ValueError as exc:
            db.rollback()
            if queue_delete:
                return page(request, db, "media-queue", error_message=str(exc), status_code=400)
            typed = {"edit_parts": parts} if "part_text" in form else None  # Keep the editor's wording.
            return page(request, db, "post", post, error_message=str(exc), status_code=400, post_values=typed)
        if action == "restart" and post.status == "deleted":
            return RedirectResponse(f"/admin/create?from_post={post.id}", status_code=303)
        if action == "approve_anyway" and post.status == "held":
            request.session["notice"] = "A required check still blocks this post. Review the findings below."
        if (
            action in {"approve", "approve_anyway"}
            and not post.ad_only
            and source == "media-queue"
            and post.status in DELIVERY_STATES
        ):
            following = next_review(db, post, campaign_id)
            request.session["notice"] = (
                f"Approved {post.campaign} for {post.platform}. Track delivery in Published posts."
            )
            target = f"/posts/{following}{query}" if following else published_location(post, campaign_id)
            return RedirectResponse(target, status_code=303)
        return RedirectResponse(
            after_delete if post.status == "deleted" else f"/posts/{result['id']}{query}", status_code=303
        )
