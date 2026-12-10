"""Request-scoped database sessions and CSRF protection."""

import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from social.assets.upload_errors import describe_upload_error, upload_error_details
from social.reporting.usage import flush as flush_usage

from ..monitoring import event


def db_session(request: Request):
    with request.app.state.factory() as db:
        yield db
        # Work the request didn't commit is discarded, as closing the session would; then the AI requests
        # it made are saved for Settings → Usage.
        db.rollback()
        flush_usage(db)


DB = Annotated[Session, Depends(db_session)]


async def csrf(request: Request):
    supplied = request.headers.get("x-csrf-token", "")
    if not supplied and request.headers.get("content-type", "").split(";")[0] in {
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    }:
        try:
            supplied = str((await request.form()).get("csrf", ""))
        except OSError as exc:
            status, message = describe_upload_error(exc)
            event("asset_upload_failed", stage="receive", **upload_error_details(exc))
            raise HTTPException(status, message) from None
    expected = request.session.get("csrf", "")
    if not expected or not secrets.compare_digest(supplied, expected):
        raise HTTPException(403, "CSRF token missing or invalid")


mutation = [Depends(csrf)]
