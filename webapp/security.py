"""Password hashing, signed session tokens, opaque tokens, constant-time compare.

Password storage
----------------
Argon2id via passlib. Argon2 rather than bcrypt because passlib 1.7.4 (the final
release) probes its bcrypt backend by hashing a >72-byte password, which bcrypt
5.x rejects outright - the pair is simply broken on a current install. Argon2
also has no length ceiling, so we never have to silently truncate a passphrase.

If a *working* bcrypt backend happens to be present it is registered as a
deprecated verify-only scheme, so a legacy hash still logs in and is transparently
upgraded on the next successful login (see :func:`needs_rehash`).

Session cookies
---------------
The cookie is an ``itsdangerous`` signed, timestamped payload - not a database
row. It carries the user id plus a fingerprint of the password hash, so changing
a password invalidates every outstanding session on every device.

Nothing here ever logs a password, a token, or key material.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from typing import Any

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from passlib.context import CryptContext

from .settings import settings

logger = logging.getLogger(__name__)

__all__ = [
    "hash_password",
    "verify_password",
    "needs_rehash",
    "check_password_policy",
    "MIN_PASSWORD_LENGTH",
    "MAX_PASSWORD_LENGTH",
    "normalize_email",
    "validate_email_address",
    "generate_webhook_token",
    "generate_secret_key",
    "generate_opaque_token",
    "constant_time_compare",
    "create_session_token",
    "read_session_token",
    "session_fingerprint",
]


# ---------------------------------------------------------------------------
# password hashing
# ---------------------------------------------------------------------------

MIN_PASSWORD_LENGTH = 10
#: Upper bound so a multi-megabyte "password" cannot be used as a CPU DoS.
MAX_PASSWORD_LENGTH = 1024


def _bcrypt_backend_is_usable() -> bool:
    """True only if passlib can actually drive bcrypt on this interpreter.

    passlib logs its own failure with a full traceback at WARNING, which would
    scare an operator about a backend we do not even use, so the probe runs
    with that logger muted.
    """
    passlib_bcrypt_log = logging.getLogger("passlib.handlers.bcrypt")
    previous_level = passlib_bcrypt_log.level
    passlib_bcrypt_log.setLevel(logging.ERROR)
    try:
        from passlib.hash import bcrypt as _bcrypt

        # Exercise the exact path that breaks on passlib 1.7.4 + bcrypt 5.x:
        # a password longer than 72 bytes. rounds=4 keeps the probe ~1ms.
        _bcrypt.using(rounds=4).hash("x" * 100)
    except Exception as exc:
        logger.debug("bcrypt backend unavailable (%s); argon2 only", exc.__class__.__name__)
        return False
    finally:
        passlib_bcrypt_log.setLevel(previous_level)
    return True


def _build_context() -> CryptContext:
    schemes = ["argon2"]
    deprecated: list[str] = []
    if _bcrypt_backend_is_usable():
        schemes.append("bcrypt")
        deprecated.append("bcrypt")
    return CryptContext(
        schemes=schemes,
        default="argon2",
        deprecated=deprecated or "auto",
        # Defaults are argon2-cffi's own recommendation (m=64MiB, t=3, p=4).
        argon2__type="ID",
    )


pwd_context: CryptContext = _build_context()


def check_password_policy(password: str) -> str | None:
    """Return a human-readable problem with ``password``, or ``None`` if fine.

    Intentionally minimal: length only. Composition rules ("must contain a
    symbol") push users toward weaker, more memorable-to-a-cracker passwords.
    """
    if password is None or not password:
        return "Password is required."
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
    return None


def hash_password(password: str) -> str:
    """Hash a plaintext password with Argon2id.

    Raises ``ValueError`` if the password violates :func:`check_password_policy`,
    so no caller can store a hash of an empty string.
    """
    problem = check_password_policy(password)
    if problem:
        raise ValueError(problem)
    return pwd_context.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    """Constant-time-ish check of ``password`` against a stored hash.

    Never raises: a malformed, empty or unknown-scheme hash is simply a failed
    login, not a 500.
    """
    if not password or not password_hash:
        return False
    if len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        return pwd_context.verify(password, password_hash)
    except Exception as exc:
        logger.warning("Password verification failed: %s", exc.__class__.__name__)
        return False


def needs_rehash(password_hash: str | None) -> bool:
    """True when a successful login should re-store the hash with current params."""
    if not password_hash:
        return False
    try:
        return pwd_context.needs_update(password_hash)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# email
# ---------------------------------------------------------------------------


def normalize_email(email: str | None) -> str:
    """Canonical storage form: trimmed and lowercased.

    ``User.email`` is unique on this value, so every write path must use it.
    The ORM enforces it as well (see ``User.email`` validator).
    """
    return (email or "").strip().lower()


def validate_email_address(email: str | None) -> str:
    """Validate syntax and return the normalized address.

    Raises ``ValueError`` with a user-presentable message. Deliverability (DNS)
    checks are deliberately OFF - this app must install on an offline VPS.
    """
    candidate = normalize_email(email)
    if not candidate:
        raise ValueError("Email address is required.")
    try:
        from email_validator import EmailNotValidError, validate_email
    except Exception:  # pragma: no cover - dependency missing
        if "@" not in candidate or "." not in candidate.split("@")[-1]:
            raise ValueError("Enter a valid email address.") from None
        return candidate
    try:
        result = validate_email(candidate, check_deliverability=False)
    except EmailNotValidError as exc:
        raise ValueError(f"Enter a valid email address ({exc}).") from None
    return normalize_email(result.normalized)


# ---------------------------------------------------------------------------
# opaque tokens
# ---------------------------------------------------------------------------


def generate_opaque_token(nbytes: int = 32) -> str:
    """URL-safe random token with ``nbytes`` of entropy."""
    return secrets.token_urlsafe(nbytes)


def generate_webhook_token() -> str:
    """Per-user webhook token: 32 bytes of entropy, URL-safe, unguessable.

    This value IS the credential for ``POST /hook/{token}``, so it is compared
    in constant time and is rotatable by the user.
    """
    return secrets.token_urlsafe(32)


def generate_secret_key() -> str:
    """A value suitable for ``WEBAPP_SECRET_KEY``."""
    return secrets.token_urlsafe(48)


def constant_time_compare(left: str | bytes | None, right: str | bytes | None) -> bool:
    """Timing-safe equality for secrets (webhook tokens, fingerprints).

    Returns ``False`` for ``None`` on either side instead of raising.
    """
    if left is None or right is None:
        return False
    if isinstance(left, str):
        left = left.encode("utf-8", "surrogatepass")
    if isinstance(right, str):
        right = right.encode("utf-8", "surrogatepass")
    return hmac.compare_digest(left, right)


# ---------------------------------------------------------------------------
# signed session cookie
# ---------------------------------------------------------------------------

_SESSION_SALT = "webapp.session.v1"


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt=_SESSION_SALT)


def session_fingerprint(password_hash: str | None) -> str:
    """Short, non-reversible marker of the current password hash.

    Embedded in the session cookie so that changing a password logs every
    session out. The password hash itself never leaves the database.
    """
    digest = hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()
    return digest[:16]


def create_session_token(user_id: int, password_hash: str | None) -> str:
    """Sign a session cookie value for ``user_id``.

    Prefer ``webapp.deps.login_user(response, user)``, which also applies the
    right cookie flags.
    """
    payload = {"uid": int(user_id), "fp": session_fingerprint(password_hash)}
    return _serializer().dumps(payload)


def read_session_token(token: str | None, max_age: int | None = None) -> dict[str, Any] | None:
    """Verify and decode a session cookie. Returns ``None`` if unusable.

    ``None`` covers every failure mode - absent, tampered, expired, or signed
    with a previous ``WEBAPP_SECRET_KEY``.
    """
    if not token:
        return None
    age = settings.session_max_age if max_age is None else max_age
    try:
        data = _serializer().loads(token, max_age=age)
    except SignatureExpired:
        return None
    except BadSignature:
        return None
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Session token rejected: %s", exc.__class__.__name__)
        return None
    if not isinstance(data, dict) or "uid" not in data:
        return None
    try:
        data["uid"] = int(data["uid"])
    except (TypeError, ValueError):
        return None
    return data
