"""Upload, edit, import, generate and manage library assets."""

import json

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from social.assets.rights import owner_value, usage_rights
from social.assets.upload_errors import describe_upload_error, upload_error_details
from social.studio.generation.video_rules import MUSIC_TAG

from ..db import now
from ..models import Asset
from ..monitoring import event
from ..provider_errors import ProviderError
from ..providers import Providers
from ..storage import ingest, storage
from .dependencies import DB, mutation
from .forms import media_form_arguments, media_form_values


def library_url(form):
    # Back to the library page with the same filters; only its own query keys are kept.
    from urllib.parse import parse_qsl, urlencode

    keys = {"type", "product", "source", "rights", "q", "sort", "page"}
    query = urlencode([(k, v) for k, v in parse_qsl(str(form.get("back", ""))[:2000]) if k in keys])
    return "/admin/assets" + ("?" + query if query else "") + "#library"


def install(app, settings, page, templates):
    @app.get("/admin/assets/compose", response_class=HTMLResponse)
    def library_composer(request: Request, db: DB):
        return page(
            request, db, "compose", asset_form={"asset_ids": request.query_params.getlist("asset_id")}
        )

    @app.get("/admin/assets/{asset_id}/edit", response_class=HTMLResponse)
    def edit_media(asset_id: str, request: Request, db: DB):
        asset = db.get(Asset, asset_id)
        if not asset:
            raise HTTPException(404, "Media not found")
        return page(request, db, "asset-edit", editing_asset=asset)

    @app.post("/forms/assets/{asset_id}/save-media", dependencies=mutation)
    async def save_media(asset_id: str, request: Request, db: DB):
        from social.assets.asset_edit import AssetEditConflict, edit_asset

        asset = db.get(Asset, asset_id)
        if not asset:
            raise HTTPException(404, "Media not found")
        form = await request.form()
        values = media_form_values(form) | {
            key: str(form.get(key, ""))
            for key in ("original_name", "revision", "real_customer_content", MUSIC_TAG)
        }
        try:
            arguments = media_form_arguments(values)
            # These two tags have dedicated controls in the editor.
            for key in ("brand_logo", "real_customer_content", MUSIC_TAG):
                arguments["tags"].pop(key, None)
                if values[key] == "on":
                    arguments["tags"][key] = True
            await run_in_threadpool(
                edit_asset,
                db,
                asset,
                arguments,
                original_name=values["original_name"],
                expected_revision=values["revision"],
                actor=request.state.actor,
            )
            db.commit()
        except (ValueError, SQLAlchemyError) as exc:
            db.rollback()
            status = (
                409
                if isinstance(exc, AssetEditConflict)
                else 503
                if isinstance(exc, SQLAlchemyError)
                else 400
            )
            message = (
                "The media details could not be saved. Try again shortly."
                if isinstance(exc, SQLAlchemyError)
                else str(exc)
            )
            return page(
                request,
                db,
                "asset-edit",
                editing_asset=asset,
                media_edit_values=values,
                error_message=message,
                status_code=status,
            )
        return RedirectResponse(f"/admin/assets/{asset_id}/edit?saved=1", status_code=303)

    @app.post("/forms/assets", dependencies=mutation)
    async def upload(request: Request, db: DB):
        form = await request.form()
        file = form.get("file")
        values = media_form_values(form)
        try:
            if len(form.getlist("file")) > 1:
                raise ValueError("Upload one file per request")
            if not isinstance(file, UploadFile) or not file.filename:
                raise ValueError("Choose a media file to upload")
            values["filename"] = file.filename
            arguments = media_form_arguments(values)
            if edition := form.get("series_edition"):
                from social.studio.series import episode_tags

                values["series_edition"] = edition
                arguments["tags"] |= episode_tags(file.filename, edition)
            if file.size is not None and file.size > settings.max_upload_bytes:
                raise ValueError(
                    f"The file exceeds the {settings.max_upload_bytes / 1_000_000:g} MB upload limit"
                )
            data = await file.read(settings.max_upload_bytes + 1)
            asset = await run_in_threadpool(ingest, db, settings, data, file.filename, **arguments)
            db.commit()
        except Exception as exc:
            return upload_failed(request, db, exc, upload_form=values)
        finally:
            await form.close()
        if request.headers.get("accept") == "application/json":
            return JSONResponse({"id": asset.id}, status_code=201)
        return RedirectResponse("/admin/assets", status_code=303)

    @app.post("/forms/assets/delete-files", dependencies=mutation)
    async def delete_media(request: Request, db: DB):
        from social.assets.library import delete_assets, outcome

        form = await request.form()
        try:
            result = await run_in_threadpool(
                delete_assets, db, settings, form.getlist("asset_ids"), request.state.actor
            )
        except ValueError as exc:
            db.rollback()
            return page(request, db, "assets", error_message=str(exc), status_code=400)
        request.session["notice"] = outcome(result)
        return RedirectResponse(library_url(form), status_code=303)

    @app.post("/forms/assets/restore-files", dependencies=mutation)
    async def restore_media(request: Request, db: DB):
        from social.assets.library import restore_assets

        form = await request.form()
        restored = restore_assets(db, form.getlist("asset_ids"))
        request.session["notice"] = (
            f"Restored {restored} file{'' if restored == 1 else 's'} to the library."
            if restored
            else "Nothing was restored: choose deleted files."
        )
        return RedirectResponse(library_url(form), status_code=303)

    @app.post("/forms/google-drive/files/{file_id}/import-again", dependencies=mutation)
    def import_drive_file_again(file_id: str, request: Request, db: DB):
        from sqlalchemy.orm.exc import StaleDataError

        from social.assets.drive_import import DriveError, import_again

        try:
            import_again(db, file_id)
        except DriveError as exc:
            db.rollback()
            raise HTTPException(404, str(exc)) from None
        except StaleDataError:
            db.rollback()
            raise HTTPException(409, "Import progress changed; retry this action") from None
        request.session["notice"] = (
            "The file will be imported on the next Google Drive scan, which starts shortly."
        )
        return RedirectResponse("/admin/assets#drive", status_code=303)

    def upload_failed(request, db, exc, *, upload_form=None, bucket_form=None):
        db.rollback()
        status, message = describe_upload_error(exc)
        event("asset_upload_failed", stage="import" if bucket_form else "save", **upload_error_details(exc))
        if upload_form is not None and request.headers.get("accept") == "application/json":
            return JSONResponse({"detail": message}, status_code=status)
        try:
            return page(
                request,
                db,
                "upload",
                error_message=message,
                upload_form=upload_form,
                bucket_form=bucket_form,
                status_code=status,
            )
        except SQLAlchemyError:
            db.rollback()
            return templates.TemplateResponse(
                request=request,
                name="upload_unavailable.html",
                context={"error_message": message},
                status_code=503,
            )

    @app.post("/forms/import-bucket-asset", dependencies=mutation)
    async def import_bucket_asset(request: Request, db: DB):

        form = await request.form()
        values = media_form_values(form)
        try:
            if settings.storage_backend != "s3":
                raise ValueError("Bucket import requires STORAGE_BACKEND=s3")
            key = values["key"].strip()
            if not key or len(key) > 1024:
                raise ValueError("Enter the existing bucket object key")
            arguments = media_form_arguments(values)
            arguments["tags"] = arguments["tags"] | {"imported_bucket_key": key}

            def import_existing():
                store = storage(settings)
                try:
                    if not 0 < store.head(key)["ContentLength"] <= settings.max_upload_bytes:
                        raise ValueError("Bucket object is empty or exceeds MAX_UPLOAD_BYTES")
                    ingest(db, settings, store.read(key), key, **arguments)
                    db.commit()
                finally:
                    store.client.close()

            await run_in_threadpool(import_existing)
        except Exception as exc:
            return upload_failed(request, db, exc, bucket_form=values)
        return RedirectResponse("/admin/assets", status_code=303)

    @app.post("/forms/google-drive", dependencies=mutation)
    async def configure_google_drive(request: Request, db: DB):
        from social.assets.drive_import import DriveError, save_source

        form = dict(await request.form())
        try:
            save_source(db, form)
        except DriveError as exc:
            db.rollback()
            return page(request, db, "assets", error_message=str(exc), drive_form=form, status_code=400)
        return RedirectResponse("/admin/assets", status_code=303)

    @app.post("/forms/google-drive/{action}", dependencies=mutation)
    def control_google_drive(action: str, db: DB):
        from sqlalchemy.orm.exc import StaleDataError

        from ..models import DriveSource

        source = db.get(DriveSource, 1)
        if not source or action not in {"pause", "resume", "scan"}:
            raise HTTPException(404, "Drive connection or action not found")
        if action == "pause":
            source.enabled = False
        else:
            source.enabled = True
            source.next_poll_at = now()
            source.error = ""
        # Even an already-paused action invalidates an in-flight worker snapshot.
        source.revision += 1
        try:
            db.commit()
        except StaleDataError:
            db.rollback()
            raise HTTPException(409, "Import progress changed; retry this action") from None
        return RedirectResponse("/admin/assets", status_code=303)

    @app.post("/forms/generate-asset", dependencies=mutation)
    async def generate_asset(request: Request, db: DB):
        form = await request.form()
        values = {key: str(form.get(key, "")) for key in ("prompt", "kind", "rights", "owner", "tags")}
        try:
            try:
                tags = json.loads(values["tags"] or "{}")
            except ValueError:
                raise ValueError('Tags must be a JSON object, for example {"campaign": "summer"}.') from None
            await run_in_threadpool(
                Providers(settings).generate_asset,
                db,
                values["prompt"],
                values["kind"],
                usage_rights(values["rights"]),
                tags,
                owner_value(values["owner"]),
            )
        except ValueError as exc:
            db.rollback()
            if isinstance(exc, ProviderError):
                event(
                    "asset_generation_failed",
                    provider=exc.provider,
                    category=exc.category,
                    upstream_status=exc.upstream_status,
                    request_id=exc.request_id,
                )
            return page(
                request,
                db,
                "upload",
                error_message=str(exc),
                asset_form=values,
                status_code=exc.status if isinstance(exc, ProviderError) else 400,
            )
        db.commit()
        return RedirectResponse("/admin/assets", status_code=303)
