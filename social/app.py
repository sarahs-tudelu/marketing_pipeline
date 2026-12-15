import base64
import hashlib
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from . import connections, crm_access
from .attention import attention_query
from .config import get_settings
from .db import make_engine, schema_gaps, sessions
from .facts import load_facts
from .models import Post
from .monitoring import event, setup_logging
from .publishing import lifecycle
from .publishing.lifecycle import PostConflict
from .publishing.pipeline import bootstrap
from .reporting import website
from .reporting.charts import chart_value, spark
from .reporting.usage import PERIODS as USAGE_PERIODS
from .reporting.usage import flush as flush_usage
from .reporting.usage import sync as sync_usage
from .web import assets, campaigns, ideas, posts
from .web import settings as settings_routes
from .web.dependencies import DB, csrf, db_session, mutation
from .web.post_views import STUDIO_REVIEW_STATES, source_query, studio_review_url, workspace_navigation
from .web.posts import DraftInput as DraftInput
from .web.studio_pages import page_context, post_context


def money(value):
    """$1,234 / $12.34 / $0.042, or a dash when unknown."""
    if value is None:
        return "—"
    if abs(value) >= 1000:
        return f"${value:,.0f}"
    if abs(value) >= 1 or value == 0:
        return f"${value:,.2f}"
    return f"${value:.3f}"


def compact(value):
    """1,284 / 12.9K / 4.2M."""
    if value is None:
        return "—"
    for threshold, divisor, suffix in (
        (1_000_000_000, 1_000_000_000, "B"),
        (1_000_000, 1_000_000, "M"),
        (10_000, 1_000, "K"),
    ):
        if abs(value) >= threshold:
            return f"{value / divisor:.1f}".rstrip("0").rstrip(".") + suffix
    return f"{value:,.0f}"


def percent(value, digits=1):
    return "—" if value is None else f"{value * 100:.{digits}f}%"


def create_app(settings=None):
    settings = settings or get_settings()
    engine = make_engine(settings.database_dsn)
    factory = sessions(engine)
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    from .ads.platforms import PAID_ONLY
    templates.env.globals["paid_only_platforms"] = PAID_ONLY
    from .ads.audiences import AUDIENCES
    templates.env.globals["ad_audiences"] = AUDIENCES
    from social.ads.workspace.views import TABS

    from .ads.web import MENU, PAGES
    templates.env.globals.update(ads_menu=MENU, ads_pages=PAGES, ads_tabs=TABS)

    from .config import PLATFORM_NAMES, platform_name

    # A place Studio posts to, or an ad destination with no channel of its own: YouTube, Google Ads.
    templates.env.filters["platform"] = lambda name: ({**PAID_ONLY, **PLATFORM_NAMES}).get(name) or platform_name(name)
    # The advertiser a line or an ad belongs to: YouTube Ads, which is placed through Google Ads.
    templates.env.filters["ad_platform"] = lambda name: PAID_ONLY.get(name) or platform_name(name)
    from .studio.editing.video_repair import REPAIR_LABELS
    templates.env.globals["repair_labels"] = REPAIR_LABELS
    templates.env.globals["source_query"] = source_query
    from .assets.provenance import is_screen_recording
    templates.env.globals["is_screen_recording"] = is_screen_recording
    templates.env.globals["studio_review_url"] = studio_review_url
    templates.env.globals["studio_review_states"] = STUDIO_REVIEW_STATES
    templates.env.filters["money"] = money
    templates.env.filters["compact"] = compact
    templates.env.filters["percent"] = percent
    templates.env.filters["spark"] = spark
    templates.env.filters["chart_value"] = chart_value
    static_dir = Path(__file__).parent / "static"
    static_version = hashlib.sha256(
        b"".join((static_dir / name).read_bytes() for name in ("studio.js", "studio.css", "charts.js"))
    ).hexdigest()[:12]
    settings.media_dir.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def lifespan(app):
        setup_logging()
        with factory() as db:
            bootstrap(db)
            load_facts(db, settings.facts_path)
            db.commit()
            await run_in_threadpool(connections.import_meta_from_env, db, settings)
        yield
        if settings.storage_backend == "s3":
            app.state.media_store.client.close()
        engine.dispose()

    app = FastAPI(title="Tudelu Social Studio", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings, app.state.factory = settings, factory
    app.include_router(website.router)

    @app.middleware("http")
    async def auth(request: Request, call_next):
        path = request.url.path
        if path == website.PATH and request.method == "POST":
            if not website.authorized(settings, request):
                return JSONResponse({"detail": "Website authentication required"}, status_code=401)
            return await call_next(request)
        public_media = path.startswith("/media/") and (
            settings.auth_mode != "crm" or (
                settings.media_base_url and request.url.hostname == urlsplit(settings.media_base_url).hostname
                and request.url.hostname != urlsplit(settings.app_base_url).hostname
            )
        )
        if path == "/health" or path.startswith("/static/") or public_media:
            response = await call_next(request)
            if path.startswith("/media/"):
                response.headers["Cache-Control"] = (
                    "public, max-age=31536000, immutable"
                    if response.status_code in {200, 206, 304}
                    else "no-store"
                )
                response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        if settings.auth_mode != "crm" and path.startswith("/oauth/") and path.endswith("/callback"):
            return await call_next(request)  # Bound state + signed session checked at callback.
        user = "local-developer"
        valid = False
        request.state.editor = False
        if settings.auth_mode == "crm":
            try:
                user, label, role = await crm_access.identity(settings, request.cookies.get(settings.crm_session_cookie))
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers={"Cache-Control": "no-store"})
            if request.session.get("crm_actor") != user:
                request.session.clear()
                request.session["crm_actor"] = user
            request.state.editor = role == "editor"
            if request.state.editor and not crm_access.editor_route(request.method, path):
                return JSONResponse({"detail": "Access denied"}, status_code=403, headers={"Cache-Control": "no-store"})
            if request.state.editor and path == "/":
                return RedirectResponse("/admin/create", status_code=303, headers={"Cache-Control": "no-store"})
            valid = True
        elif settings.auth_mode == "dev":
            valid = request.client is not None and request.client.host in {"127.0.0.1", "::1", "testclient"}
        elif settings.auth_mode == "basic":
            try:
                scheme, encoded = request.headers.get("authorization", "").split(" ", 1)
                username, password = base64.b64decode(encoded, validate=True).decode().split(":", 1)
                valid = (
                    scheme.lower() == "basic"
                    and secrets.compare_digest(username, settings.admin_username)
                    and secrets.compare_digest(password, settings.admin_password.get_secret_value())
                )
                user = username
            except (ValueError, UnicodeError):
                pass
        else:
            # SSO terminates at the trusted proxy; it must strip and replace both headers.
            supplied = request.headers.get("x-tudelu-proxy-secret", "")
            user = request.headers.get("x-authenticated-user", "")
            valid = bool(user) and secrets.compare_digest(
                supplied, settings.proxy_auth_secret.get_secret_value()
            )
        if not valid:
            return JSONResponse(
                {"detail": "Internal login required"},
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="Tudelu"'},
            )
        request.state.actor = user
        request.state.prompt_account = {
            "prompted_by": user if settings.auth_mode == "crm" else f"{settings.auth_mode}:{user}",
            "prompted_by_label": label if settings.auth_mode == "crm" else user,
        }
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; img-src 'self' data: https:; "
            "media-src 'self' https:; form-action 'self'; frame-ancestors 'none'"
        )
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret.get_secret_value() or secrets.token_urlsafe(32),
        same_site="lax",
        https_only=settings.environment == "production" or settings.app_base_url.startswith("https://"),
        max_age=3600,
    )
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    if settings.storage_backend == "local":
        app.mount("/media", StaticFiles(directory=settings.media_dir), name="media")
    else:
        from .media import router as media_router
        from .storage import S3Store

        app.state.media_store = S3Store(settings)
        app.include_router(media_router)

    from .events.convention_web import install as install_conventions

    install_conventions(app, settings, db_session, csrf)

    from .ads.web import install as install_ads

    install_ads(app, settings, db_session, csrf)

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(PostConflict)
    async def post_conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.get("/health")
    def health():
        try:
            gaps = schema_gaps(engine)
        except SQLAlchemyError as exc:
            event("database_health_failed", error_type=type(exc).__name__)
            return JSONResponse(
                {"status": "not_ready", "detail": "Database unavailable."},
                status_code=503,
            )
        if gaps["missing_tables"] or gaps["missing_columns"]:
            event("database_schema_incomplete", **gaps)
            return JSONResponse(
                {
                    "status": "not_ready",
                    "detail": "Database migration required. Run alembic upgrade head with the current image.",
                },
                status_code=503,
            )
        return {"status": "ok"}

    def page(
        request, db, view, post=None, *, error_message="", post_busy=False, status_code=200, post_values=None,
        **form_values,
    ):
        request.session.setdefault("csrf", secrets.token_urlsafe(32))
        request.session.setdefault("browser_nonce", secrets.token_urlsafe(32))
        context = page_context(request, db, settings, view, **form_values)
        if post is not None:
            context.update(post_context(db, settings, post, editor=request.state.editor))
            context.update(post_values or {})  # What the admin typed, kept when the action failed.
            if not request.state.editor:
                context.update(workspace_navigation(db, post, request.query_params))
                context["post_busy"] = post_busy or post.status == "publishing" or lifecycle.post_processing(engine, post.id)
        context.update(
            csrf=request.session["csrf"],
            static_version=static_version,
            error_message=error_message,
            notice=request.session.pop("notice", ""),  # Set by the action that redirected here.
        )
        return templates.TemplateResponse(
            request=request,
            name="editor.html" if request.state.editor else "studio.html",
            status_code=status_code,
            context=context,
        )

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, db: DB):
        return page(request, db, "dashboard")

    @app.get("/admin/{view}", response_class=HTMLResponse)
    def admin(view: str, request: Request, db: DB):
        if view == "automation":
            return RedirectResponse("/admin/connections#automation-controls", status_code=303)
        if view == "compose":
            return RedirectResponse("/admin/assets/compose", status_code=303)
        if view not in {
            "connections",
            "queues",
            "assets",
            "upload",
            "facts",
            "analytics",
            "conventions",
            "ads",
            "create",
            "media-queue",
            "published-posts",
            "posts",
            "media-studio",
            "usage",
        }:
            raise HTTPException(404)
        if view == "usage":
            flush_usage(db)  # Show requests made moments ago.
        if view == "upload" and request.query_params.get("logo") == "square":
            # From Ads Optimizer: the square logo Google Demand Gen ads carry.
            return page(request, db, view, upload_form={"source": "company", "rights": "public", "ad_logo": "on"})
        return page(request, db, view)

    @app.post("/forms/usage/sync", dependencies=mutation)
    async def refresh_usage(request: Request, db: DB):
        days = str((await request.form()).get("days", "30"))
        await run_in_threadpool(sync_usage, db, settings)
        query = f"?days={days}" if days.isdigit() and int(days) in USAGE_PERIODS else ""
        return RedirectResponse("/admin/usage" + query, status_code=303)

    @app.get("/api/session")
    def session(request: Request):
        request.session.setdefault("csrf", secrets.token_urlsafe(32))
        return {"csrf": request.session["csrf"]}

    @app.get("/api/attention-count")
    def attention_count(db: DB):
        return {"count": db.scalar(attention_query(func.count(Post.id)))}

    assets.install(app, settings, page, templates)
    campaigns.install(app, settings, page)
    ideas.install(app, settings, page)
    posts.install(app, settings, engine, page)
    settings_routes.install(app, settings, templates)

    return app


_application = None


async def app(scope, receive, send):
    """Load deployment secrets at ASGI startup, never as an import side effect."""
    global _application
    if _application is None:
        _application = create_app()
    await _application(scope, receive, send)
