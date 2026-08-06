"""Environment-driven configuration for the multi-tenant web app.

This is deliberately NOT the root ``config.py``. The root module holds a single
global API key pair for the one-user bot; this application is multi-tenant and
every Delta credential belongs to a specific row in ``api_credentials``. Nothing
in ``webapp/`` may read ``config.DELTA_API_KEY``.

Environment variables
---------------------
DATABASE_URL                default ``sqlite:///./algo_saas.db``
WEBAPP_SECRET_KEY           session-cookie signing key   (REQUIRED in production)
CREDENTIAL_ENCRYPTION_KEY   Fernet key for API secrets   (REQUIRED in production)
DEFAULT_DELTA_BASE_URL      default ``https://cdn-ind.testnet.deltaex.org``
WEBAPP_BASE_URL             public origin, used to render each user's webhook URL
WEBAPP_ENV                  ``development`` (default) or ``production``
WEBAPP_DEBUG                truthy/falsey override for the env above
WEBAPP_SESSION_MAX_AGE      session lifetime in seconds (default 14 days)

Production posture
------------------
When the app is in production mode (``WEBAPP_ENV=production`` or
``WEBAPP_DEBUG=0``) a missing ``WEBAPP_SECRET_KEY`` or
``CREDENTIAL_ENCRYPTION_KEY`` is a hard :class:`RuntimeError` at import time.
The process must not come up half-secured.

In development mode those two keys fall back to values *derived from this
checkout's absolute path*. They are deterministic, so restarting the dev server
does not invalidate every session or orphan every encrypted API secret, and they
are per-checkout, so two developers never share a key. Every startup that uses a
fallback prints an unmissable banner to stderr - the fallback is never silent.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Load the project's .env BEFORE any os.getenv() call below runs, otherwise
# every setting silently falls back to its dev default even when the real
# values are sitting in .env. Critically, that would encrypt stored Delta API
# secrets under a throwaway key and make them undecryptable once fixed.
# override=False so a real environment variable (systemd, Docker, CI) always
# beats the file.
try:
    from dotenv import load_dotenv

    _PROJECT_ROOT = Path(__file__).resolve().parent.parent
    load_dotenv(_PROJECT_ROOT / ".env", override=False)
except ImportError:  # pragma: no cover - python-dotenv is a hard dependency
    pass

logger = logging.getLogger(__name__)

__all__ = [
    "Settings",
    "settings",
    "get_settings",
    "DeltaHost",
    "DELTA_HOSTS",
    "DEFAULT_DELTA_BASE_URL",
    "normalize_base_url",
    "get_delta_host",
    "is_live_host",
]

# --------------------------------------------------------------------------
# Delta Exchange hosts
# --------------------------------------------------------------------------
# API keys are HOST-SPECIFIC. A key minted on the India testnet returns
# {"error": {"code": "invalid_api_key"}} against the India live host and vice
# versa. The UI must make the user choose the host their key belongs to.

DEFAULT_DELTA_BASE_URL = "https://cdn-ind.testnet.deltaex.org"


@dataclass(frozen=True)
class DeltaHost:
    """One selectable Delta Exchange API host."""

    url: str
    label: str
    is_live: bool

    @property
    def money_warning(self) -> str:
        return (
            "Orders placed here move REAL money."
            if self.is_live
            else "Paper trading only - no real money at risk."
        )


DELTA_HOSTS: tuple[DeltaHost, ...] = (
    DeltaHost(DEFAULT_DELTA_BASE_URL, "Delta India - Testnet (paper trading)", False),
    DeltaHost("https://api.india.delta.exchange", "Delta India - Live (real money)", True),
    DeltaHost("https://testnet-api.delta.exchange", "Delta Global - Testnet", False),
    DeltaHost("https://api.delta.exchange", "Delta Global - Live (real money)", True),
)

_HOSTS_BY_URL = {h.url: h for h in DELTA_HOSTS}


def normalize_base_url(url: str | None) -> str:
    """Trim whitespace and any trailing slash from a Delta host URL.

    The root ``config.py`` ships a default with a leading space in it, and users
    paste URLs with trailing slashes, so never trust a raw base_url.
    """
    if not url or not url.strip():
        return DEFAULT_DELTA_BASE_URL
    return url.strip().rstrip("/")


def get_delta_host(url: str | None) -> DeltaHost | None:
    """Return the known :class:`DeltaHost` for ``url``, or ``None`` if custom."""
    return _HOSTS_BY_URL.get(normalize_base_url(url))


def is_live_host(url: str | None) -> bool:
    """True when ``url`` is a Delta host that trades real money.

    Unknown hosts are treated as live: fail toward the loud warning.
    """
    host = get_delta_host(url)
    return True if host is None else host.is_live


# --------------------------------------------------------------------------
# env parsing helpers
# --------------------------------------------------------------------------

_TRUE = {"1", "true", "yes", "on", "y", "t"}
_FALSE = {"0", "false", "no", "off", "n", "f"}


def _env_str(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    return value or default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    token = raw.strip().lower()
    if token in _TRUE:
        return True
    if token in _FALSE:
        return False
    logger.warning("%s=%r is not a boolean, falling back to %r", name, raw, default)
    return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        logger.warning("%s=%r is not an integer, falling back to %r", name, raw, default)
        return default


_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _dev_fallback(purpose: str) -> bytes:
    """Deterministic 32 bytes of dev-only key material for ``purpose``.

    Derived from this checkout's absolute path so it is stable across restarts
    (dev sessions and encrypted secrets survive a reload) but differs between
    machines and checkouts. Never reachable in production mode.
    """
    seed = f"webapp-insecure-dev-fallback|{purpose}|{_PROJECT_ROOT}"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def _banner(lines: list[str]) -> None:
    """Print an unmissable block to stderr.

    Written straight to stderr rather than through ``logging``: settings are
    resolved at import time, long before ``main.py`` configures logging, and a
    warning that lands in a not-yet-configured logger is exactly the kind of
    thing that goes unnoticed.
    """
    width = max(len(line) for line in lines) + 4
    rule = "!" * width
    sys.stderr.write("\n" + rule + "\n")
    for line in lines:
        sys.stderr.write("! " + line.ljust(width - 4) + " !\n")
    sys.stderr.write(rule + "\n\n")
    sys.stderr.flush()


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """Resolved application configuration. Build with :meth:`from_env`."""

    database_url: str = "sqlite:///./algo_saas.db"
    secret_key: str = ""
    credential_encryption_key: str = ""
    default_delta_base_url: str = DEFAULT_DELTA_BASE_URL
    webapp_base_url: str = "http://localhost:8000"

    debug: bool = True
    env_name: str = "development"

    session_cookie_name: str = "algo_session"
    session_max_age: int = 14 * 24 * 3600  # seconds

    #: Human-readable descriptions of every dev fallback that is in force.
    #: Empty tuple means the process is configured with real secrets.
    insecure_defaults: tuple[str, ...] = field(default_factory=tuple)

    # -- construction ------------------------------------------------------

    @classmethod
    def from_env(cls) -> "Settings":
        env_name = _env_str("WEBAPP_ENV", "development").lower()
        is_production = env_name in {"production", "prod", "live"}
        # WEBAPP_DEBUG, when set, wins over WEBAPP_ENV.
        debug = _env_bool("WEBAPP_DEBUG", default=not is_production)
        production = not debug

        problems: list[str] = []
        insecure: list[str] = []

        secret_key = _env_str("WEBAPP_SECRET_KEY")
        if not secret_key:
            if production:
                problems.append(
                    "WEBAPP_SECRET_KEY is not set. Generate one with:\n"
                    "        python -c \"import secrets; print(secrets.token_urlsafe(48))\""
                )
                secret_key = ""
            else:
                secret_key = _dev_fallback("session").hex()
                insecure.append("WEBAPP_SECRET_KEY (sessions are signed with a dev key)")

        encryption_key = _env_str("CREDENTIAL_ENCRYPTION_KEY")
        if not encryption_key:
            if production:
                problems.append(
                    "CREDENTIAL_ENCRYPTION_KEY is not set. Generate one with:\n"
                    "        python -m webapp.crypto"
                )
                encryption_key = ""
            else:
                encryption_key = base64.urlsafe_b64encode(
                    _dev_fallback("credentials")
                ).decode("ascii")
                insecure.append(
                    "CREDENTIAL_ENCRYPTION_KEY (stored API secrets use a dev key)"
                )

        if problems:
            raise RuntimeError(
                "Refusing to start in production mode with missing secrets:\n\n  - "
                + "\n  - ".join(problems)
                + "\n\nSet them in the environment, or run in development mode with "
                "WEBAPP_DEBUG=1 (which substitutes insecure per-checkout dev keys).\n"
            )

        settings = cls(
            database_url=_env_str("DATABASE_URL", "sqlite:///./algo_saas.db"),
            secret_key=secret_key,
            credential_encryption_key=encryption_key,
            default_delta_base_url=normalize_base_url(
                _env_str("DEFAULT_DELTA_BASE_URL", DEFAULT_DELTA_BASE_URL)
            ),
            webapp_base_url=_env_str("WEBAPP_BASE_URL", "http://localhost:8000").rstrip("/"),
            debug=debug,
            env_name="production" if production else env_name,
            session_max_age=_env_int("WEBAPP_SESSION_MAX_AGE", 14 * 24 * 3600),
            insecure_defaults=tuple(insecure),
        )
        settings.announce()
        return settings

    # -- startup reporting -------------------------------------------------

    def announce(self) -> None:
        """Print the dev-fallback banner, if any fallback is in force."""
        if not self.insecure_defaults:
            return
        lines = [
            "INSECURE DEVELOPMENT DEFAULTS ARE IN USE",
            "",
        ]
        lines += [f"  * missing {item}" for item in self.insecure_defaults]
        lines += [
            "",
            "These keys are derived from this checkout's path. They are NOT secret.",
            "Anyone who can guess the path can forge a session cookie and decrypt",
            "every stored Delta API secret. Set the real values before exposing",
            "this app to the internet, then run with WEBAPP_ENV=production.",
        ]
        _banner(lines)

    def require_production_ready(self) -> None:
        """Raise unless this process is safe to expose publicly.

        ``main.py`` should call this behind an explicit opt-in check so an
        operator cannot accidentally serve traffic with dev keys.
        """
        if self.insecure_defaults:
            raise RuntimeError(
                "Not production ready - still using dev fallbacks for: "
                + ", ".join(self.insecure_defaults)
            )

    # -- derived values ----------------------------------------------------

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def cookie_secure(self) -> bool:
        """Only send the session cookie over HTTPS outside of debug."""
        return not self.debug

    def cookie_kwargs(self, max_age: int | None = None) -> dict:
        """Keyword arguments for ``Response.set_cookie`` for the session cookie.

        Always set the cookie through this so every router gets identical
        httponly / samesite / secure flags::

            response.set_cookie(**settings.cookie_kwargs(), value=token)
        """
        return {
            "key": self.session_cookie_name,
            "max_age": self.session_max_age if max_age is None else max_age,
            "httponly": True,
            "samesite": "lax",
            "secure": self.cookie_secure,
            "path": "/",
        }

    def webhook_url(self, token: str) -> str:
        """Public URL the user pastes into their TradingView alert."""
        return f"{self.webapp_base_url}/hook/{token}"

    @property
    def delta_hosts(self) -> tuple[DeltaHost, ...]:
        return DELTA_HOSTS


#: Process-wide settings singleton. Import this, do not rebuild it per request.
settings = Settings.from_env()


def get_settings() -> Settings:
    """FastAPI dependency form of :data:`settings`."""
    return settings
