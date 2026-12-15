"""Manage recurring campaigns and their media jobs."""

from typing import Annotated

from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select, update
from starlette.concurrency import run_in_threadpool

from social.publishing.lifecycle import PostConflict
from social.studio.media_queue import dismiss_completed, job_progress, queue_contents, recent_media_jobs
from social.studio.media_studio import resume_job
from social.studio.planning.creative_brief import CreativeBrief
from social.studio.planning.media_planning import queue_prompt
from social.studio.recovery import retry_step, task_failed
from social.studio.series import TULIA

from ..campaigns import campaign_revision, import_campaigns, lock_campaign, update_campaign, validate_campaign
from ..db import now
from ..models import MediaCampaign, MediaJob
from .dependencies import DB, mutation
from .forms import friendly
from .post_views import queue_location


def install(app, settings, page):
    @app.post("/forms/series-campaigns", dependencies=mutation)
    def add_series(request: Request, db: DB):
        try:
            result = import_campaigns(db, settings, TULIA, account=request.state.prompt_account)
            if errors := [r["reason"] for r in result["campaigns"] if r["status"] == "failed"]:
                raise ValueError(" ".join(errors))
        except ValueError as exc:
            db.rollback()
            return page(request, db, "media-studio", error_message=friendly(exc), status_code=400)
        count = sum(r["status"] == "created" for r in result["campaigns"])
        request.session["notice"] = (
            f"Added {count} paused campaign{'s' if count != 1 else ''}. Existing campaigns are unchanged."
        )
        return RedirectResponse("/admin/media-studio#recurring", status_code=303)

    @app.post("/forms/media-campaigns/{campaign_id}/tulia-facts", dependencies=mutation)
    def add_tulia_facts(campaign_id: str, request: Request, db: DB, facts_id: Annotated[str, Form()]):
        from social.studio.tulia_facts import upgrade_tulia_campaign

        campaign = lock_campaign(db, campaign_id)
        if not campaign:
            raise HTTPException(404, "Campaign not found")
        if campaign.brief.get("facts_id") != facts_id:
            raise HTTPException(409, "The campaign’s facts changed. Refresh before adding the Tulia facts.")
        try:
            sheet = upgrade_tulia_campaign(db, campaign)
            db.commit()
        except ValueError as exc:
            db.rollback()
            return page(request, db, "media-studio", error_message=friendly(exc), status_code=400)
        request.session["notice"] = f"Future Tulia Mini episodes will use {sheet.version}."
        return RedirectResponse(f"/admin/media-studio#campaign-{campaign_id}", status_code=303)

    @app.post("/api/media-jobs", dependencies=mutation)
    def create_media_job(payload: CreativeBrief, request: Request, db: DB):
        jobs = queue_prompt(db, settings, payload, request.state.prompt_account)
        db.commit()
        return {
            "jobs": [
                {
                    "id": j.id,
                    "platform": j.platform,
                    "platforms": list(j.brief.get("media_destinations", [j.platform])),
                    "state": j.state,
                }
                for j in jobs
                if j.state != "waiting_media"
            ]
        }

    @app.get("/api/media-jobs")
    def list_media_jobs(db: DB, campaign_id: str = "", queue_revision: bool = False):
        if queue_revision:
            return {"revision": queue_contents(db, campaign_id)["queue_revision"]}
        return [job_progress(*row) for row in recent_media_jobs(db, campaign_id)]

    @app.post("/forms/media-studio", dependencies=mutation)
    async def submit_creative(request: Request, db: DB):
        return await run_in_threadpool(save_creative, request, db, await request.form())

    @app.get("/admin/media-campaigns/{campaign_id}/edit", response_class=HTMLResponse)
    def edit_campaign(campaign_id: str, request: Request, db: DB):
        campaign = db.get(MediaCampaign, campaign_id)
        if not campaign:
            raise HTTPException(404, "Campaign not found")
        values = campaign.brief | {
            "campaign": campaign.name,
            "revision": campaign_revision(campaign),
            "website": "on" if campaign.brief.get("website", True) else "",
        }
        return page(request, db, "media-studio", editing_campaign=campaign, asset_form=values)

    @app.post("/forms/media-campaigns/{campaign_id}/save", dependencies=mutation)
    async def save_campaign(campaign_id: str, request: Request, db: DB):
        return await run_in_threadpool(save_creative, request, db, await request.form(), campaign_id)

    def save_creative(request, db, form, campaign_id=None):
        campaign = lock_campaign(db, campaign_id) if campaign_id else None
        if campaign_id and not campaign:
            raise HTTPException(404, "Campaign not found")
        stored = campaign.brief if campaign else {}
        mode = "recurring" if campaign else str(form.get("mode", "once"))
        lists = {key: form.getlist(key) for key in ("platforms", "reference_ids", "audio_reference_ids")}
        try:
            if campaign and form.get("revision") != campaign_revision(campaign):
                raise PostConflict(
                    "This campaign was edited after you opened it. Reload its settings before saving."
                )
            if mode not in {"once", "next", "recurring"}:
                raise ValueError("Choose Create now, Next automatic post, or Recurring campaign")
            values = {
                key: form.get(key, default)
                for key, default in {
                    "campaign": "",
                    "prompt": "",
                    "facts_id": "",
                    "rights": "",
                    "owner": "",
                    "audio_prompt": "",
                    "product": "company",
                    "operation": "image",
                    "kind": "promotional",
                    "duration": "5",
                    "interval_hours": "24",
                }.items()
            }
            for key, selected in lists.items():
                # Checkbox display order can differ from the campaign's saved reference order.
                previous = stored.get(key, [])
                values[key] = [i for i in previous if i in selected] + [
                    i for i in selected if i not in previous
                ]
            ad_only = form.get("ad_only") == "on"
            values.update(
                ad_only=ad_only,
                website=form.get("website") == "on",
                create_posts=campaign is not None or form.get("create_posts") == "on" or ad_only,
                workflow={"once": "immediate", "next": "next", "recurring": "automatic"}[mode],
            )
            brief = CreativeBrief.model_validate(
                stored | values, context={"stored": values["rights"] == stored.get("rights")}
            )
            if mode == "recurring":
                validate_campaign(db, settings, brief)
                if campaign:
                    update_campaign(db, campaign, brief)
                else:
                    db.add(
                        MediaCampaign(
                            name=brief.campaign,
                            brief=brief.model_dump() | request.state.prompt_account,
                            enabled=False,
                        )
                    )
            else:
                queue_prompt(db, settings, brief, request.state.prompt_account)
            db.commit()
        except ValueError as exc:
            db.rollback()
            return page(
                request,
                db,
                "media-studio",
                editing_campaign=campaign,
                error_message=friendly(exc),
                asset_form=dict(form)
                | lists
                | {"website": form.get("website", ""), "create_posts": form.get("create_posts", "")},
                status_code=409 if isinstance(exc, PostConflict) else 400,
            )
        if campaign:
            request.session["notice"] = f"Saved changes to {campaign.name}."
            return RedirectResponse(f"/admin/media-studio#campaign-{campaign.id}", status_code=303)
        return RedirectResponse(
            "/admin/media-studio" if mode == "recurring" else "/admin/media-queue", status_code=303
        )

    @app.post("/forms/media-campaigns/{campaign_id}", dependencies=mutation)
    def toggle_campaign(campaign_id: str, db: DB, enabled: Annotated[str, Form()] = ""):
        changed = db.execute(
            update(MediaCampaign)
            .where(MediaCampaign.id == campaign_id)
            .values(enabled=enabled == "true", error="")
        )
        if not changed.rowcount:
            raise HTTPException(404)
        db.commit()
        return RedirectResponse("/admin/media-studio", status_code=303)

    @app.post("/forms/media-jobs/{job_id}/{action}", dependencies=mutation)
    async def media_job_action(job_id: str, action: str, request: Request, db: DB):
        job = db.scalar(select(MediaJob).where(MediaJob.id == job_id).with_for_update())
        if not job:
            raise HTTPException(404)
        form = await request.form()
        try:
            if action == "resume":
                if task_failed(job):
                    raise ValueError(
                        "Runway already reported this task as failed. Use Generate again instead."
                    )
                resume_job(job)
            elif action == "resubmit":
                retry_step(db, job, form.get("prompt", ""), audio_model=form.get("audio_model", ""))
            elif action == "approve_scene":
                from social.studio.generation.scene_generation import approve_scene

                approve_scene(job, request.state.actor, form.get("note", ""))
            elif action == "reconcile" and job.state == "uncertain" and not job.task_id:
                import re

                task_id = str(form.get("task_id", ""))
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task_id):
                    raise ValueError("Enter the task ID returned by the original Runway submission")
                job.task_id, job.state, job.submitted_at, job.error = task_id, "running", now(), ""
            elif action == "cancel" and job.state in {"planned", "queued", "failed", "uncertain"}:
                # Conditional write prevents a late UI cancellation racing a provider submission.
                changed = db.execute(
                    update(MediaJob)
                    .where(MediaJob.id == job.id, MediaJob.state == job.state)
                    .values(state="cancelled")
                )
                if not changed.rowcount:
                    raise PostConflict("This media job has changed. Refresh before cancelling.")
                db.execute(
                    update(MediaJob)
                    .where(
                        MediaJob.brief["media_owner_id"].as_string() == job.id,
                        MediaJob.state == "waiting_media",
                    )
                    .values(state="cancelled")
                )
            elif action == "dismiss" and job.state == "complete":
                dismiss_completed(db, job, form.get("post_id") or None)
            else:
                raise ValueError("This job can't do that now. Refresh the page to see its current state.")
            db.commit()
        except (ValueError, PostConflict) as exc:
            db.rollback()
            return page(request, db, "media-queue", error_message=str(exc), status_code=400)
        return RedirectResponse(queue_location(request), status_code=303)
