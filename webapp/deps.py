"""FastAPI dependencies and the small helpers every router shares.

Authentication
--------------
``get_current_user``  -> ``User | None``, never raises. Use on pages that render
                         differently for anonymous visitors (landing, login).
``require_user``      -> ``User``, redirects anonymous visitors to ``/login``.
                         Use on every dashboard page.
``require_user_api``  -> ``User``, returns ``401 JSON``. Use on JSON endpoints,
                         where a 303 to an HTML login page is useless.

Cookie handling goes through ``login_user`` / ``logout_user`` so httponly,
samesite and secure flags can never drift between routers.

Shared record helpers
---------------------
``get_or_create_trading_settings``, ``get_active_credential`` and
``get_or_create_webhook_token`` exist so the dashboard, the hooks router and the
executor all resolve "this user's current X" identically.

``build_delta_client`` is the ONLY sanctioned way to construct an exchange
client here: it passes the credential's own key, secret and ``base_url``
explicitly. This app is multi-tenant - the root ``config.py`` globals
(``DELTA_API_KEY`` and friends) must never be read from ``webapp/``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import get_db
from .models import ApiCredential, TradingSettings, User, WebhookToken, utcnow
from .security import (
    constant_time_compare,
    create_session_token,
    generate_webhook_token,
    read_session_token,
    session_fingerprint,
)
from .settings import settings

if TYPE_CHECKING:  # pragma: no cover
    from delta_exchange_api import DeltaExchangeAPI

logger = logging.getLogger(__name__)

__all__ = [
    "get_current_user",
    "require_user",
    "require_user_api",
    "login_user",
    "logout_user",
    "safe_next_url",
    "LoginRequired",
    "get_or_create_trading_settings",
    "get_active_credential",
    "get_or_create_webhook_token",
    "rotate_webhook_token",
    "build_delta_client",
    "install_auth_redirect_handler",
]

LOGIN_PATH = "/login"


# ---------------------------------------------------------------------------
# redirect plumbing
# ---------------------------------------------------------------------------


def safe_next_url(raw: str | None, fallback: str = "/") -> str:
    """Sanitize a ``?next=`` parameter into a same-site path.

    Rejects absolute URLs, scheme-relative ``//evil.com`` and backslash tricks,
    so the login form cannot be turned into an open redirect.

    Also rejects any control character. The return value is written into a
    ``Location:`` header; Starlette percent-encodes it, so a CR/LF is not
    exploitable through that path today, but the guarantee this function makes
    should be "a clean same-site path" rather than "whatever Starlette happens to
    escape for me". A NUL or a newline reaching a log line or a future
    hand-built header is a response-splitting bug waiting to happen.
    """
    if not raw:
        return fallback
    candidate = raw.strip().replace("\\", "/")
    if any(ch < " " or ch == "\x7f" for ch in candidate):
        return fallback
    if not candidate.startswith("/") or candidate.startswith("//"):
        return fallback
    return candidate


class LoginRequired(HTTPException):
    """Raised by :func:`require_user`; renders as a 303 to the login page.

    Uses an ``HTTPException`` with a ``Location`` header so it works with
    FastAPI's built-in handler - ``main.py`` does not have to register anything.
    ``install_auth_redirect_handler`` upgrades it to a real ``RedirectResponse``
    if you want a clean empty body.
    """

    def __init__(self, next_url: str | None = None) -> None:
        target = LOGIN_PATH
        if next_url and next_url not in ("/", LOGIN_PATH):
            target = f"{LOGIN_PATH}?next={quote(next_url, safe='')}"
        super().__init__(
            status_code=status.HTTP_303_SEE_OTHER,
            detail="Login required",
            headers={"Location": target},
        )


def install_auth_redirect_handler(app) -> None:
    """Optional: make :class:`LoginRequired` return a bodyless redirect.

    Call from ``main.py`` after creating the app. Purely cosmetic.
    """
    from fastapi.responses import RedirectResponse

    @app.exception_handler(LoginRequired)
    async def _handler(_request: Request, exc: LoginRequired):  # pragma: no cover
        return RedirectResponse(
            exc.headers.get("Location", LOGIN_PATH),
            status_code=status.HTTP_303_SEE_OTHER,
        )


# ---------------------------------------------------------------------------
# session <-> user
# ---------------------------------------------------------------------------


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
) -> Optional[User]:
    """Resolve the signed session cookie to a live :class:`User`, or ``None``.

    Returns ``None`` for every failure: no cookie, bad signature, expired,
    deleted user, deactivated user, or a password change since the cookie was
    issued (the cookie carries a fingerprint of the password hash).
    """
    raw_cookie = request.cookies.get(settings.session_cookie_name)
    payload = read_session_token(raw_cookie)
    if not payload:
        return None

    user = db.get(User, payload["uid"])
    if user is None or not user.is_active:
        return None

    # A password change must invalidate every outstanding session.
    if not constant_time_compare(payload.get("fp", ""), session_fingerprint(user.password_hash)):
        logger.info("Session rejected for user %s: password fingerprint changed", user.id)
        return None

    request.state.user = user
    return user


def require_user(
    request: Request,
    user: Optional[User] = Depends(get_current_user),
) -> User:
    """Dependency for authenticated HTML pages. Redirects anonymous users."""
    if user is None:
        next_url = request.url.path
        if request.url.query:
            next_url = f"{next_url}?{request.url.query}"
        raise LoginRequired(next_url)
    return user


def require_user_api(
    user: Optional[User] = Depends(get_current_user),
) -> User:
    """Dependency for JSON endpoints. 401 instead of a redirect."""
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    return user


def login_user(response: Response, user: User) -> None:
    """Attach a signed session cookie for ``user`` to ``response``."""
    token = create_session_token(user.id, user.password_hash)
    response.set_cookie(value=token, **settings.cookie_kwargs())


def logout_user(response: Response) -> None:
    """Clear the session cookie.

    Deletes with the same path/samesite/secure attributes it was set with,
    otherwise some browsers keep the original cookie.
    """
    response.delete_cookie(
        key=settings.session_cookie_name,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


# ---------------------------------------------------------------------------
# per-user records
# ---------------------------------------------------------------------------


def get_or_create_trading_settings(db: Session, user: User) -> TradingSettings:
    """Return this user's settings row, creating the safe defaults if absent.

    Defaults are ``BTCUSD``, size 1, MARKET, max 10, and ``trading_enabled``
    **False** - a new account cannot trade until the user opts in.
    Commits, because every caller wants the row to exist afterwards.
    """
    existing = db.scalar(select(TradingSettings).where(TradingSettings.user_id == user.id))
    if existing is not None:
        return existing

    created = TradingSettings(user_id=user.id)
    db.add(created)
    try:
        db.commit()
    except Exception:
        # Lost a race with a concurrent request; the other one won.
        db.rollback()
        existing = db.scalar(select(TradingSettings).where(TradingSettings.user_id == user.id))
        if existing is None:
            raise
        return existing
    db.refresh(created)
    return created


def get_active_credential(db: Session, user: User) -> Optional[ApiCredential]:
    """The Delta credential this user trades with, or ``None`` if not set up.

    v1 keeps one live credential per user: the most recently saved row.
    """
    return db.scalar(
        select(ApiCredential)
        .where(ApiCredential.user_id == user.id)
        .order_by(ApiCredential.id.desc())
        .limit(1)
    )


def get_or_create_webhook_token(db: Session, user: User) -> WebhookToken:
    """Return this user's active webhook token, minting one on first use."""
    existing = db.scalar(
        select(WebhookToken)
        .where(WebhookToken.user_id == user.id, WebhookToken.is_active.is_(True))
        .order_by(WebhookToken.id.desc())
        .limit(1)
    )
    if existing is not None:
        return existing

    created = WebhookToken(user_id=user.id, token=generate_webhook_token())
    db.add(created)
    db.commit()
    db.refresh(created)
    return created


def rotate_webhook_token(db: Session, user: User) -> WebhookToken:
    """Deactivate every existing token and issue a fresh one.

    The user's old TradingView alert URL stops working immediately, which is
    the whole point of a rotation.
    """
    for token in db.scalars(
        select(WebhookToken).where(
            WebhookToken.user_id == user.id, WebhookToken.is_active.is_(True)
        )
    ):
        token.is_active = False

    created = WebhookToken(user_id=user.id, token=generate_webhook_token())
    db.add(created)
    db.commit()
    db.refresh(created)
    logger.info("Rotated webhook token for user %s", user.id)
    return created


def touch_webhook_token(db: Session, token: WebhookToken) -> None:
    """Record that a token was just used. Caller owns the commit."""
    token.last_used_at = utcnow()


# ---------------------------------------------------------------------------
# exchange client
# ---------------------------------------------------------------------------


def build_delta_client(credential: ApiCredential) -> "DeltaExchangeAPI":
    """Construct a Delta client bound to ONE customer's credential.

    Every parameter is passed explicitly - key, secret and ``base_url`` - so no
    part of this multi-tenant app can accidentally inherit the root
    ``config.py`` single-user globals. ``signing_mode`` is pinned to the
    verified-working ``delta_v2`` for the same reason.

    The decrypted secret lives only inside the returned client. Do not log it,
    do not copy it into a model, do not return it from an endpoint.
    """
    from delta_exchange_api import DeltaExchangeAPI  # imported lazily: repo-root module

    from .crypto import decrypt_secret

    return DeltaExchangeAPI(
        credential.api_key,
        decrypt_secret(credential.api_secret_encrypted),
        base_url=credential.base_url,
        signing_mode="delta_v2",
    )
