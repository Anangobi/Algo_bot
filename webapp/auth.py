"""Registration, login and logout for the multi-tenant console.

Routes (mounted at the app root by ``main.py``, no prefix)::

    GET  /register   registration form
    POST /register   create account + settings + webhook token, then sign in
    GET  /login      sign-in form
    POST /login      verify credentials, set the signed session cookie
    POST /logout     clear the session cookie   (preferred)
    GET  /logout     same, for a plain <a> link (see the note on CSRF below)

Design notes that matter for the rest of the app
------------------------------------------------

**A new account is coherent the instant it exists.** ``POST /register`` inserts
the ``User``, its ``TradingSettings`` row and its first ``WebhookToken`` inside
one transaction. There is no window in which a signed-in user has no webhook URL
and no settings row, so the dashboard never has to render a half-built account.
``trading_enabled`` still defaults to ``False`` - the account exists, it just
cannot trade until the user deliberately switches it on.

**Login never reveals whether an email is registered.** Wrong password and
unknown email produce the same message *and* the same amount of work: an unknown
address is checked against a decoy Argon2 hash so the ~140 ms verify cost does
not become an account-enumeration oracle. Registration necessarily has to say
"that email is taken"; nothing else does.

**Disabled accounts are only reported after the password checks out**, so
``is_active`` is not an enumeration side channel either.

**HTTP status codes.** Form re-renders carry a meaningful status rather than a
blanket 200: 400 for malformed input, 401 for bad credentials, 403 for a
deactivated account, 429 when throttled (with ``Retry-After``). Success is always
a 303 redirect, so a refresh never re-posts the form.

**CSRF.** The session cookie is ``SameSite=Lax``, which is what stops a foreign
page from POSTing to these endpoints with the user's cookie attached. There is no
token-based CSRF layer in v1; ``GET /logout`` is therefore forgeable by a hostile
page (``<img src=".../logout">``) and the worst it can do is sign the user out.
It exists because a plain link is the obvious thing for a nav bar to render;
prefer ``POST /logout``.

**Templates are deliberately self-contained.** ``login.html`` and
``register.html`` extend nothing and link no stylesheet: they carry their own CSS
inline so the sign-in path renders correctly on an offline VPS even before any
static asset is mounted. An unauthenticated user who cannot read the login page
cannot reach support, so this page must never have an external dependency.
"""

from __future__ import annotations

import ipaddress
import logging
import secrets
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path
from typing import Mapping, Optional

from fastapi import APIRouter, Depends, Form, Query, Request, status
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .db import get_db
from .deps import get_current_user, login_user, logout_user, safe_next_url
from .models import TradingSettings, User, WebhookToken
from .security import (
    MIN_PASSWORD_LENGTH,
    check_password_policy,
    generate_webhook_token,
    hash_password,
    needs_rehash,
    normalize_email,
    validate_email_address,
    verify_password,
)
from .settings import settings

logger = logging.getLogger(__name__)

__all__ = [
    "router",
    "templates",
    "APP_NAME",
    "DASHBOARD_PATH",
    "AttemptThrottle",
    "LOGIN_IP_THROTTLE",
    "LOGIN_EMAIL_THROTTLE",
    "REGISTER_IP_THROTTLE",
    "reset_throttles",
    "client_ip",
]

#: Product name rendered in the auth pages.
APP_NAME = "Algo Console"

#: Where a successful sign-in lands. ``main.py`` may reassign this module
#: attribute if the dashboard is ever mounted somewhere else.
DASHBOARD_PATH = "/dashboard"

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["app_name"] = APP_NAME
templates.env.globals["min_password_length"] = MIN_PASSWORD_LENGTH

router = APIRouter(tags=["auth"])

#: Shown for every failed sign-in, whatever the real reason. Do not split this
#: into "no such user" / "wrong password" - that hands out an account list.
GENERIC_LOGIN_ERROR = "Email or password is incorrect."

#: One-shot messages addressable by ``?m=`` so a redirect can explain itself.
NOTICES: dict[str, str] = {
    "logged_out": "You have been signed out.",
    "registered": "Account created. Sign in to continue.",
    "session_expired": "Your session expired. Please sign in again.",
    "password_changed": "Password updated. Please sign in again.",
}


# ---------------------------------------------------------------------------
# client address
# ---------------------------------------------------------------------------

_PRIVATE_NETS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "127.0.0.0/8",
        "::1/128",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
    )
)


def _parse_ip(value: str | None) -> Optional[ipaddress._BaseAddress]:
    if not value:
        return None
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _is_local_peer(value: str | None) -> bool:
    """True when the TCP peer is loopback/private, i.e. our own reverse proxy."""
    addr = _parse_ip(value)
    if addr is None:
        return False
    return any(addr in net for net in _PRIVATE_NETS)


def client_ip(request: Request) -> str:
    """Best-effort originating IP, used only as a throttle key.

    Behind Caddy every request arrives from ``127.0.0.1``; keying the throttle on
    that would let one attacker lock out every customer at once. So when - and
    only when - the TCP peer is loopback or an RFC1918 address do we consult
    ``X-Forwarded-For``, and we take the **right-most** entry, because that is
    the one our own proxy appended. The left-most entries are attacker-supplied
    and must never be trusted. A client that talks to us directly cannot
    influence this value at all.

    With two trusted hops (CDN -> Caddy -> app) this resolves to the CDN node
    rather than the end user; that degrades the throttle, it does not break it.
    """
    peer = request.client.host if request.client else ""
    if not _is_local_peer(peer):
        return peer or "unknown"

    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        candidate = forwarded.split(",")[-1].strip()
        if _parse_ip(candidate) is not None:
            return candidate

    real_ip = request.headers.get("x-real-ip", "").strip()
    if _parse_ip(real_ip) is not None:
        return real_ip

    return peer or "unknown"


def _mask_email(email: str | None) -> str:
    """``john@example.com`` -> ``j***@example.com`` for log lines.

    Auth logs are a favourite place to accidentally build a customer list, so
    the local part is elided everywhere we log a failure.
    """
    value = (email or "").strip()
    if not value:
        return "(empty)"
    local, _, domain = value.partition("@")
    if not domain:
        return (local[:1] or "?") + "***"
    return f"{local[:1]}***@{domain}"


# ---------------------------------------------------------------------------
# throttling
# ---------------------------------------------------------------------------


class AttemptThrottle:
    """Sliding-window attempt counter.

    LIMITATION - IN-PROCESS ONLY. Counters live in this worker's memory. Run two
    uvicorn workers and an attacker gets N times the budget; restart the process
    and every counter resets. That is an acceptable v1 trade (zero dependencies,
    no Redis, works on a single small VPS) but it is *not* a defence against a
    distributed attack. Real deployments should stack an edge limiter in front -
    Caddy's ``rate_limit``, or fail2ban on the "Login throttled"/"Failed login"
    log lines below - and this class should move to a shared store the day the
    app runs on more than one process.

    The window is per-key and self-pruning; the key table is bounded so a flood
    of unique keys cannot grow it without limit. Because each bucket keeps only
    the last ``max_attempts`` timestamps, hammering while blocked pushes the
    window forward and extends the block, which is the behaviour we want.
    """

    def __init__(
        self,
        *,
        max_attempts: int,
        window_seconds: int,
        name: str,
        max_keys: int = 20_000,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.name = name
        self.max_keys = max_keys
        self._hits: "OrderedDict[str, deque[float]]" = OrderedDict()
        self._lock = threading.Lock()

    # -- internals ---------------------------------------------------------

    def _prune(self, bucket: "deque[float]", now: float) -> None:
        cutoff = now - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    # -- api ---------------------------------------------------------------

    def retry_after(self, key: str | None) -> int:
        """Seconds the caller must wait, or ``0`` when the attempt is allowed."""
        if not key:
            return 0
        now = time.monotonic()
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is None:
                return 0
            self._prune(bucket, now)
            if not bucket:
                self._hits.pop(key, None)
                return 0
            if len(bucket) < self.max_attempts:
                return 0
            return max(1, int(self.window_seconds - (now - bucket[0])) + 1)

    def record(self, key: str | None) -> None:
        """Count one attempt against ``key``."""
        if not key:
            return
        now = time.monotonic()
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque(maxlen=self.max_attempts)
                self._hits[key] = bucket
            else:
                self._prune(bucket, now)
            self._hits.move_to_end(key)
            bucket.append(now)

            if len(self._hits) > self.max_keys:
                # Evict least-recently-touched keys. Dropping a counter is the
                # safe failure here: it costs an attacker a fresh IP per reset.
                while len(self._hits) > (self.max_keys * 9) // 10:
                    self._hits.popitem(last=False)

    def clear(self, key: str | None) -> None:
        """Forget ``key`` - called after a successful sign-in."""
        if not key:
            return
        with self._lock:
            self._hits.pop(key, None)

    def reset(self) -> None:
        """Drop every counter (tests, and admin recovery)."""
        with self._lock:
            self._hits.clear()


#: Failed sign-ins per source address. Generous enough for a shared office NAT,
#: tight enough that online password guessing is hopeless against Argon2.
LOGIN_IP_THROTTLE = AttemptThrottle(
    max_attempts=15, window_seconds=15 * 60, name="login-ip"
)

#: Failed sign-ins per account, so a botnet cannot spread guesses across IPs.
LOGIN_EMAIL_THROTTLE = AttemptThrottle(
    max_attempts=6, window_seconds=15 * 60, name="login-email"
)

#: Accounts created per source address, to blunt signup spam.
REGISTER_IP_THROTTLE = AttemptThrottle(
    max_attempts=10, window_seconds=60 * 60, name="register-ip"
)


def reset_throttles() -> None:
    """Clear every throttle. Intended for tests and local debugging."""
    LOGIN_IP_THROTTLE.reset()
    LOGIN_EMAIL_THROTTLE.reset()
    REGISTER_IP_THROTTLE.reset()


def _humanize_seconds(seconds: int) -> str:
    if seconds < 90:
        return f"{max(1, seconds)} seconds"
    minutes = (seconds + 59) // 60
    return f"{minutes} minute" + ("" if minutes == 1 else "s")


# ---------------------------------------------------------------------------
# timing-equalised credential check
# ---------------------------------------------------------------------------

_decoy_lock = threading.Lock()
_decoy_hash_value: Optional[str] = None


def _decoy_hash() -> str:
    """An Argon2 hash of a random string, verified against unknown emails.

    Argon2 costs ~140 ms. Skipping it when the address is unknown would make
    "no such account" measurably faster than "wrong password" and turn the login
    form into an enumeration oracle. Built lazily (and once) so importing this
    module stays cheap.
    """
    global _decoy_hash_value
    if _decoy_hash_value is None:
        with _decoy_lock:
            if _decoy_hash_value is None:
                _decoy_hash_value = hash_password(secrets.token_urlsafe(32))
    return _decoy_hash_value


# ---------------------------------------------------------------------------
# rendering helpers
# ---------------------------------------------------------------------------


def _post_auth_target(raw_next: str | None) -> str:
    """Where to send a freshly authenticated user.

    ``safe_next_url`` already blocks open redirects; this additionally refuses to
    bounce back to an auth page, which would look like a failed sign-in.
    """
    target = safe_next_url(raw_next, DASHBOARD_PATH)
    path = target.split("?", 1)[0].rstrip("/")
    if path in ("/login", "/register", "/logout"):
        return DASHBOARD_PATH
    return target


def _render(
    request: Request,
    template: str,
    *,
    status_code: int = 200,
    headers: Optional[Mapping[str, str]] = None,
    **context,
) -> Response:
    context.setdefault("next_url", "")
    context.setdefault("error", None)
    context.setdefault("notice", None)
    context.setdefault("email", "")
    response = templates.TemplateResponse(
        request,
        template,
        context,
        status_code=status_code,
        headers=dict(headers) if headers else None,
    )
    # A credential form must never sit in a shared cache or in the back-button
    # cache with a previous user's email still in it.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


def _render_login(request: Request, **kwargs) -> Response:
    return _render(request, "login.html", **kwargs)


def _render_register(request: Request, **kwargs) -> Response:
    kwargs.setdefault("default_host", settings.default_delta_base_url)
    return _render(request, "register.html", **kwargs)


# ---------------------------------------------------------------------------
# login
# ---------------------------------------------------------------------------


@router.get("/login", name="login_form")
def login_form(
    request: Request,
    next_url: str = Query("", alias="next"),
    message: str = Query("", alias="m"),
    user: Optional[User] = Depends(get_current_user),
) -> Response:
    """Render the sign-in form, or bounce an already-signed-in user onward."""
    if user is not None:
        return RedirectResponse(
            _post_auth_target(next_url), status_code=status.HTTP_303_SEE_OTHER
        )
    return _render_login(
        request,
        next_url=safe_next_url(next_url, ""),
        notice=NOTICES.get(message),
    )


@router.post("/login", name="login_submit")
def login_submit(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    next_url: str = Form("", alias="next"),
    db: Session = Depends(get_db),
) -> Response:
    """Verify credentials and issue the signed session cookie."""
    ip = client_ip(request)
    address = normalize_email(email)
    safe_next = safe_next_url(next_url, "")

    # Throttle BEFORE hashing: Argon2 is ~140 ms of CPU per attempt, so an
    # unthrottled login endpoint is also a cheap denial-of-service target.
    wait = max(LOGIN_IP_THROTTLE.retry_after(ip), LOGIN_EMAIL_THROTTLE.retry_after(address))
    if wait:
        logger.warning(
            "Login throttled: ip=%s email=%s retry_after=%ss", ip, _mask_email(address), wait
        )
        return _render_login(
            request,
            email=address,
            next_url=safe_next,
            error=(
                f"Too many failed sign-in attempts. Try again in {_humanize_seconds(wait)}."
            ),
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(wait)},
        )

    if not address or not password:
        return _render_login(
            request,
            email=address,
            next_url=safe_next,
            error="Enter your email address and password.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    user = db.scalar(select(User).where(User.email == address))
    if user is None:
        # Same work as a real check, so timing does not leak account existence.
        verify_password(password, _decoy_hash())
        credentials_ok = False
    else:
        credentials_ok = verify_password(password, user.password_hash)

    if not credentials_ok:
        LOGIN_IP_THROTTLE.record(ip)
        LOGIN_EMAIL_THROTTLE.record(address)
        logger.warning("Failed login: ip=%s email=%s", ip, _mask_email(address))
        return _render_login(
            request,
            email=address,
            next_url=safe_next,
            error=GENERIC_LOGIN_ERROR,
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    if not user.is_active:
        # Only reachable with the correct password, so this is not an
        # enumeration oracle - it is a message for the actual account owner.
        logger.warning("Login refused, account disabled: user_id=%s ip=%s", user.id, ip)
        return _render_login(
            request,
            email=address,
            next_url=safe_next,
            error="This account has been disabled. Contact support to re-enable it.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    LOGIN_IP_THROTTLE.clear(ip)
    LOGIN_EMAIL_THROTTLE.clear(address)

    # Transparently upgrade a hash stored under older parameters (or legacy
    # bcrypt). This MUST be committed before the cookie is minted: the session
    # carries a fingerprint of the stored hash, and a cookie signed against a
    # hash that never reached the database logs the user straight back out.
    if needs_rehash(user.password_hash):
        try:
            user.password_hash = hash_password(password)
            db.commit()
            logger.info("Upgraded password hash for user_id=%s", user.id)
        except Exception:
            db.rollback()
            db.refresh(user)  # keep the in-memory hash equal to the stored row
            logger.warning("Password hash upgrade failed for user_id=%s", user.id, exc_info=True)

    logger.info("Login ok: user_id=%s ip=%s", user.id, ip)
    response = RedirectResponse(
        _post_auth_target(safe_next), status_code=status.HTTP_303_SEE_OTHER
    )
    login_user(response, user)
    return response


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------


@router.get("/register", name="register_form")
def register_form(
    request: Request,
    next_url: str = Query("", alias="next"),
    user: Optional[User] = Depends(get_current_user),
) -> Response:
    """Render the sign-up form, or bounce an already-signed-in user onward."""
    if user is not None:
        return RedirectResponse(
            _post_auth_target(next_url), status_code=status.HTTP_303_SEE_OTHER
        )
    return _render_register(request, next_url=safe_next_url(next_url, ""))


@router.post("/register", name="register_submit")
def register_submit(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    password_confirm: str = Form(""),
    next_url: str = Form("", alias="next"),
    db: Session = Depends(get_db),
) -> Response:
    """Create the account and everything it needs, in one transaction."""
    ip = client_ip(request)
    safe_next = safe_next_url(next_url, "")
    typed_email = normalize_email(email)

    wait = REGISTER_IP_THROTTLE.retry_after(ip)
    if wait:
        logger.warning("Registration throttled: ip=%s retry_after=%ss", ip, wait)
        return _render_register(
            request,
            email=typed_email,
            next_url=safe_next,
            error=(
                "Too many accounts created from this address. "
                f"Try again in {_humanize_seconds(wait)}."
            ),
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(wait)},
        )

    def invalid(message: str) -> Response:
        return _render_register(
            request,
            email=typed_email,
            next_url=safe_next,
            error=message,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    try:
        address = validate_email_address(email)
    except ValueError as exc:
        return invalid(str(exc))

    typed_email = address

    problem = check_password_policy(password)
    if problem:
        return invalid(problem)

    # register.html marks the confirmation field `required` and does NOT set
    # `novalidate`, so a browser cannot submit this form without it. An empty
    # value therefore means a non-browser client that simply did not send the
    # field; treating that as a mismatch would break scripted signups for no
    # security gain, since the field only guards against typos.
    if password_confirm and password_confirm != password:
        return invalid("The two passwords do not match.")

    if db.scalar(select(User.id).where(User.email == address)) is not None:
        # Registration is the one place where existence cannot be hidden: the
        # address either can or cannot be claimed. Keep the wording neutral.
        return invalid("An account with that email already exists. Sign in instead.")

    user = User(email=address, password_hash=hash_password(password))
    db.add(user)
    try:
        # flush() assigns the primary key and surfaces the unique-email
        # violation, all still inside the open transaction.
        db.flush()
        db.add(TradingSettings(user_id=user.id))
        db.add(WebhookToken(user_id=user.id, token=generate_webhook_token()))
        db.commit()
    except IntegrityError:
        db.rollback()
        # Either someone claimed the address between the check and the insert,
        # or - astronomically unlikely - the webhook token collided. Tell them
        # apart so the user gets a message that is actually true.
        taken = db.scalar(select(User.id).where(User.email == address)) is not None
        if taken:
            logger.info("Duplicate registration race for %s", _mask_email(address))
            return invalid("An account with that email already exists. Sign in instead.")
        logger.error("Registration failed for %s", _mask_email(address), exc_info=True)
        return _render_register(
            request,
            email=typed_email,
            next_url=safe_next,
            error="Could not create the account. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    REGISTER_IP_THROTTLE.record(ip)
    LOGIN_IP_THROTTLE.clear(ip)
    LOGIN_EMAIL_THROTTLE.clear(address)
    logger.info("Registered user_id=%s ip=%s", user.id, ip)

    response = RedirectResponse(
        _post_auth_target(safe_next), status_code=status.HTTP_303_SEE_OTHER
    )
    login_user(response, user)
    return response


# ---------------------------------------------------------------------------
# logout
# ---------------------------------------------------------------------------


def _logout_response() -> Response:
    response = RedirectResponse("/login?m=logged_out", status_code=status.HTTP_303_SEE_OTHER)
    logout_user(response)
    return response


@router.post("/logout", name="logout")
def logout_submit(user: Optional[User] = Depends(get_current_user)) -> Response:
    """Clear the session cookie. Safe to call when not signed in."""
    if user is not None:
        logger.info("Logout: user_id=%s", user.id)
    return _logout_response()


@router.get("/logout", name="logout_link")
def logout_link(user: Optional[User] = Depends(get_current_user)) -> Response:
    """Link-friendly logout.

    Forgeable cross-site (see the module docstring); the only consequence is an
    unwanted sign-out, so it is worth the convenience of a nav-bar ``<a>``.
    """
    return logout_submit(user)
