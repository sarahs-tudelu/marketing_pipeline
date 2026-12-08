"""Studio controls, approved facts and platform connections."""

import secrets
from urllib.parse import parse_qs, urlsplit

import yaml
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

from .. import connections
from ..ads.platforms import AD_OAUTH
from ..facts import save_facts
from ..models import Account, Control
from ..monitoring import event, set_kill
from .dependencies import DB, mutation


def return_to(form, default):
    # Only fixed in-app pages; never an arbitrary redirect target.
    target = str(form.get("return_to", ""))
    return target if target in {"/", "/admin/automation", "/admin/connections", "/admin/queues"} else default


def install(app, settings, templates):
    @app.post("/forms/live-platform", dependencies=mutation)
    async def live_platform(request: Request, db: DB):
        form = await request.form()
        platform, value = str(form.get("platform", "")), str(form.get("enabled", ""))
        account = db.get(Account, platform)
        if not account or value not in {"true", "false"}:
            raise HTTPException(400, "Select a platform and a valid live-posting setting")
        enabled = value == "true"
        if enabled:
            if not connections.live_controls_available(settings):
                raise HTTPException(400, "Configure authenticated access before enabling live posting")
            if not connections.account_connected(settings, account):
                raise HTTPException(400, "Connect and validate this platform before enabling live posting")
            if reason := connections.saved_pinterest_scope_error(settings, account):
                raise HTTPException(400, reason)
        account.live_enabled = enabled
        db.commit()
        event("platform_live_changed", platform=platform, enabled=enabled, actor=request.state.actor)
        return RedirectResponse(return_to(form, "/admin/connections"), status_code=303)

    @app.post("/forms/automation", dependencies=mutation)
    async def automation_control(request: Request, db: DB):
        form = await request.form()
        value = str(form.get("enabled", ""))
        if value not in {"true", "false"}:
            raise HTTPException(400, "Choose a valid automatic-post setting")
        control = db.get(Control, 1)
        control.automation_enabled = value == "true"
        db.commit()
        event("automation_changed", enabled=control.automation_enabled, actor=request.state.actor)
        return RedirectResponse(return_to(form, "/admin/connections#automation-controls"), status_code=303)

    @app.post("/forms/control", dependencies=mutation)
    async def control(request: Request, db: DB):
        form = await request.form()
        if form.get("enabled") not in {"true", "false"}:
            raise HTTPException(400, "Choose Pause or Resume.")
        if form.get("platform"):
            account = db.get(Account, form["platform"])
            if not account:
                raise ValueError("Unknown platform")
            paused = form["enabled"] == "true"
            if account.paused and not paused:
                if settings.wants_live(account.platform, account):
                    if reason := connections.saved_pinterest_scope_error(settings, account):
                        raise HTTPException(400, reason)
                account.failure_count = 0
            account.paused = paused
            db.commit()
        else:
            set_kill(db, form["enabled"] == "true", request.state.actor)
        return RedirectResponse(
            return_to(form, "/admin/connections" if form.get("platform") else "/"), status_code=303
        )

    @app.post("/forms/facts", dependencies=mutation)
    async def facts_editor(request: Request, db: DB):
        form = await request.form()
        save_facts(db, yaml.safe_load(form["document"]))
        db.commit()
        return RedirectResponse("/admin/facts", status_code=303)

    @app.post("/oauth/{platform}/connect", dependencies=mutation)
    def connect(platform: str, request: Request, db: DB, sponsored_posts: bool = False):
        request.session.setdefault("browser_nonce", secrets.token_urlsafe(32))
        url = connections.begin(
            db, settings, platform, request.session["browser_nonce"], sponsored_posts=sponsored_posts
        )
        if platform == "x" and sponsored_posts:
            request.session["x_ads_state"] = parse_qs(urlsplit(url).query)["state"][0]
        # Chrome applies form-action 'self' to cross-origin POST redirects too.
        # Finish the protected POST here, then navigate from a same-origin page.
        return templates.TemplateResponse(
            request=request,
            name="oauth_handoff.html",
            context={
                "authorize_url": url,
                "platform_name": {
                    **AD_OAUTH,
                    "x": "X",
                    "linkedin": "LinkedIn",
                    "linkedin_ads": "LinkedIn Advertising",
                    "tiktok": "TikTok",
                    "youtube": "YouTube",
                }.get(platform, platform.title()),
            },
        )

    @app.get("/oauth/{platform}/callback")
    def oauth_callback(
        platform: str, request: Request, db: DB, state: str = "", code: str = "", error: str = ""
    ):
        if error or not code:
            raise HTTPException(400, "Authorization was declined or incomplete")
        try:
            connections.callback(
                db, settings, platform, state, code, request.session.get("browser_nonce", "")
            )
        except connections.OAuthStateError as exc:
            if "text/html" not in request.headers.get("accept", ""):
                raise
            request.session["notice"] = str(exc)
        from_x_ads = platform == "x" and state and request.session.get("x_ads_state") == state
        if from_x_ads:
            request.session.pop("x_ads_state")
        return RedirectResponse(
            "/admin/ads?tab=connections" if platform in AD_OAUTH or from_x_ads else "/admin/connections",
            status_code=303,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @app.post("/forms/meta", dependencies=mutation)
    async def meta(request: Request, db: DB):
        form = await request.form()
        await run_in_threadpool(
            connections.save_meta, db, settings, form["token"], form["page_id"], form["instagram_id"]
        )
        return RedirectResponse("/admin/connections", status_code=303)

    @app.post("/forms/import-meta", dependencies=mutation)
    async def import_meta(request: Request, db: DB):
        await run_in_threadpool(connections.import_meta_from_env, db, settings, force=True)
        return RedirectResponse("/admin/connections", status_code=303)

    @app.post("/forms/disconnect/{platform}", dependencies=mutation)
    def disconnect(platform: str, db: DB):
        account = db.get(Account, platform)
        if not account:
            raise HTTPException(404)
        account.credentials, account.validated_at, account.expires_at = "", None, None
        account.refresh_expires_at, account.auth_error, account.paused = None, "Disconnected", True
        db.commit()
        return RedirectResponse("/admin/connections", status_code=303)
