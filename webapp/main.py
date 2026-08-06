"""FastAPI application assembly for the multi-tenant execution platform.

    & venv\\Scripts\\python.exe -m uvicorn webapp.main:app --reload
    & venv\\Scripts\\python.exe -m webapp.main            (same thing, no reload)

What this module owns, and nothing else:

* building the :class:`~fastapi.FastAPI` instance and its lifespan
* mounting ``/static`` and configuring the Jinja2 environment for its own
  error pages
* including the ``auth`` / ``dashboard`` / ``hooks`` routers
* creating tables at startup
* ``GET /health`` - unauthenticated, for a load balancer or ``docker healthcheck``
* friendly 404 / 405 / 500 pages that respect the caller (HTML for a browser,
  JSON for the webhook and health endpoints)
* baseline response security headers

It owns no routes of its own beyond ``/health`` and ``/favicon.ico``: ``/`` is
served by ``webapp.dashboard``.

ROUTER IMPORTS ARE DEFENSIVE, NOT SILENT
----------------------------------------
The three routers are developed in parallel with this file, so a missing or
half-written module must not brick the whole app during development. Every
failure is logged at ERROR with the full traceback and recorded in
``app.state.router_errors``; ``/health`` then reports ``degraded`` with a 503.
In production (``WEBAPP_DEBUG=0`` / ``WEBAPP_ENV=production``) a failed router
import is re-raised and the process refuses to start - a payment page that
quietly 404s is worse than one that never comes up.
"""

from __future__ import annotations

import importlib
import logging
import os
import sys
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, NamedTuple, Optional

from fastapi import FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler as default_http_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text as sql_text
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from . import db as db_module
from .deps import install_auth_redirect_handler
from .settings import settings

__all__ = [
    "app",
    "create_app",
    "APP_NAME",
    "ROUTER_MODULES",
    "RouteInfo",
    "iter_routes",
    "route_paths",
]

logger = logging.getLogger("webapp")

APP_NAME = "Algo Execution"

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

#: Routers to mount, in order. ``(module suffix, human label)``.
#: ``webapp.dashboard`` owns ``/`` - this module must not add a root route.
ROUTER_MODULES: tuple[tuple[str, str], ...] = (
    ("auth", "authentication (/login, /register, /logout)"),
    ("dashboard", "console (/, /dashboard, /credentials, /settings, ...)"),
    ("hooks", "TradingView webhook (/hook/{token})"),
)

#: Paths that must answer in JSON even when a browser asked for HTML. The
#: webhook is consumed by TradingView, which logs the response body verbatim -
#: an HTML error page there is unreadable in the alert log.
JSON_PATH_PREFIXES = ("/hook", "/health", "/healthz", "/openapi", "/docs", "/redoc")


# ---------------------------------------------------------------------------
# logging
# ---------------------------------------------------------------------------


def configure_logging() -> None:
    """Install a sane root handler if the host process has not already.

    Deliberately does not import the repo-root ``logger.py``: that module is
    wired to the single-user bot's configuration and this app is multi-tenant.
    """
    if logging.getLogger().handlers:
        return
    logging.basicConfig(
        level=logging.DEBUG if settings.debug else logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    # uvicorn's access log is noisy at DEBUG and adds nothing here.
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# router installation
# ---------------------------------------------------------------------------


def _install_routers(app: FastAPI) -> list[str]:
    """Import and include every router in :data:`ROUTER_MODULES`.

    Returns a list of human-readable failure descriptions (empty when all three
    mounted cleanly). Raises in production so a broken deployment fails fast.
    """
    failures: list[str] = []

    for suffix, label in ROUTER_MODULES:
        dotted = f"{__package__}.{suffix}"
        try:
            module = importlib.import_module(f".{suffix}", __package__)
            router = getattr(module, "router", None)
            if router is None:
                raise AttributeError(f"{dotted} defines no `router` attribute")
            app.include_router(router)
        except Exception as exc:  # noqa: BLE001 - deliberately broad, then re-raised
            # A module that simply does not exist yet is the expected state
            # while the other agents are still writing their files. Anything
            # else - a syntax error, a bad import, a typo in a dependency - is a
            # real defect and must be just as loud.
            not_written_yet = (
                isinstance(exc, ModuleNotFoundError)
                and getattr(exc, "name", None) in (dotted, suffix)
            )
            detail = f"{type(exc).__name__}: {exc}"
            failures.append(f"{suffix} ({detail})")

            logger.error(
                "ROUTER NOT MOUNTED: %s - %s\n%s",
                dotted,
                label,
                _indent(traceback.format_exc()),
            )
            if not settings.debug:
                raise RuntimeError(
                    f"Refusing to start: router {dotted} failed to load ({detail}). "
                    "Every route it owns would 404 silently."
                ) from exc
            if not_written_yet:
                logger.warning(
                    "  -> %s does not exist yet. Continuing because WEBAPP_DEBUG is on; "
                    "the routes it owns will 404 until it lands.",
                    dotted,
                )
            else:
                logger.warning(
                    "  -> %s exists but could not be imported. This is a REAL error, "
                    "not a missing file. Fix it before deploying.",
                    dotted,
                )
        else:
            logger.info("Router mounted: %-10s %s", suffix, label)

    return failures


def _indent(block: str, prefix: str = "    ") -> str:
    """Indent a traceback so it reads as one unit in the log stream."""
    return "".join(prefix + line for line in block.splitlines(keepends=True))


# ---------------------------------------------------------------------------
# lifespan
# ---------------------------------------------------------------------------


def _startup_report(app: FastAPI) -> None:
    """One block of log lines that answers 'what is this process doing?'."""
    engine_url = db_module.engine.url.render_as_string(hide_password=True)
    logger.info("%s v%s starting", APP_NAME, __version__)
    logger.info("  environment    : %s (debug=%s)", settings.env_name, settings.debug)
    logger.info("  database       : %s", engine_url)
    logger.info("  public base URL: %s", settings.webapp_base_url)
    logger.info("  webhook URL    : %s", settings.webhook_url("<per-user-token>"))
    logger.info("  default Delta  : %s", settings.default_delta_base_url)
    logger.info(
        "  session cookie : %s (secure=%s, max_age=%ss)",
        settings.session_cookie_name,
        settings.cookie_secure,
        settings.session_max_age,
    )

    if settings.insecure_defaults:
        # settings.py already printed a stderr banner at import; repeat it in
        # the log stream so it survives in journald/docker logs too.
        logger.warning(
            "INSECURE DEV DEFAULTS ACTIVE: %s. Do not store a real Delta key here.",
            ", ".join(settings.insecure_defaults),
        )
    else:
        # No-op when the env is fully configured; a tripwire if it is not.
        settings.require_production_ready()

    errors: list[str] = app.state.router_errors
    if errors:
        logger.error("DEGRADED: %d router(s) failed to mount: %s", len(errors), "; ".join(errors))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create tables, log the configuration, then serve."""
    configure_logging()
    db_module.init_db()
    _startup_report(app)
    try:
        yield
    finally:
        logger.info("%s shutting down", APP_NAME)
        db_module.engine.dispose()


# ---------------------------------------------------------------------------
# error rendering
# ---------------------------------------------------------------------------

#: Rendered through the shared Jinja environment as a string template rather
#: than a file, so this module adds no template another agent might also create.
ERROR_TEMPLATE = """{% extends "base.html" %}
{% block title %}{{ status_code }} {{ headline }}{% endblock %}
{% block content %}
<div class="errpage">
  <div class="errpage-code" aria-hidden="true">{{ status_code }}</div>
  <h1>{{ headline }}</h1>
  <p>{{ detail }}</p>
  <div class="row">
    {% if user %}
      <a class="btn" href="/dashboard">Back to overview</a>
      <a class="btn btn-ghost" href="/orders">Recent alerts</a>
    {% else %}
      <a class="btn" href="/login">Sign in</a>
      <a class="btn btn-ghost" href="/">Home</a>
    {% endif %}
  </div>
  {% if debug_detail %}
  <pre class="codeblock codeblock-sm">{{ debug_detail }}</pre>
  <p class="small faint">Shown because this server is running in debug mode.</p>
  {% endif %}
</div>
{% endblock %}
"""

#: status code -> (headline, explanation). Written for a trader, not a spec.
ERROR_COPY: dict[int, tuple[str, str]] = {
    400: ("Bad request", "The server could not read that request."),
    401: ("Sign in required", "This page needs an active session. Sign in and try again."),
    403: ("Not allowed", "Your account does not have access to that."),
    404: (
        "No such page",
        "That URL does not exist on this server. If you followed a link from your "
        "TradingView alert, check the webhook URL on your Settings page - it must be "
        "the full /hook/<token> address.",
    ),
    405: ("Wrong method", "That endpoint does not accept this HTTP method."),
    413: ("Payload too large", "That request body is larger than this endpoint accepts."),
    422: ("Could not process that", "The submitted values were not in the expected shape."),
    429: ("Too many requests", "Slow down and retry in a moment."),
    500: (
        "Something broke on our side",
        "The error has been logged. No order was placed as a result of this page load.",
    ),
    502: ("Upstream error", "A service this page depends on did not answer."),
    503: ("Temporarily unavailable", "The server is not ready to handle requests yet."),
}


#: Starlette's stock reason phrases. They carry no information a user does not
#: already have from the status code, so our own copy wins over them.
_GENERIC_DETAILS = frozenset(
    {
        "Bad Request",
        "Unauthorized",
        "Forbidden",
        "Not Found",
        "Method Not Allowed",
        "Unprocessable Entity",
        "Internal Server Error",
        "Service Unavailable",
    }
)


def _error_copy(status_code: int, detail: Any = None) -> tuple[str, str]:
    headline, explanation = ERROR_COPY.get(
        status_code,
        ("Request failed", "The server could not complete that request."),
    )
    # A router's own HTTPException detail is more specific than our generic
    # copy, so prefer it - but only when it is a plain human string.
    if isinstance(detail, str) and detail.strip() and detail.strip() not in _GENERIC_DETAILS:
        explanation = detail.strip()
    return headline, explanation


def _wants_json(request: Request) -> bool:
    """True when the caller is a machine rather than a browser.

    Defaults to HTML: an unknown client that lands on a bad URL is far more
    likely to be a person than a script, and the HTML page degrades to readable
    text anyway. Machines opt in either by the path they hit (the webhook and
    the healthcheck always answer JSON, because TradingView logs the response
    body verbatim and an HTML page there is unreadable) or by an explicit
    ``Accept: application/json``.
    """
    if request.url.path.startswith(JSON_PATH_PREFIXES):
        return True
    accept = request.headers.get("accept", "")
    if "text/html" in accept:
        return False
    return "application/json" in accept


def _user_for_request(request: Request):
    """Best-effort current user, for the nav on an error page.

    Never raises and never blocks the error response. ``get_current_user``
    stores the user on ``request.state`` when a route dependency already ran;
    otherwise (a 404 has no dependencies at all) resolve the cookie directly.
    """
    cached = getattr(request.state, "user", None)
    if cached is not None:
        return cached
    try:
        from .models import User
        from .security import (
            constant_time_compare,
            read_session_token,
            session_fingerprint,
        )

        payload = read_session_token(request.cookies.get(settings.session_cookie_name))
        if not payload:
            return None
        with db_module.SessionLocal() as db:
            user = db.get(User, payload["uid"])
            if user is None or not user.is_active:
                return None
            if not constant_time_compare(
                payload.get("fp", ""), session_fingerprint(user.password_hash)
            ):
                return None
            return user
    except Exception:  # noqa: BLE001 - an error page must never itself error
        logger.debug("Could not resolve session user for error page", exc_info=True)
        return None


_PLAIN_FALLBACK = (
    "<!doctype html><meta charset=utf-8>"
    "<title>{code} {headline}</title>"
    "<style>body{{font:15px/1.5 system-ui,sans-serif;background:#0a0e14;color:#e7eef7;"
    "margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center;"
    "text-align:center;padding:24px}}a{{color:#3d8bfd}}h1{{font-size:20px;margin:.4em 0}}"
    "</style><div><div style='font:700 52px ui-monospace,monospace;color:#6b7d90'>{code}</div>"
    "<h1>{headline}</h1><p>{detail}</p><p><a href='/'>Home</a></p></div>"
)


def _render_error(
    request: Request,
    status_code: int,
    detail: Any = None,
    *,
    debug_detail: str = "",
    headers: Optional[dict] = None,
) -> Response:
    """Render an error as JSON or as the shared HTML shell."""
    headline, explanation = _error_copy(status_code, detail)

    if _wants_json(request):
        return JSONResponse(
            {"status": "error", "error": headline, "detail": explanation},
            status_code=status_code,
            headers=headers,
        )

    templates: Optional[Jinja2Templates] = getattr(request.app.state, "templates", None)
    if templates is not None:
        try:
            template = templates.env.from_string(ERROR_TEMPLATE)
            body = template.render(
                request=request,
                user=_user_for_request(request),
                site=_site_context(),
                flash=None,
                nav_active="",
                status_code=status_code,
                headline=headline,
                detail=explanation,
                debug_detail=debug_detail if settings.debug else "",
            )
            return HTMLResponse(body, status_code=status_code, headers=headers)
        except Exception:  # noqa: BLE001
            # The shell itself is broken. Say so in the log and still answer.
            logger.exception("Error page template failed; using the inline fallback")

    return HTMLResponse(
        _PLAIN_FALLBACK.format(code=status_code, headline=headline, detail=explanation),
        status_code=status_code,
        headers=headers,
    )


def _site_context() -> dict[str, Any]:
    """The safe subset of settings templates may see.

    Mirrors ``webapp.dashboard.base_context``. The Settings object itself must
    never reach a template - it carries ``secret_key`` and
    ``credential_encryption_key``.
    """
    return {
        "base_url": settings.webapp_base_url,
        "env_name": settings.env_name,
        "debug": settings.debug,
        "insecure_defaults": settings.insecure_defaults,
    }


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(request: Request, exc: StarletteHTTPException) -> Response:
        # Redirects are raised as HTTPExceptions too (deps.LoginRequired uses a
        # 303 + Location). Never turn one of those into an error page.
        header_names = {k.lower() for k in (exc.headers or {})}
        if exc.status_code < 400 or "location" in header_names:
            return await default_http_exception_handler(request, exc)

        if exc.status_code >= 500:
            logger.error("%s %s -> %s", request.method, request.url.path, exc.status_code)
        else:
            logger.info("%s %s -> %s", request.method, request.url.path, exc.status_code)

        return _render_error(
            request,
            exc.status_code,
            exc.detail,
            headers=dict(exc.headers) if exc.headers else None,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> Response:
        logger.info("422 on %s %s: %s", request.method, request.url.path, exc.errors())
        if _wants_json(request):
            # Keep the machine-readable shape webhook clients can act on.
            return JSONResponse(
                {"status": "error", "error": "Invalid request", "detail": exc.errors()},
                status_code=422,
            )
        return _render_error(request, 422)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> Response:
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return _render_error(
            request,
            500,
            debug_detail="".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            ),
        )


# ---------------------------------------------------------------------------
# middleware
# ---------------------------------------------------------------------------

#: 'unsafe-inline' is required for style-src and script-src because the console
#: templates ship page-scoped <style> and <script> blocks (templates/_console.html)
#: and the sign-in pages are fully self-contained by design. Everything else is
#: locked to same-origin: no CDN, no external font, no frame, no third-party
#: form target.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "object-src 'none'"
)


def _register_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        response: Response = await call_next(request)
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "same-origin")
        headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        if not settings.debug:
            headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response


# ---------------------------------------------------------------------------
# app factory
# ---------------------------------------------------------------------------


def create_app() -> FastAPI:
    """Build the application. Importing this module builds one as :data:`app`."""
    configure_logging()

    app = FastAPI(
        title=APP_NAME,
        version=__version__,
        description=(
            "Execution infrastructure for TradingView alerts. Users bring their own "
            "Delta Exchange API keys; this platform never holds funds and never "
            "generates or recommends a trade."
        ),
        lifespan=lifespan,
        # A public instance should not advertise its schema.
        docs_url="/docs" if settings.debug else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.debug else None,
    )

    app.state.settings = settings
    app.state.app_name = APP_NAME

    # Static files. No build step: what is on disk is what is served.
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # Shared Jinja environment. The routers each build their own Jinja2Templates
    # over the same directory; this one exists for the error pages above and as
    # the canonical place to hang template globals.
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.globals.setdefault("app_name", APP_NAME)
    templates.env.globals.setdefault("app_version", __version__)
    app.state.templates = templates

    _register_middleware(app)
    _register_error_handlers(app)

    # deps.LoginRequired already redirects correctly through FastAPI's built-in
    # handler (it is an HTTPException carrying a 303 and a Location); this
    # upgrades it to a bodyless RedirectResponse. Starlette resolves handlers by
    # walking type(exc).__mro__, so the LoginRequired entry always beats the
    # generic StarletteHTTPException one regardless of registration order - and
    # the generic handler passes 3xx through untouched as a second line of
    # defence.
    install_auth_redirect_handler(app)

    app.state.router_errors = _install_routers(app)

    _register_service_routes(app)
    return app


def _register_service_routes(app: FastAPI) -> None:
    """Routes this module owns. Deliberately tiny - no auth, no side effects."""

    @app.get("/health", include_in_schema=False)
    @app.get("/healthz", include_in_schema=False)
    def health() -> JSONResponse:
        """Liveness + readiness. No authentication, no session, no DB writes.

        200 ``{"status": "ok"}`` when the database answers and every router
        mounted. 503 with a reason otherwise, so a load balancer pulls a
        half-broken instance out of rotation instead of routing orders at it.
        """
        problems: list[str] = []

        try:
            with db_module.engine.connect() as connection:
                connection.execute(sql_text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001
            logger.error("Health check: database unreachable: %s", exc)
            problems.append("database unreachable")

        for failure in getattr(app.state, "router_errors", []):
            problems.append(f"router not mounted: {failure}")

        if problems:
            return JSONResponse(
                {"status": "degraded", "problems": problems},
                status_code=503,
            )
        return JSONResponse({"status": "ok"})

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        """base.html carries an inline data: icon; this just stops the 404 noise."""
        return Response(status_code=204)


# ---------------------------------------------------------------------------
# route introspection
# ---------------------------------------------------------------------------
#
# DO NOT iterate ``app.routes`` directly to find out what this app serves.
#
# FastAPI 0.141 stopped flattening included routers into ``app.routes``. It now
# appends one opaque ``fastapi.routing._IncludedRouter`` branch object per
# ``include_router()`` call and resolves the real routes lazily at match time.
# So the idiom that worked for years::
#
#     [r.path for r in app.routes]        # AttributeError on 0.141+
#
# blows up with ``'_IncludedRouter' object has no attribute 'path'`` and, worse,
# a defensive ``getattr(r, "path", None)`` silently reports 10 routes when the
# app actually serves 31 - every auth, dashboard and webhook route disappears.
# Deploy smoke checks and "is my endpoint registered?" greps are exactly where
# that quiet undercount does damage, so this is the supported accessor.


class RouteInfo(NamedTuple):
    """One resolved route: what a caller expected ``app.routes`` to give them."""

    path: str
    methods: tuple[str, ...]
    name: str
    kind: str

    def __str__(self) -> str:
        verbs = ",".join(self.methods) if self.methods else "-"
        return f"{verbs} {self.path}"


def iter_routes(application: Optional[FastAPI] = None) -> list[RouteInfo]:
    """Return every route ``application`` actually serves, included ones too.

    Version-tolerant: uses ``fastapi.routing.iter_route_contexts`` when it
    exists (FastAPI >= 0.141) and falls back to plain iteration on older
    releases, where ``app.routes`` was already flat.

        >>> from webapp.main import app, iter_routes
        >>> sorted({r.path for r in iter_routes(app)})[:3]
        ['/', '/account', '/account/deactivate']
    """
    target = app if application is None else application

    try:  # FastAPI >= 0.141
        from fastapi.routing import iter_route_contexts

        entries: Any = iter_route_contexts(target.routes)
    except ImportError:  # pragma: no cover - older FastAPI
        entries = target.routes

    found: list[RouteInfo] = []
    for entry in entries:
        path = getattr(entry, "path", None)
        if path is None:
            continue
        methods = getattr(entry, "methods", None) or ()
        original = getattr(entry, "original_route", entry)
        found.append(
            RouteInfo(
                path=path,
                methods=tuple(sorted(methods)),
                name=getattr(entry, "name", "") or "",
                kind=type(original).__name__,
            )
        )
    return sorted(found, key=lambda r: (r.path, r.methods))


def route_paths(application: Optional[FastAPI] = None) -> list[str]:
    """Sorted, de-duplicated list of served paths. The cheap smoke check."""
    return sorted({route.path for route in iter_routes(application)})


#: The ASGI application. ``uvicorn webapp.main:app``
app = create_app()


def _dev_server() -> None:  # pragma: no cover - convenience entry point
    import uvicorn

    host = os.getenv("WEBAPP_HOST", "127.0.0.1")
    port = int(os.getenv("WEBAPP_PORT", "8000"))
    reload_enabled = settings.debug and os.getenv("WEBAPP_RELOAD", "1") not in ("0", "false")
    uvicorn.run(
        "webapp.main:app" if reload_enabled else app,
        host=host,
        port=port,
        reload=reload_enabled,
        log_level="debug" if settings.debug else "info",
    )


if __name__ == "__main__":  # pragma: no cover
    _dev_server()
