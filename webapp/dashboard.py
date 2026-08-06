"""Authenticated dashboard router.

SHARED FILE - TWO AGENTS APPEND TO IT
=====================================
There is exactly ONE ``router`` in this module and every dashboard page hangs
off it. The file is split into clearly fenced sections; add routes inside your
own section and leave the others alone::

    SECTION 0  shared scaffolding      (templates, base_context, render, flash)
    SECTION 1  credentials + account   (owner: credentials-ui)
    SECTION 2  home / settings / positions / orders  (owner: settings-positions)

Shared helpers you should reuse rather than re-invent:

``render(request, "x.html", user, nav_active="x", **ctx)``
    Renders a template with the standard context (``request``, ``user``,
    ``site``, ``flash``, ``nav_active``).
``base_context(request, user, **extra)``
    Just the dict, if you need to post-process it.
``redirect_with(path, "some_flash_code")``
    303 redirect carrying a *coded* flash message. Register the code in
    ``FLASH_MESSAGES``. Free text is never round-tripped through the URL, so a
    crafted link cannot put attacker-chosen words on our page.

Template context deliberately does NOT include the ``Settings`` object: it
carries ``secret_key`` and ``credential_encryption_key``, and one typo in a
template would print them. Only the curated ``site`` dict is exposed.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete as sql_delete
from sqlalchemy.orm import Session

from .crypto import CredentialCryptoError, encrypt_secret, mask_secret
from .db import get_db
from .deps import (
    build_delta_client,
    get_active_credential,
    login_user,
    logout_user,
    require_user,
)
from .models import ApiCredential, User, utcnow
from .security import (
    MIN_PASSWORD_LENGTH,
    check_password_policy,
    hash_password,
    verify_password,
)
from .settings import DELTA_HOSTS, get_delta_host, is_live_host, normalize_base_url, settings

logger = logging.getLogger(__name__)

__all__ = [
    "router",
    "templates",
    "base_context",
    "render",
    "redirect_with",
    "FLASH_MESSAGES",
    # credentials/account section public surface (imported by tests)
    "VerifyOutcome",
    "verify_credential",
    "interpret_delta_response",
    "detected_egress_ip",
    "remember_egress_ip",
    "WALLET_BALANCES_PATH",
]

router = APIRouter(tags=["dashboard"])


# ===========================================================================
# SECTION 0 - shared scaffolding (do not duplicate this in your section)
# ===========================================================================

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

#: Coded flash messages. ``redirect_with(path, code)`` puts the CODE in the URL
#: and this table turns it back into words, so nothing user-supplied is ever
#: reflected into the page.
FLASH_MESSAGES: dict[str, tuple[str, str]] = {
    # credentials
    "cred_saved": ("ok", "API credential saved. Run Verify to confirm Delta accepts it."),
    "cred_replaced": ("ok", "API credential replaced. The previous key was deleted. Run Verify."),
    "cred_deleted": ("ok", "API credential deleted. This account can no longer place orders."),
    "cred_missing": ("error", "No API credential is stored yet. Add your Delta key below."),
    # account
    "password_changed": (
        "ok",
        "Password changed. Every other signed-in session has been logged out.",
    ),
}

#: Where a now-signed-out user is sent after deactivating or deleting.
#: ``auth.py`` owns ``/login`` and renders ``?m=<code>`` from its own NOTICES
#: table, so this router cannot hand it a message of its own - "logged_out" is
#: the closest existing, accurate code. (If richer copy is wanted, auth.py's
#: NOTICES needs `account_deactivated` / `account_deleted`; that file has
#: another owner, so it is flagged rather than edited here.)
SIGNED_OUT_PATH = "/login?m=logged_out"


def base_context(request: Request, user: Optional[User] = None, **extra: Any) -> dict[str, Any]:
    """Standard template context. See the module docstring for the rules."""
    code = request.query_params.get("msg", "")
    flash = FLASH_MESSAGES.get(code)

    context: dict[str, Any] = {
        "request": request,
        "user": user,
        "site": {
            "base_url": settings.webapp_base_url,
            "env_name": settings.env_name,
            "debug": settings.debug,
            "insecure_defaults": settings.insecure_defaults,
        },
        "flash": {"kind": flash[0], "text": flash[1]} if flash else None,
        "nav_active": "",
    }
    context.update(extra)
    return context


def render(
    request: Request,
    template_name: str,
    user: Optional[User] = None,
    *,
    status_code: int = 200,
    **context: Any,
) -> Response:
    """Render ``template_name`` with the shared context."""
    return templates.TemplateResponse(
        request,
        template_name,
        base_context(request, user, **context),
        status_code=status_code,
    )


def redirect_with(path: str, code: str = "") -> RedirectResponse:
    """303 redirect (POST -> GET) carrying a coded flash message."""
    target = f"{path}?msg={code}" if code else path
    return RedirectResponse(target, status_code=303)


# ===========================================================================
# SECTION 1 - CREDENTIALS + ACCOUNT        owner: credentials-ui agent
# ===========================================================================
#
# This is the most security-sensitive screen in the product. Rules enforced
# below, all of them deliberate:
#
#   * The API SECRET is encrypted with Fernet before it touches the database
#     and is NEVER rendered again - not masked, not truncated, not in an
#     error message, not in a log line. To change it you re-enter it.
#   * The API KEY is shown masked (uHaG57...USYe). On its own it cannot sign a
#     request, and users need it to tell two keys apart on Delta's site.
#   * "Verify" is READ-ONLY: GET /v2/wallet/balances. This screen can never
#     place an order.
#   * Delta keys are IP-WHITELISTED. The server's egress IP is a first-class
#     part of onboarding and is shown at the top of the page. It is only ever
#     reported from a source that actually knows it (an operator-set
#     WEBAPP_EGRESS_IP, or the client_ip Delta itself echoed back in an
#     ip_not_whitelisted_for_api_key response). It is never guessed.

#: Read-only endpoint used to prove a credential works.
WALLET_BALANCES_PATH = "/v2/wallet/balances"

#: How long to wait on Delta before giving up during a Verify.
VERIFY_TIMEOUT_SECONDS = 20.0

#: Delta error codes we translate into plain English.
CODE_INVALID_KEY = "invalid_api_key"
CODE_IP_NOT_WHITELISTED = "ip_not_whitelisted_for_api_key"
CODE_EXPIRED_SIGNATURE = "expired_signature"
CODE_UNAUTHORIZED = "unauthorized"

_IP_IN_TEXT = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

#: Process-wide memo of this server's public IP, learned from Delta. Not user
#: data (it is the same address for every tenant), so sharing it is correct.
_EGRESS: dict[str, str] = {}


# --- egress IP ------------------------------------------------------------


def _clean_ip(value: Any) -> Optional[str]:
    """Return ``value`` if it really is an IP address, else ``None``."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def remember_egress_ip(value: Any) -> Optional[str]:
    """Record an IP address that a *remote* service reported seeing us from."""
    ip = _clean_ip(value)
    if not ip:
        return None
    if _EGRESS.get("ip") != ip:
        logger.info("Learned this server's egress IP from Delta: %s", ip)
    _EGRESS["ip"] = ip
    _EGRESS["source"] = "delta"
    return ip


def _egress_ip_from_env() -> Optional[str]:
    """Operator-declared egress IP (``WEBAPP_EGRESS_IP``), if it parses.

    Read from the environment on every call rather than cached at import, so an
    operator can correct it without a code change and tests can set it.
    """
    return _clean_ip(os.getenv("WEBAPP_EGRESS_IP"))


def detected_egress_ip(credential: Optional[ApiCredential] = None) -> dict[str, Optional[str]]:
    """This server's public IP and where the value came from.

    Precedence: an operator-set ``WEBAPP_EGRESS_IP`` (authoritative, survives
    restarts) > an address Delta echoed back this process > an address parsed
    out of this credential's stored ``last_error`` (survives restarts too).

    Returns ``{"ip": None, "source": None}`` when nothing knows it. We would
    rather say "not determined yet" than print a plausible-looking lie that
    the user then whitelists.
    """
    from_env = _egress_ip_from_env()
    if from_env:
        return {"ip": from_env, "source": "env"}

    if _EGRESS.get("ip"):
        return {"ip": _EGRESS["ip"], "source": _EGRESS.get("source", "delta")}

    if credential is not None and credential.last_error:
        for candidate in _IP_IN_TEXT.findall(credential.last_error):
            ip = _clean_ip(candidate)
            if ip:
                return {"ip": ip, "source": "delta"}

    return {"ip": None, "source": None}


# --- Delta response parsing ----------------------------------------------


def _walk(payload: Any):
    """Yield every dict nested anywhere inside ``payload``."""
    if isinstance(payload, dict):
        yield payload
        for value in payload.values():
            yield from _walk(value)
    elif isinstance(payload, list):
        for item in payload:
            yield from _walk(item)


def _extract_error_code(payload: Any) -> Optional[str]:
    """Pull Delta's machine-readable error code out of a response body.

    Delta is not perfectly consistent: ``{"error": {"code": ...}}``,
    ``{"error": "invalid_api_key"}`` and ``{"code": ...}`` all occur.
    """
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
        if isinstance(error, dict):
            code = error.get("code")
            if isinstance(code, str) and code.strip():
                return code.strip()
        code = payload.get("code")
        if isinstance(code, str) and code.strip():
            return code.strip()
    for node in _walk(payload):
        code = node.get("code")
        if isinstance(code, str) and code.strip():
            return code.strip()
    return None


def _extract_client_ip(payload: Any) -> Optional[str]:
    """Find the ``client_ip`` Delta echoed back in an IP-whitelist rejection."""
    for node in _walk(payload):
        for key in ("client_ip", "clientIp", "ip"):
            ip = _clean_ip(node.get(key))
            if ip:
                return ip
    return None


def _normalize_balances(payload: Any) -> list[dict[str, str]]:
    """Flatten ``GET /v2/wallet/balances`` into rows a template can print."""
    rows: list[dict[str, str]] = []
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, list):
        return rows

    for item in result:
        if not isinstance(item, dict):
            continue
        asset = item.get("asset_symbol")
        if not asset:
            nested = item.get("asset")
            asset = nested.get("symbol") if isinstance(nested, dict) else nested
        balance = item.get("balance", "0")
        available = item.get("available_balance", item.get("available_balance_for_robo", ""))
        rows.append(
            {
                "asset": str(asset or "?"),
                "balance": str(balance if balance is not None else "0"),
                "available": str(available if available is not None else ""),
            }
        )

    def _magnitude(row: dict[str, str]) -> float:
        try:
            return abs(float(row["balance"]))
        except (TypeError, ValueError):
            return 0.0

    rows.sort(key=_magnitude, reverse=True)
    return rows


@dataclass
class VerifyOutcome:
    """Result of a read-only credential check, ready for a template."""

    ok: bool
    title: str
    detail: str
    code: Optional[str] = None
    client_ip: Optional[str] = None
    http_status: Optional[int] = None
    balances: list[dict[str, str]] = field(default_factory=list)
    #: Extra remediation lines rendered as a bullet list.
    steps: list[str] = field(default_factory=list)

    def as_last_error(self) -> Optional[str]:
        """The single human sentence persisted to ``ApiCredential.last_error``.

        Kept human-readable (other screens print it verbatim) and kept
        containing the literal client_ip when there is one, so the address
        survives a process restart - see :func:`detected_egress_ip`.
        """
        if self.ok:
            return None
        prefix = f"{self.code}: " if self.code else ""
        return f"{prefix}{self.detail}"[:2000]


def _host_menu_text(selected: str) -> str:
    """A one-line reminder of which hosts exist, for the invalid_api_key case."""
    parts = []
    for host in DELTA_HOSTS:
        marker = " <- currently selected" if host.url == selected else ""
        parts.append(f"{host.label}: {host.url}{marker}")
    return " | ".join(parts)


def interpret_delta_response(
    credential: ApiCredential,
    *,
    http_status: Optional[int],
    payload: Any,
    raw_text: str = "",
) -> VerifyOutcome:
    """Turn a Delta wallet-balances response into something a human can act on."""
    selected = normalize_base_url(credential.base_url)
    host = get_delta_host(selected)
    host_label = host.label if host else selected

    success = isinstance(payload, dict) and payload.get("success") is True
    if http_status is not None and 200 <= http_status < 300 and success:
        balances = _normalize_balances(payload)
        funded = [row for row in balances if row["balance"] not in ("", "0", "0.0", "0.00")]
        if funded:
            detail = (
                f"Delta accepted this key on {host_label} and returned "
                f"{len(funded)} funded wallet(s)."
            )
        elif balances:
            detail = (
                f"Delta accepted this key on {host_label}, but every wallet balance is "
                "zero. Fine for a fresh testnet account; an order would be rejected for "
                "insufficient margin until the account is funded."
            )
        else:
            detail = (
                f"Delta accepted this key on {host_label}. The account has no wallets "
                "with a balance yet, so an order would be rejected for insufficient "
                "margin until it is funded."
            )
        return VerifyOutcome(
            ok=True,
            title="Credential verified",
            detail=detail,
            http_status=http_status,
            balances=balances,
        )

    code = _extract_error_code(payload)
    client_ip = _extract_client_ip(payload)
    if client_ip:
        remember_egress_ip(client_ip)

    if code == CODE_IP_NOT_WHITELISTED:
        shown = client_ip or detected_egress_ip(credential)["ip"]
        if shown:
            detail = (
                "Delta refused this key because the request did not come from a "
                f"whitelisted address. Delta saw this server as {shown}. Add exactly "
                f"{shown} to the IP whitelist on this API key in your Delta account, "
                "save it there, then Verify again."
            )
        else:
            detail = (
                "Delta refused this key because the request did not come from a "
                "whitelisted address, but did not say which address it saw. Add this "
                "server's public IP to the key's whitelist on Delta and Verify again."
            )
        return VerifyOutcome(
            ok=False,
            title="This server's IP is not whitelisted on your key",
            detail=detail,
            code=code,
            client_ip=shown,
            http_status=http_status,
            steps=[
                "Open Delta -> Account -> API Keys and edit THIS key.",
                f"Add {shown} to its IP whitelist."
                if shown
                else "Add this server's public IP to its IP whitelist.",
                "Save on Delta. The change can take a minute to apply.",
                "Come back here and press Verify again.",
            ],
        )

    if code in (CODE_INVALID_KEY, CODE_UNAUTHORIZED):
        other_hosts = [h for h in DELTA_HOSTS if h.url != selected]
        return VerifyOutcome(
            ok=False,
            title="This key belongs to a different Delta platform",
            detail=(
                f"Delta rejected the key as unknown on {host_label} ({selected}). Delta "
                "API keys are host-specific: a key created on the testnet does not exist "
                "on the live exchange, and vice versa. Either you picked the wrong host "
                "above, or the key/secret was mistyped. "
                "Known hosts - " + _host_menu_text(selected)
            ),
            code=code,
            http_status=http_status,
            steps=(
                [f"Try {h.label} ({h.url}) instead." for h in other_hosts]
                + [
                    "Or re-copy the key AND the secret from Delta - the secret is only "
                    "shown once, at creation time.",
                ]
            ),
        )

    if code == CODE_EXPIRED_SIGNATURE:
        return VerifyOutcome(
            ok=False,
            title="This server's clock is out of sync",
            detail=(
                "Delta rejected the request signature as expired. Nothing is wrong with "
                "your API key - every Delta request is signed with a timestamp, and this "
                "server's clock has drifted outside the window Delta accepts. This is an "
                "operator fix, not something you can change from your Delta account."
            ),
            code=code,
            http_status=http_status,
            steps=[
                "Ask the operator to enable NTP time sync on this server "
                "(Linux: timedatectl set-ntp true, Windows: w32tm /resync).",
                "Then press Verify again.",
            ],
        )

    snippet = (raw_text or "").strip()
    if not snippet and payload is not None:
        try:
            snippet = json.dumps(payload)
        except (TypeError, ValueError):
            snippet = ""

    lead = f"{host_label} answered HTTP {http_status}"
    if code:
        lead += f" with error code {code!r}"
    tail = f"Response: {snippet[:400]}" if snippet else "No further detail was returned."
    return VerifyOutcome(
        ok=False,
        title="Delta rejected this credential",
        detail=f"{lead}. {tail}",
        code=code,
        http_status=http_status,
    )


def verify_credential(credential: ApiCredential) -> VerifyOutcome:
    """READ-ONLY check that ``credential`` can talk to Delta.

    Calls ``GET /v2/wallet/balances`` and nothing else. This function must
    never place, amend or cancel an order.

    Why it does not use ``DeltaExchangeAPI._make_request``: that helper logs the
    error and returns ``None`` on any non-2xx, discarding the response body -
    and the body is exactly what this screen exists to show the user (the error
    code, and the ``client_ip`` they have to whitelist). Signing is NOT
    reimplemented here; the client's own ``_generate_signature`` is used, so
    there is a single implementation of the HMAC scheme in the codebase.
    """
    import requests

    try:
        api = build_delta_client(credential)
    except CredentialCryptoError:
        logger.warning("Credential %s could not be decrypted", credential.id)
        return VerifyOutcome(
            ok=False,
            title="Stored secret could not be decrypted",
            detail=(
                "The saved API secret cannot be unsealed with this server's current "
                "encryption key. Re-enter your Delta API key and secret below to fix it."
            ),
            code="decryption_failed",
            steps=["Paste the API key and secret again and save.", "Then press Verify."],
        )
    except Exception as exc:  # pragma: no cover - import/config failure
        logger.exception("Could not build a Delta client for credential %s", credential.id)
        return VerifyOutcome(
            ok=False,
            title="Could not build an exchange client",
            detail=f"Internal error while preparing the request ({exc.__class__.__name__}).",
            code="client_error",
        )

    url = f"{normalize_base_url(api.base_url)}{WALLET_BALANCES_PATH}"
    timestamp = str(int(time.time()))
    signature = api._generate_signature("GET", WALLET_BALANCES_PATH, "", timestamp, "")
    headers = {
        "api-key": api.api_key,
        "signature": signature,
        "timestamp": timestamp,
        # Delta rejects requests with no User-Agent.
        "User-Agent": "algo-bot-python",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    try:
        response = api.session.get(url, headers=headers, timeout=VERIFY_TIMEOUT_SECONDS)
    except requests.exceptions.Timeout:
        return VerifyOutcome(
            ok=False,
            title="Delta did not respond in time",
            detail=(
                f"No answer from {api.base_url} within {int(VERIFY_TIMEOUT_SECONDS)} seconds. "
                "Delta may be degraded, or this server cannot reach it."
            ),
            code="timeout",
            steps=["Wait a moment and press Verify again."],
        )
    except requests.exceptions.RequestException as exc:
        return VerifyOutcome(
            ok=False,
            title="Could not reach Delta Exchange",
            detail=(
                f"The network request to {api.base_url} failed "
                f"({exc.__class__.__name__}). Check that the host is correct and that "
                "this server has outbound internet access."
            ),
            code="network_error",
        )
    finally:
        # The decrypted secret lives inside `api`; drop the reference promptly.
        try:
            api.session.close()
        except Exception:  # pragma: no cover - defensive
            pass

    raw_text = response.text or ""
    try:
        payload = response.json()
    except ValueError:
        payload = None

    return interpret_delta_response(
        credential,
        http_status=response.status_code,
        payload=payload,
        raw_text=raw_text,
    )


def _has_stray_whitespace(value: str) -> bool:
    """True if ``value`` has whitespace or a control character inside it.

    Delta keys and secrets are compact ASCII tokens. Anything else means the
    paste picked up a newline, a soft-wrap space or a zero-width character -
    which later surfaces as a baffling ``invalid_api_key``.
    """
    return any(ch.isspace() or ord(ch) < 0x20 for ch in value)


def _credentials_context(
    request: Request,
    user: User,
    credential: Optional[ApiCredential],
    *,
    form_error: Optional[str] = None,
    form_values: Optional[dict[str, str]] = None,
    verify: Optional[VerifyOutcome] = None,
) -> dict[str, Any]:
    """Everything credentials.html needs. No plaintext secret is ever in here."""
    values = {
        "label": "",
        "base_url": credential.base_url if credential else settings.default_delta_base_url,
        "api_key": "",
    }
    if form_values:
        values.update({k: v for k, v in form_values.items() if k != "api_secret"})

    return {
        "nav_active": "credentials",
        "credential": credential,
        "hosts": DELTA_HOSTS,
        "default_host": settings.default_delta_base_url,
        "egress": detected_egress_ip(credential),
        "form_error": form_error,
        "values": values,
        # Drives the "this is real money" acknowledgement server-side, so the
        # box is reachable even with JavaScript disabled.
        "selected_is_live": is_live_host(values["base_url"]),
        "verify": verify,
        "wallet_path": WALLET_BALANCES_PATH,
    }


@router.get("/credentials")
def credentials_page(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    """Show the stored credential (masked) and the add/replace form."""
    credential = get_active_credential(db, user)
    return render(
        request,
        "credentials.html",
        user,
        **_credentials_context(request, user, credential),
    )


@router.post("/credentials")
def save_credential(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    api_key: str = Form(""),
    api_secret: str = Form(""),
    base_url: str = Form(""),
    label: str = Form(""),
    confirm_live: str = Form(""),
) -> Response:
    """Store a new Delta credential, replacing any previous one.

    The secret is Fernet-sealed by :func:`webapp.crypto.encrypt_secret` before
    the row is added, and the plaintext is not written anywhere else - not to a
    log, not to the response, not back into the form on a validation error.
    """
    existing = get_active_credential(db, user)
    key = (api_key or "").strip()
    secret = (api_secret or "").strip()
    host_url = normalize_base_url(base_url or settings.default_delta_base_url)
    friendly_label = (label or "").strip()[:120] or "Delta API key"
    submitted = {"label": friendly_label, "base_url": host_url, "api_key": key}

    def _reject(message: str) -> Response:
        return render(
            request,
            "credentials.html",
            user,
            status_code=400,
            **_credentials_context(
                request, user, existing, form_error=message, form_values=submitted
            ),
        )

    if not key or not secret:
        return _reject("Both the API key and the API secret are required.")
    if get_delta_host(host_url) is None:
        return _reject("Choose one of the listed Delta hosts.")
    if len(key) > 255:
        return _reject("That API key is too long to be a Delta key - check what you pasted.")
    # A stray space or newline from a bad copy/paste is a very common cause of
    # a mystifying invalid_api_key later. Catch it here, where we can explain it.
    if _has_stray_whitespace(key):
        return _reject(
            "The API key contains a space or a line break. Copy it again from Delta, "
            "selecting only the key itself."
        )
    if _has_stray_whitespace(secret):
        return _reject(
            "The API secret contains a space or a line break. Copy it again from Delta, "
            "selecting only the secret itself."
        )
    if key == secret:
        return _reject(
            "The key and the secret are identical. Delta issues two different "
            "values; the secret is only shown once, when you create the key."
        )
    if is_live_host(host_url) and confirm_live.strip().lower() not in ("1", "on", "true", "yes"):
        return _reject(
            "You selected a LIVE Delta host. Tick the confirmation box to acknowledge "
            "that alerts sent here will trade real money."
        )

    try:
        sealed = encrypt_secret(secret)
    except CredentialCryptoError as exc:
        # exc never contains the plaintext - see webapp/crypto.py.
        logger.error("Refusing to store credential for user %s: %s", user.id, exc)
        return _reject(
            "This server cannot encrypt API secrets right now, so nothing was saved. "
            "The operator must configure CREDENTIAL_ENCRYPTION_KEY."
        )
    finally:
        secret = ""  # noqa: F841 - drop the plaintext reference immediately

    replaced = existing is not None
    if replaced:
        # v1 keeps exactly one credential per user. Delete the old rows rather
        # than leaving superseded secrets sealed in the table forever.
        db.execute(sql_delete(ApiCredential).where(ApiCredential.user_id == user.id))

    credential = ApiCredential(
        user_id=user.id,
        label=friendly_label,
        base_url=host_url,
        api_key=key,
        api_secret_encrypted=sealed,
        verified_at=None,
        last_error=None,
    )
    db.add(credential)
    db.commit()

    logger.info(
        "User %s %s Delta credential (host=%s key=%s)",
        user.id,
        "replaced" if replaced else "stored",
        host_url,
        mask_secret(key),  # masked, and the SECRET is never in a log line at all
    )
    return redirect_with("/credentials", "cred_replaced" if replaced else "cred_saved")


@router.post("/credentials/verify")
def verify_credential_route(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    """Run the read-only wallet-balances check and persist the outcome.

    Renders the result inline instead of redirecting: the useful part (the
    balances, or the exact IP to whitelist) does not belong in a URL.
    """
    credential = get_active_credential(db, user)
    if credential is None:
        return redirect_with("/credentials", "cred_missing")

    outcome = verify_credential(credential)

    if outcome.ok:
        credential.verified_at = utcnow()
        credential.last_error = None
    else:
        # A key that just failed is not "verified" any more, whatever it was
        # yesterday. Showing a stale green tick here would be dangerous.
        credential.verified_at = None
        credential.last_error = outcome.as_last_error()
    db.commit()

    logger.info(
        "Credential verify for user %s: ok=%s code=%s status=%s",
        user.id,
        outcome.ok,
        outcome.code,
        outcome.http_status,
    )
    return render(
        request,
        "credentials.html",
        user,
        **_credentials_context(request, user, credential, verify=outcome),
    )


@router.post("/credentials/delete")
def delete_credential(
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    """Forget the stored credential. Trading stops immediately."""
    db.execute(sql_delete(ApiCredential).where(ApiCredential.user_id == user.id))
    db.commit()
    logger.info("User %s deleted their Delta credential", user.id)
    return redirect_with("/credentials", "cred_deleted")


# --- account --------------------------------------------------------------


def _account_context(
    user: User,
    credential: Optional[ApiCredential],
    *,
    password_error: Optional[str] = None,
    danger_error: Optional[str] = None,
) -> dict[str, Any]:
    return {
        "nav_active": "account",
        "credential": credential,
        "password_error": password_error,
        "danger_error": danger_error,
        "min_password_length": MIN_PASSWORD_LENGTH,
    }


@router.get("/account")
def account_page(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    """Identity, password change, and the deactivate / delete paths."""
    credential = get_active_credential(db, user)
    return render(request, "account.html", user, **_account_context(user, credential))


@router.post("/account/password")
def change_password(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
) -> Response:
    """Change the password after re-checking the current one."""
    credential = get_active_credential(db, user)

    def _reject(message: str) -> Response:
        return render(
            request,
            "account.html",
            user,
            status_code=400,
            **_account_context(user, credential, password_error=message),
        )

    if not verify_password(current_password, user.password_hash):
        logger.info("Rejected password change for user %s: wrong current password", user.id)
        return _reject("Your current password is not correct.")
    if new_password != confirm_password:
        return _reject("The new password and its confirmation do not match.")
    problem = check_password_policy(new_password)
    if problem:
        return _reject(problem)
    if new_password == current_password:
        return _reject("The new password must be different from the current one.")

    user.password_hash = hash_password(new_password)
    db.commit()
    logger.info("User %s changed their password", user.id)

    # The session cookie carries a fingerprint of the password hash, so this
    # change just invalidated every session including this one. Re-issue the
    # cookie for THIS browser; every other device is now signed out.
    response = redirect_with("/account", "password_changed")
    login_user(response, user)
    return response


@router.post("/account/deactivate")
def deactivate_account(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    password: str = Form(""),
) -> Response:
    """Switch the account off without destroying anything.

    Reversible: signing in again reactivates it. Nothing can trade while a
    user is inactive because every session lookup rejects an inactive user.
    """
    credential = get_active_credential(db, user)
    if not verify_password(password, user.password_hash):
        return render(
            request,
            "account.html",
            user,
            status_code=400,
            **_account_context(
                user, credential, danger_error="Enter your current password to deactivate."
            ),
        )

    user.is_active = False
    db.commit()
    logger.info("User %s deactivated their account", user.id)

    response = redirect_with(SIGNED_OUT_PATH)
    logout_user(response)
    return response


@router.post("/account/delete")
def delete_account(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    password: str = Form(""),
    confirm: str = Form(""),
) -> Response:
    """Permanently delete the account and everything hanging off it.

    Cascades to credentials, settings, webhook tokens, signal logs and order
    logs. Requires the password AND the literal word DELETE, because there is
    no undo.
    """
    credential = get_active_credential(db, user)

    def _reject(message: str) -> Response:
        return render(
            request,
            "account.html",
            user,
            status_code=400,
            **_account_context(user, credential, danger_error=message),
        )

    if not verify_password(password, user.password_hash):
        return _reject("Enter your current password to delete the account.")
    if confirm.strip().upper() != "DELETE":
        return _reject('Type DELETE in the confirmation box to permanently delete the account.')

    user_id = user.id
    db.delete(user)
    db.commit()
    logger.info("User %s deleted their account and all associated data", user_id)

    response = redirect_with(SIGNED_OUT_PATH)
    logout_user(response)
    return response


# ===========================================================================
# SECTION 2 - HOME / SETTINGS / POSITIONS / ORDERS
# owner: settings-positions agent. Add your routes below this line.
# ===========================================================================
#
# Everything below belongs to the trading-ui agent: the console screens the
# user actually lives in.
#
#   GET  /                     overview (also renders a signed-out landing)
#   GET  /dashboard            overview (auth.py's post-login target)
#   GET  /settings             execution parameters + the kill switch
#   POST /settings             save parameters (validated, symbol resolved)
#   POST /settings/kill-switch flip trading_enabled
#   POST /webhook/rotate       issue a new webhook token
#   GET  /positions            live positions + wallet balances from Delta
#   GET  /orders               the audit trail: OrderLog + SignalLog
#
# Imports live here rather than in the shared block at the top of the file so
# that two agents editing this module never collide on the same lines.

import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import Query
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from .deps import (
    get_current_user,
    get_or_create_trading_settings,
    get_or_create_webhook_token,
    rotate_webhook_token,
    safe_next_url,
)
from .models import (
    DEFAULT_SYMBOL,
    OrderLog,
    OrderStatus,
    SignalLog,
    SignalStatus,
    TradingSettings,
    WebhookToken,
)

__all__ += [
    "SymbolCheck",
    "AccountSnapshot",
    "check_symbol",
    "load_account_snapshot",
    "clear_exchange_caches",
    "alert_body_json",
    "validate_settings_form",
    "POSITIONS_PATH",
    "PRODUCTS_PATH",
    "ORDERS_PAGE_SIZE",
]


FLASH_MESSAGES.update(
    {
        "settings_saved": ("ok", "Trading settings saved."),
        "trading_on": (
            "ok",
            "Trading is ON. Alerts that reach your webhook will now place real orders "
            "on your Delta account.",
        ),
        "trading_off": (
            "ok",
            "Trading is OFF. Incoming alerts are still logged, but nothing will be sent "
            "to the exchange.",
        ),
        "trading_needs_key": (
            "error",
            "Add a Delta API key before turning trading on - there is nothing to place "
            "orders with yet.",
        ),
        "webhook_rotated": (
            "warn",
            "New webhook URL issued. The previous URL is dead - update the alerts in "
            "TradingView now or they will stop working.",
        ),
    }
)


# --- constants -------------------------------------------------------------

#: Authenticated reads. Margined positions is the endpoint that exists on the
#: India hosts; /v2/positions needs a product filter and 400s without one.
POSITIONS_PATH = "/v2/positions/margined"
#: Public product catalogue, used to prove a symbol exists before an alert does.
PRODUCTS_PATH = "/v2/products"

#: A page render must never hang on a slow exchange.
EXCHANGE_TIMEOUT_SECONDS = 15.0
#: The overview is the most-loaded page, so it gives up sooner.
HOME_TIMEOUT_SECONDS = 8.0
PRODUCTS_TIMEOUT_SECONDS = 20.0

#: How long a fetched snapshot is reused for the overview page.
SNAPSHOT_TTL_SECONDS = 25.0
SNAPSHOT_CACHE_MAX = 512
#: The product catalogue changes rarely and is ~1 MB, so cache it per host.
PRODUCTS_TTL_SECONDS = 300.0

ORDERS_PAGE_SIZE = 25

#: Sanity ceiling on max_position_size. Nobody types 10 million on purpose.
MAX_SIZE_CEILING = 1_000_000
MAX_SYMBOL_LENGTH = 40

_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9._\-]*$")

#: Failures that say something about the CREDENTIAL rather than the network.
#: Only these are allowed to clear a credential's verified tick.
CREDENTIAL_FAULT_CODES = frozenset(
    {
        CODE_INVALID_KEY,
        CODE_UNAUTHORIZED,
        CODE_IP_NOT_WHITELISTED,
        CODE_EXPIRED_SIGNATURE,
        "decryption_failed",
    }
)

#: Signal outcomes that mean "this alert did not trade". Drives the failures
#: filter on the orders screen - the audit trail exists to show these.
PROBLEM_SIGNAL_STATUSES = (
    SignalStatus.REJECTED,
    SignalStatus.DISABLED,
    SignalStatus.BLOCKED,
    SignalStatus.FAILED,
)

#: The signal vocabulary this platform relays. It mirrors the single-user bot
#: at the repo root (webhook_receiver.py) so a strategy written for one works
#: on the other. The platform never invents a signal - it only forwards these.
SIGNAL_VOCABULARY = (
    ("BUY", "Open (or add to) a long position."),
    ("SELL", "Open (or add to) a short position."),
    ("EXIT", "Close the open position for this symbol."),
)

_HTTP_HEADERS = {
    # Delta rejects requests that arrive without a User-Agent.
    "User-Agent": "algo-bot-python",
    "Accept": "application/json",
}


# --- template filters ------------------------------------------------------


def _as_utc(value: Any) -> Optional[datetime]:
    """Coerce a stored timestamp to aware UTC.

    SQLite hands back naive datetimes even for ``DateTime(timezone=True)``;
    everything this app writes is UTC, so a naive value is simply tagged.
    """
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def fmt_datetime(value: Any, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    moment = _as_utc(value)
    return moment.strftime(fmt) if moment else "—"


def fmt_time(value: Any) -> str:
    moment = _as_utc(value)
    return moment.strftime("%H:%M:%S") if moment else "—"


def fmt_since(value: Any) -> str:
    """Coarse relative age: "12s ago", "4m ago", "3d ago"."""
    moment = _as_utc(value)
    if not moment:
        return "never"
    seconds = int((datetime.now(timezone.utc) - moment).total_seconds())
    if seconds < 0:
        return "just now"
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def fmt_number(value: Any, dash: str = "—") -> str:
    """Print an exchange number without float noise (0.10000000 -> 0.1)."""
    if value is None or value == "":
        return dash
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number == int(number) and abs(number) < 1e15:
        return str(int(number))
    return f"{number:.8f}".rstrip("0").rstrip(".")


def fmt_json(value: Any) -> str:
    """Pretty-print a stored raw_response for the audit trail."""
    if value in (None, ""):
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, indent=2, sort_keys=True)
    text = str(value)
    try:
        return json.dumps(json.loads(text), indent=2, sort_keys=True)
    except (TypeError, ValueError):
        return text


templates.env.filters["dt"] = fmt_datetime
templates.env.filters["hhmmss"] = fmt_time
templates.env.filters["since"] = fmt_since
templates.env.filters["num"] = fmt_number
templates.env.filters["prettyjson"] = fmt_json


# --- small utilities -------------------------------------------------------


def _redirect_target(raw: Any, fallback: str) -> str:
    """A same-site path with any query string stripped.

    ``redirect_with`` appends ``?msg=...``, so a target that already carries a
    query string would produce a broken URL.
    """
    return safe_next_url(str(raw or ""), fallback).split("?", 1)[0] or fallback


def _private(response: Response) -> Response:
    """Mark a response as never-cacheable.

    These pages carry balances, positions and order history. They must not sit
    in a proxy or in the back-button cache after a shared-machine sign-out.
    """
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    return response


def _parse_int(raw: Any) -> Optional[int]:
    """Lenient int parse: "5", " 5 ", "5.0" all work; anything else is None."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        number = float(text)
    except ValueError:
        return None
    return int(number) if number == int(number) else None


def _parse_page(raw: Any) -> int:
    """Query-string page number, clamped. Never raises a 422 at the user."""
    value = _parse_int(raw)
    if value is None or value < 1:
        return 1
    return min(value, 100_000)


def _pick(item: dict, *keys: str) -> Any:
    """First present, non-empty value among ``keys``."""
    for key in keys:
        if key in item and item[key] not in (None, ""):
            return item[key]
    return None


def _to_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --- authenticated exchange reads -----------------------------------------


def _authenticated_get(
    credential: ApiCredential,
    api: Any,
    path: str,
    params: Optional[dict] = None,
    *,
    timeout: float = EXCHANGE_TIMEOUT_SECONDS,
) -> tuple[Any, Optional[VerifyOutcome]]:
    """Signed GET that keeps the response body.

    Returns ``(payload, None)`` on success or ``(None, failure)`` on any
    problem, where ``failure`` is the same :class:`VerifyOutcome` the
    credentials screen renders - so ``invalid_api_key``,
    ``ip_not_whitelisted_for_api_key`` and ``expired_signature`` are explained
    identically everywhere in the product.

    ``DeltaExchangeAPI._make_request`` is deliberately not used: it returns
    ``None`` on a non-2xx and throws the body away, and the body is exactly
    what the user needs to see. The signing itself is NOT reimplemented - the
    client's own ``_generate_signature`` is called.

    READ-ONLY. Nothing in this function can place an order.
    """
    import requests

    query_string = f"?{urlencode(params)}" if params else ""
    timestamp = str(int(time.time()))
    signature = api._generate_signature("GET", path, "", timestamp, query_string)
    url = f"{normalize_base_url(api.base_url)}{path}{query_string}"
    headers = dict(_HTTP_HEADERS)
    headers.update(
        {
            "api-key": api.api_key,
            "signature": signature,
            "timestamp": timestamp,
            "Content-Type": "application/json",
        }
    )

    try:
        response = api.session.get(url, headers=headers, timeout=timeout)
    except requests.exceptions.Timeout:
        return None, VerifyOutcome(
            ok=False,
            title="Delta did not respond in time",
            detail=(
                f"No answer from {api.base_url} within {int(timeout)} seconds. Delta may "
                "be degraded, or this server cannot reach it right now. Your key and "
                "settings are untouched."
            ),
            code="timeout",
            steps=["Reload this page in a moment."],
        )
    except requests.exceptions.RequestException as exc:
        return None, VerifyOutcome(
            ok=False,
            title="Could not reach Delta Exchange",
            detail=(
                f"The network request to {api.base_url} failed ({exc.__class__.__name__}). "
                "Check that the host is correct and that this server has outbound "
                "internet access."
            ),
            code="network_error",
        )

    raw_text = response.text or ""
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if 200 <= response.status_code < 300 and isinstance(payload, dict) and payload.get("success"):
        return payload, None

    return None, interpret_delta_response(
        credential,
        http_status=response.status_code,
        payload=payload,
        raw_text=raw_text,
    )


def _normalize_positions(payload: Any) -> list[dict[str, Any]]:
    """Flatten a positions response into rows a template can print.

    Delta's field names differ a little between endpoints and hosts, so every
    value is looked up through a list of candidate keys and the untouched item
    is kept as JSON for the disclosure panel.
    """
    result = payload.get("result") if isinstance(payload, dict) else None
    if isinstance(result, dict):
        result = [result]
    if not isinstance(result, list):
        return []

    rows: list[dict[str, Any]] = []
    for item in result:
        if not isinstance(item, dict):
            continue

        size = _to_float(_pick(item, "size")) or 0.0
        if size == 0:
            # Delta keeps zero-size rows around after a position closes.
            continue

        product = item.get("product") if isinstance(item.get("product"), dict) else {}
        symbol = _pick(item, "product_symbol", "symbol") or product.get("symbol") or "?"

        entry = _to_float(_pick(item, "entry_price", "avg_price"))
        mark = _to_float(_pick(item, "mark_price", "index_price"))
        unrealized = _to_float(
            _pick(item, "unrealized_pnl", "unrealised_pnl", "unrealized_profit_loss")
        )

        rows.append(
            {
                "symbol": str(symbol),
                "product_id": _pick(item, "product_id") or product.get("id"),
                "size": size,
                "side": "LONG" if size > 0 else "SHORT",
                "abs_size": abs(size),
                "entry_price": entry,
                "mark_price": mark,
                "liquidation_price": _to_float(_pick(item, "liquidation_price")),
                "bankruptcy_price": _to_float(_pick(item, "bankruptcy_price")),
                "margin": _to_float(_pick(item, "margin")),
                "realized_pnl": _to_float(_pick(item, "realized_pnl", "realised_pnl")),
                "unrealized_pnl": unrealized,
                "raw": json.dumps(item, indent=2, sort_keys=True, default=str),
            }
        )

    rows.sort(key=lambda row: abs(row["size"]), reverse=True)
    return rows


@dataclass
class AccountSnapshot:
    """A read-only picture of one customer's Delta account.

    Holds plain data only - no ORM instances - because it is cached across
    requests and an attached instance would outlive its session.
    """

    credential_id: Optional[int] = None
    base_url: str = ""
    is_live: bool = False
    positions: list[dict[str, Any]] = field(default_factory=list)
    balances: list[dict[str, str]] = field(default_factory=list)
    failure: Optional[VerifyOutcome] = None
    balance_failure: Optional[VerifyOutcome] = None
    fetched_at: Optional[datetime] = None

    @property
    def ok(self) -> bool:
        return self.failure is None

    @property
    def has_open_position(self) -> bool:
        return bool(self.positions)

    @property
    def headline(self) -> Optional[dict[str, Any]]:
        """The single position worth showing on the overview."""
        return self.positions[0] if self.positions else None

    def position_for(self, symbol: Optional[str]) -> Optional[dict[str, Any]]:
        if not symbol:
            return None
        wanted = symbol.strip().upper()
        for row in self.positions:
            if row["symbol"].upper() == wanted:
                return row
        return None

    @property
    def funded_balances(self) -> list[dict[str, str]]:
        return [row for row in self.balances if _to_float(row.get("balance")) not in (None, 0.0)]


def load_account_snapshot(
    credential: Optional[ApiCredential],
    *,
    timeout: float = EXCHANGE_TIMEOUT_SECONDS,
    with_balances: bool = True,
) -> AccountSnapshot:
    """Fetch positions (and optionally balances) for one credential.

    Never raises: every failure lands in ``snapshot.failure`` as something a
    human can act on. Strictly read-only.
    """
    if credential is None:
        return AccountSnapshot()

    snapshot = AccountSnapshot(
        credential_id=credential.id,
        base_url=credential.base_url,
        is_live=credential.is_live,
        fetched_at=utcnow(),
    )

    try:
        api = build_delta_client(credential)
    except CredentialCryptoError:
        logger.warning("Credential %s could not be decrypted for a read", credential.id)
        snapshot.failure = VerifyOutcome(
            ok=False,
            title="Stored secret could not be decrypted",
            detail=(
                "The saved API secret cannot be unsealed with this server's current "
                "encryption key, so nothing can be read from your Delta account. "
                "Re-enter your API key and secret to fix it."
            ),
            code="decryption_failed",
            steps=["Open API Keys and save your Delta key and secret again."],
        )
        return snapshot
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("Could not build a Delta client for credential %s", credential.id)
        snapshot.failure = VerifyOutcome(
            ok=False,
            title="Could not build an exchange client",
            detail=f"Internal error while preparing the request ({exc.__class__.__name__}).",
            code="client_error",
        )
        return snapshot

    try:
        payload, failure = _authenticated_get(
            credential, api, POSITIONS_PATH, timeout=timeout
        )
        if failure is not None:
            snapshot.failure = failure
            return snapshot
        snapshot.positions = _normalize_positions(payload)

        if with_balances:
            wallet, wallet_failure = _authenticated_get(
                credential, api, WALLET_BALANCES_PATH, timeout=timeout
            )
            if wallet_failure is not None:
                snapshot.balance_failure = wallet_failure
            else:
                snapshot.balances = _normalize_balances(wallet)
    finally:
        # The decrypted secret lives inside `api`; drop the socket promptly.
        try:
            api.session.close()
        except Exception:  # pragma: no cover - defensive
            pass

    return snapshot


# --- snapshot cache (overview page only) -----------------------------------

_SNAPSHOT_CACHE: dict[tuple[int, int], tuple[float, AccountSnapshot]] = {}
_PRODUCTS_CACHE: dict[str, tuple[float, tuple[str, ...]]] = {}
_CACHE_LOCK = threading.Lock()


def clear_exchange_caches() -> None:
    """Drop every cached exchange read. Used by tests and after a rotation."""
    with _CACHE_LOCK:
        _SNAPSHOT_CACHE.clear()
        _PRODUCTS_CACHE.clear()


def _cached_snapshot(credential: ApiCredential, *, refresh: bool = False) -> AccountSnapshot:
    """Snapshot for the overview, reused for a few seconds.

    Keyed by (user, credential) so replacing a key never serves the previous
    key's data. Without this every overview load costs two signed round trips
    to Delta.
    """
    key = (credential.user_id, credential.id)
    now = time.monotonic()

    if not refresh:
        with _CACHE_LOCK:
            entry = _SNAPSHOT_CACHE.get(key)
        if entry and (now - entry[0]) < SNAPSHOT_TTL_SECONDS:
            return entry[1]

    snapshot = load_account_snapshot(credential, timeout=HOME_TIMEOUT_SECONDS)

    with _CACHE_LOCK:
        if len(_SNAPSHOT_CACHE) >= SNAPSHOT_CACHE_MAX:
            oldest = sorted(_SNAPSHOT_CACHE, key=lambda k: _SNAPSHOT_CACHE[k][0])
            for stale in oldest[: SNAPSHOT_CACHE_MAX // 2]:
                _SNAPSHOT_CACHE.pop(stale, None)
        _SNAPSHOT_CACHE[key] = (time.monotonic(), snapshot)
    return snapshot


def _apply_credential_health(
    db: Session, credential: ApiCredential, snapshot: AccountSnapshot
) -> None:
    """Keep the verified tick honest after a live read.

    A key that Delta just rejected is not verified any more, whatever it was
    yesterday - a stale green tick on this screen would be dangerous. Network
    timeouts say nothing about the key, so they leave the record alone.
    """
    failure = snapshot.failure
    changed = False

    if failure is None:
        if credential.verified_at is None or credential.last_error:
            credential.verified_at = utcnow()
            credential.last_error = None
            changed = True
    elif failure.code in CREDENTIAL_FAULT_CODES:
        message = failure.as_last_error()
        if credential.verified_at is not None or credential.last_error != message:
            credential.verified_at = None
            credential.last_error = message
            changed = True

    if changed:
        db.commit()


# --- symbol resolution -----------------------------------------------------


@dataclass
class SymbolCheck:
    """Does this symbol actually exist on the host the user's key belongs to?

    ``BTCUSDT`` does not exist on Delta India testnet - ``BTCUSD`` does. Every
    alert naming a symbol the exchange has never heard of fails silently at
    3am, so the symbol is resolved at save time instead.
    """

    symbol: str
    known: Optional[bool]      # True / False / None = could not check
    kind: str                  # ok | warn | error
    message: str
    base_url: str = ""
    suggestions: list[str] = field(default_factory=list)

    @property
    def checked(self) -> bool:
        return self.known is not None


def _fetch_product_symbols(base_url: str) -> tuple[Optional[tuple[str, ...]], Optional[str]]:
    """Every tradable symbol on ``base_url``. Public endpoint, no auth, cached.

    Returns ``(symbols, None)`` or ``(None, reason)``.
    """
    import requests

    host = normalize_base_url(base_url)
    now = time.monotonic()

    with _CACHE_LOCK:
        entry = _PRODUCTS_CACHE.get(host)
    if entry and (now - entry[0]) < PRODUCTS_TTL_SECONDS:
        return entry[1], None

    try:
        response = requests.get(
            f"{host}{PRODUCTS_PATH}",
            headers=_HTTP_HEADERS,
            timeout=PRODUCTS_TIMEOUT_SECONDS,
        )
    except requests.exceptions.Timeout:
        return None, f"{host} did not answer within {int(PRODUCTS_TIMEOUT_SECONDS)} seconds"
    except requests.exceptions.RequestException as exc:
        return None, f"{host} could not be reached ({exc.__class__.__name__})"

    if not (200 <= response.status_code < 300):
        return None, f"{host} answered HTTP {response.status_code} for {PRODUCTS_PATH}"

    try:
        payload = response.json()
    except ValueError:
        return None, f"{host} returned something that is not JSON for {PRODUCTS_PATH}"

    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, list):
        return None, f"{host} returned no product list"

    symbols = tuple(
        sorted(
            {
                str(item["symbol"]).strip().upper()
                for item in result
                if isinstance(item, dict) and item.get("symbol")
            }
        )
    )
    if not symbols:
        return None, f"{host} returned an empty product list"

    with _CACHE_LOCK:
        _PRODUCTS_CACHE[host] = (time.monotonic(), symbols)
    return symbols, None


def _suggest_symbols(symbol: str, symbols: tuple[str, ...], limit: int = 6) -> list[str]:
    """Nearby real symbols for a typo. BTCUSDT -> BTCUSD."""
    wanted = re.sub(r"[^A-Z0-9]", "", symbol.upper())
    if not wanted:
        return []

    scored: list[tuple[int, int, str]] = []
    for candidate in symbols:
        flat = re.sub(r"[^A-Z0-9]", "", candidate)
        if not flat:
            continue
        if wanted.startswith(flat) or flat.startswith(wanted):
            # BTCUSDT vs BTCUSD - almost always what the user meant.
            rank = 0
        elif wanted[:4] and flat.startswith(wanted[:4]):
            rank = 1
        elif wanted[:3] and flat.startswith(wanted[:3]):
            rank = 2
        else:
            continue
        scored.append((rank, abs(len(flat) - len(wanted)), candidate))

    scored.sort()
    return [candidate for _, _, candidate in scored[:limit]]


def check_symbol(base_url: str, symbol: str) -> SymbolCheck:
    """Resolve ``symbol`` against the live product catalogue of ``base_url``."""
    wanted = (symbol or "").strip().upper()
    host = normalize_base_url(base_url)
    host_label = get_delta_host(host).label if get_delta_host(host) else host

    if not wanted:
        return SymbolCheck(wanted, None, "error", "No symbol given.", host)

    symbols, reason = _fetch_product_symbols(host)
    if symbols is None:
        return SymbolCheck(
            symbol=wanted,
            known=None,
            kind="warn",
            message=(
                f"Saved, but this server could not confirm that {wanted} exists on "
                f"{host_label}: {reason}. Double-check the symbol in Delta's own "
                "interface - an alert naming a symbol the exchange does not list "
                "fails at the moment it fires."
            ),
            base_url=host,
        )

    if wanted in symbols:
        return SymbolCheck(
            symbol=wanted,
            known=True,
            kind="ok",
            message=f"{wanted} is listed on {host_label}.",
            base_url=host,
        )

    suggestions = _suggest_symbols(wanted, symbols)
    hint = ""
    if suggestions:
        hint = " Did you mean " + ", ".join(suggestions[:3]) + "?"
    return SymbolCheck(
        symbol=wanted,
        known=False,
        kind="error",
        message=(
            f"{host_label} does not list a product called {wanted}, so every alert for "
            f"it will fail.{hint}"
        ),
        base_url=host,
        suggestions=suggestions,
    )


# --- per-user statistics ---------------------------------------------------


def _utc_day_start() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _signal_stats(db: Session, user: User) -> dict[str, Any]:
    """Counts for today plus the all-time total, in two cheap queries."""
    since = _utc_day_start()

    by_status: dict[str, int] = {}
    for status_value, count in db.execute(
        select(SignalLog.status, func.count())
        .where(SignalLog.user_id == user.id, SignalLog.received_at >= since)
        .group_by(SignalLog.status)
    ).all():
        by_status[str(status_value)] = int(count)

    today = sum(by_status.values())
    problems = sum(by_status.get(str(s), 0) for s in PROBLEM_SIGNAL_STATUSES)
    total = db.scalar(
        select(func.count()).select_from(SignalLog).where(SignalLog.user_id == user.id)
    )

    return {
        "today": today,
        "today_executed": by_status.get(str(SignalStatus.EXECUTED), 0),
        "today_problems": problems,
        "by_status": by_status,
        "total": int(total or 0),
        "since": since,
    }


def _latest_signal(db: Session, user: User) -> Optional[SignalLog]:
    return db.scalar(
        select(SignalLog)
        .where(SignalLog.user_id == user.id)
        .order_by(SignalLog.received_at.desc(), SignalLog.id.desc())
        .limit(1)
    )


def _latest_order(db: Session, user: User) -> Optional[OrderLog]:
    return db.scalar(
        select(OrderLog)
        .where(OrderLog.user_id == user.id)
        .order_by(OrderLog.created_at.desc(), OrderLog.id.desc())
        .limit(1)
    )


# --- webhook panel ---------------------------------------------------------


def alert_body_json(symbol: str, signal: str = "{{strategy.order.action}}") -> str:
    """The exact JSON body to paste into a TradingView alert.

    ``signal`` defaults to TradingView's own placeholder, which expands to
    ``buy`` or ``sell`` when a strategy order fires. The braces are produced in
    Python and passed to the template as data, so Jinja never tries to evaluate
    them.
    """
    return json.dumps(
        {
            "signal": signal,
            "symbol": symbol,
            # Makes a re-delivered alert a no-op instead of a second order.
            "idempotency_key": "{{timenow}}",
        },
        indent=2,
    )


def _webhook_panel(
    db: Session,
    user: User,
    trading: TradingSettings,
    token: Optional[WebhookToken] = None,
) -> dict[str, Any]:
    """Everything the webhook card needs: URL, alert body, health."""
    token = token or get_or_create_webhook_token(db, user)
    return {
        "webhook_token": token,
        "webhook_url": settings.webhook_url(token.token),
        "alert_body": alert_body_json(trading.symbol),
        "alert_examples": [
            (name, alert_body_json(trading.symbol, name), description)
            for name, description in SIGNAL_VOCABULARY
        ],
        "signal_vocabulary": SIGNAL_VOCABULARY,
        "base_url_is_placeholder": settings.webapp_base_url.startswith("http://localhost"),
    }


# ===========================================================================
# Overview
# ===========================================================================


def _setup_steps(
    credential: Optional[ApiCredential],
    trading: TradingSettings,
    token: WebhookToken,
    stats: dict[str, Any],
) -> list[dict[str, Any]]:
    """The four things that must be true before an alert can trade."""
    has_signals = bool(token.last_used_at) or stats["total"] > 0
    return [
        {
            "title": "Store your Delta API key",
            "done": credential is not None,
            "href": "/credentials",
            "cta": "Add your key",
            "detail": (
                "Your own key, encrypted at rest. This platform never holds funds."
                if credential is None
                else f"{credential.label} - {credential.api_key_masked}"
            ),
        },
        {
            "title": "Verify the key against Delta",
            "done": credential is not None and credential.is_verified,
            "href": "/credentials",
            "cta": "Verify now",
            "detail": (
                "Delta keys are IP-whitelisted. Verifying proves this server's address "
                "is on your key's whitelist and that the key belongs to this host."
                if credential is None or not credential.is_verified
                else f"Last verified {fmt_datetime(credential.verified_at)} UTC."
            ),
        },
        {
            "title": "Send a test alert from TradingView",
            "done": has_signals,
            "href": "#webhook",
            "cta": "Get the URL",
            "detail": (
                "Point your alert's webhook URL at the address below. Nothing appears "
                "in Orders until TradingView actually calls it."
                if not has_signals
                else f"{stats['total']} alert(s) received so far."
            ),
        },
        {
            "title": "Turn the kill switch on",
            "done": bool(trading.trading_enabled),
            "href": "/settings",
            "cta": "Open settings",
            "detail": (
                "Alerts are logged but never traded while trading is off."
                if not trading.trading_enabled
                else f"Trading {trading.position_size} unit(s) of {trading.symbol} "
                f"as {trading.order_type} orders."
            ),
        },
    ]


def _render_home(
    request: Request,
    user: User,
    db: Session,
    *,
    refresh: bool = False,
) -> Response:
    trading = get_or_create_trading_settings(db, user)
    credential = get_active_credential(db, user)
    stats = _signal_stats(db, user)

    snapshot = AccountSnapshot()
    if credential is not None:
        snapshot = _cached_snapshot(credential, refresh=refresh)

    token = get_or_create_webhook_token(db, user)
    steps = _setup_steps(credential, trading, token, stats)
    next_step = next((step for step in steps if not step["done"]), None)

    context = {
        "nav_active": "home",
        "trading": trading,
        "credential": credential,
        "snapshot": snapshot,
        "position": snapshot.position_for(trading.symbol) or snapshot.headline,
        "stats": stats,
        "steps": steps,
        "next_step": next_step,
        "ready": next_step is None,
        "latest_signal": _latest_signal(db, user),
        "latest_order": _latest_order(db, user),
        "host_label": (
            get_delta_host(credential.base_url).label
            if credential and get_delta_host(credential.base_url)
            else (credential.base_url if credential else settings.default_delta_base_url)
        ),
    }
    context.update(_webhook_panel(db, user, trading, token))
    return _private(render(request, "dashboard.html", user, **context))


@router.get("/")
def root_page(
    request: Request,
    user: Optional[User] = Depends(get_current_user),
    db: Session = Depends(get_db),
    refresh: str = Query(""),
) -> Response:
    """Overview for a signed-in user, or the signed-out explainer.

    ``/`` stays reachable without a session so that the flash after deleting or
    deactivating an account has somewhere to land.
    """
    if user is None:
        return _private(render(request, "dashboard.html", None, nav_active="home"))
    return _render_home(request, user, db, refresh=bool(refresh))


@router.get("/dashboard")
def dashboard_page(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    refresh: str = Query(""),
) -> Response:
    """The post-login landing page (auth.py redirects here)."""
    return _render_home(request, user, db, refresh=bool(refresh))


# ===========================================================================
# Settings - execution parameters and the kill switch
# ===========================================================================


def validate_settings_form(
    symbol: Any,
    position_size: Any,
    order_type: Any,
    max_position_size: Any,
) -> tuple[Optional[dict[str, Any]], list[str]]:
    """Validate the settings form. Returns ``(cleaned, errors)``.

    Kept free of FastAPI and the database so it can be unit-tested directly.
    """
    errors: list[str] = []

    clean_symbol = str(symbol or "").strip().upper()
    if not clean_symbol:
        errors.append("Symbol is required - there is no sensible default for your strategy.")
    elif len(clean_symbol) > MAX_SYMBOL_LENGTH:
        errors.append(f"Symbol must be at most {MAX_SYMBOL_LENGTH} characters.")
    elif not _SYMBOL_RE.match(clean_symbol):
        errors.append(
            "Symbol may only contain letters, digits, dot, dash and underscore "
            "(for example BTCUSD)."
        )

    size = _parse_int(position_size)
    if size is None:
        errors.append("Position size must be a whole number of units.")
    elif size < 1:
        errors.append("Position size must be at least 1 - a zero-size order is not an order.")

    ceiling = _parse_int(max_position_size)
    if ceiling is None:
        errors.append("Maximum position size must be a whole number of units.")
    elif ceiling < 1:
        errors.append("Maximum position size must be at least 1.")
    elif ceiling > MAX_SIZE_CEILING:
        errors.append(f"Maximum position size must be at most {MAX_SIZE_CEILING:,}.")

    if size is not None and ceiling is not None and size > ceiling:
        errors.append(
            f"Position size ({size}) is larger than the maximum position size "
            f"({ceiling}). Every order would be blocked. Raise the maximum, or lower "
            "the position size."
        )

    clean_type = str(order_type or "").strip().upper()
    if clean_type not in ("MARKET", "LIMIT"):
        errors.append("Order type must be MARKET or LIMIT.")

    if errors:
        return None, errors

    return (
        {
            "symbol": clean_symbol,
            "position_size": size,
            "order_type": clean_type,
            "max_position_size": ceiling,
        },
        [],
    )


def _settings_context(
    db: Session,
    user: User,
    trading: TradingSettings,
    credential: Optional[ApiCredential],
    *,
    errors: Optional[list[str]] = None,
    values: Optional[dict[str, Any]] = None,
    symbol_check: Optional[SymbolCheck] = None,
    saved: bool = False,
) -> dict[str, Any]:
    host = credential.base_url if credential else settings.default_delta_base_url
    host_meta = get_delta_host(host)
    context: dict[str, Any] = {
        "nav_active": "settings",
        "trading": trading,
        "credential": credential,
        "errors": errors or [],
        "symbol_check": symbol_check,
        "saved": saved,
        "host": host,
        "host_label": host_meta.label if host_meta else host,
        "host_is_live": is_live_host(host),
        "max_size_ceiling": MAX_SIZE_CEILING,
        "default_symbol": DEFAULT_SYMBOL,
        "values": values
        or {
            "symbol": trading.symbol,
            "position_size": trading.position_size,
            "order_type": trading.order_type,
            "max_position_size": trading.max_position_size,
        },
    }
    context.update(_webhook_panel(db, user, trading))
    return context


@router.get("/settings")
def settings_page(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    """Execution parameters, the kill switch, and the webhook URL."""
    trading = get_or_create_trading_settings(db, user)
    credential = get_active_credential(db, user)
    return _private(
        render(
            request,
            "settings.html",
            user,
            **_settings_context(db, user, trading, credential),
        )
    )


@router.post("/settings")
def save_settings(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    symbol: str = Form(""),
    position_size: str = Form(""),
    order_type: str = Form("MARKET"),
    max_position_size: str = Form(""),
) -> Response:
    """Save the execution parameters, then resolve the symbol on the exchange.

    The kill switch is deliberately NOT part of this form - it has its own
    endpoint, so saving a parameter can never flip trading on by accident.
    """
    trading = get_or_create_trading_settings(db, user)
    credential = get_active_credential(db, user)

    submitted = {
        "symbol": str(symbol or "").strip().upper(),
        "position_size": str(position_size or "").strip(),
        "order_type": str(order_type or "").strip().upper(),
        "max_position_size": str(max_position_size or "").strip(),
    }

    cleaned, errors = validate_settings_form(
        symbol, position_size, order_type, max_position_size
    )
    if errors:
        return _private(
            render(
                request,
                "settings.html",
                user,
                status_code=400,
                **_settings_context(
                    db, user, trading, credential, errors=errors, values=submitted
                ),
            )
        )

    trading.symbol = cleaned["symbol"]
    trading.position_size = cleaned["position_size"]
    trading.order_type = cleaned["order_type"]
    trading.max_position_size = cleaned["max_position_size"]
    db.commit()
    db.refresh(trading)

    logger.info(
        "User %s saved trading settings: %s %s x%s (max %s)",
        user.id,
        trading.symbol,
        trading.order_type,
        trading.position_size,
        trading.max_position_size,
    )

    # Resolve the symbol against the host the user's key belongs to. A symbol
    # the exchange does not list is the single most common cause of a strategy
    # that "does nothing" - catch it here, not at 3am in the order log.
    host = credential.base_url if credential else settings.default_delta_base_url
    check = check_symbol(host, trading.symbol)

    if check.known:
        return redirect_with("/settings", "settings_saved")

    # The save already happened; render inline so the warning is not lost in a
    # redirect.
    return _private(
        render(
            request,
            "settings.html",
            user,
            **_settings_context(
                db, user, trading, credential, symbol_check=check, saved=True
            ),
        )
    )


@router.post("/settings/kill-switch")
def toggle_kill_switch(
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    enable: str = Form(""),
    next_url: str = Form("/settings", alias="next"),
) -> Response:
    """Flip ``trading_enabled``.

    Its own endpoint with its own control, because this is the difference
    between "an alert is logged" and "an alert moves money".
    """
    target = _redirect_target(next_url, "/settings")
    wants_on = str(enable).strip().lower() in ("1", "on", "true", "yes")
    trading = get_or_create_trading_settings(db, user)

    if wants_on and get_active_credential(db, user) is None:
        # Enabling with no key would just queue up failures.
        return redirect_with(target, "trading_needs_key")

    trading.trading_enabled = wants_on
    db.commit()
    logger.info("User %s turned trading %s", user.id, "ON" if wants_on else "OFF")
    return redirect_with(target, "trading_on" if wants_on else "trading_off")


@router.post("/webhook/rotate")
def rotate_webhook(
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    next_url: str = Form("/settings", alias="next"),
) -> Response:
    """Issue a new webhook token and kill the old one immediately."""
    target = _redirect_target(next_url, "/settings")
    rotate_webhook_token(db, user)
    return redirect_with(target, "webhook_rotated")


# ===========================================================================
# Positions - live read of the customer's own Delta account
# ===========================================================================


@router.get("/positions")
def positions_page(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    """Open positions and wallet balances, read live with the user's own key.

    Always fetched fresh - a cached position is worse than no position - and
    the result is allowed to correct the credential's verified state.
    """
    trading = get_or_create_trading_settings(db, user)
    credential = get_active_credential(db, user)

    snapshot = AccountSnapshot()
    if credential is not None:
        snapshot = load_account_snapshot(credential)
        _apply_credential_health(db, credential, snapshot)

    host_meta = get_delta_host(credential.base_url) if credential else None
    return _private(
        render(
            request,
            "positions.html",
            user,
            nav_active="positions",
            trading=trading,
            credential=credential,
            snapshot=snapshot,
            configured_position=snapshot.position_for(trading.symbol),
            host_label=(
                host_meta.label
                if host_meta
                else (credential.base_url if credential else settings.default_delta_base_url)
            ),
            positions_path=POSITIONS_PATH,
            wallet_path=WALLET_BALANCES_PATH,
            egress=detected_egress_ip(credential),
        )
    )


# ===========================================================================
# Orders - the audit trail
# ===========================================================================


@dataclass
class Page:
    """One page of rows plus everything a pager needs to draw itself."""

    items: list
    number: int
    size: int
    total: int
    path: str = "/orders"
    params: dict[str, str] = field(default_factory=dict)

    @property
    def pages(self) -> int:
        return max(1, (self.total + self.size - 1) // self.size)

    @property
    def first_index(self) -> int:
        return 0 if not self.total else (self.number - 1) * self.size + 1

    @property
    def last_index(self) -> int:
        return min(self.number * self.size, self.total)

    @property
    def has_prev(self) -> bool:
        return self.number > 1

    @property
    def has_next(self) -> bool:
        return self.number < self.pages

    def url(self, number: int) -> str:
        params = {k: v for k, v in self.params.items() if v}
        params["page"] = str(number)
        return f"{self.path}?{urlencode(params)}"


def _paginate(db: Session, statement, count_statement, page_number: int, size: int) -> tuple[list, int]:
    total = int(db.scalar(count_statement) or 0)
    offset = (page_number - 1) * size
    if total and offset >= total:
        # Someone hand-edited ?page=; show the last real page instead of nothing.
        page_number = max(1, (total + size - 1) // size)
        offset = (page_number - 1) * size
    rows = list(db.scalars(statement.offset(offset).limit(size)))
    return rows, total


@router.get("/orders")
def orders_page(
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    view: str = Query("orders"),
    page: str = Query("1"),
    only: str = Query(""),
) -> Response:
    """Every alert received and every order attempted, newest first.

    This is the product's core value: when a strategy does nothing at 3am, the
    answer is on this page. Failures are shown, not hidden - the exact payload
    that arrived, the decision that was made, and what Delta said back.
    """
    trading = get_or_create_trading_settings(db, user)
    which = "signals" if str(view).strip().lower() == "signals" else "orders"
    problems_only = str(only).strip().lower() in ("1", "problems", "fail", "failures", "true")
    number = _parse_page(page)
    params = {"view": which, "only": "problems" if problems_only else ""}

    if which == "signals":
        conditions = [SignalLog.user_id == user.id]
        if problems_only:
            conditions.append(SignalLog.status.in_([str(s) for s in PROBLEM_SIGNAL_STATUSES]))
        statement = (
            select(SignalLog)
            .where(*conditions)
            .order_by(SignalLog.received_at.desc(), SignalLog.id.desc())
        )
        count_statement = select(func.count()).select_from(SignalLog).where(*conditions)
    else:
        conditions = [OrderLog.user_id == user.id]
        if problems_only:
            conditions.append(OrderLog.status != str(OrderStatus.PLACED))
        statement = (
            select(OrderLog)
            .where(*conditions)
            .options(selectinload(OrderLog.signal_log))
            .order_by(OrderLog.created_at.desc(), OrderLog.id.desc())
        )
        count_statement = select(func.count()).select_from(OrderLog).where(*conditions)

    rows, total = _paginate(db, statement, count_statement, number, ORDERS_PAGE_SIZE)
    number = min(number, max(1, (total + ORDERS_PAGE_SIZE - 1) // ORDERS_PAGE_SIZE))

    return _private(
        render(
            request,
            "orders.html",
            user,
            nav_active="orders",
            trading=trading,
            view=which,
            problems_only=problems_only,
            page=Page(rows, number, ORDERS_PAGE_SIZE, total, "/orders", params),
            stats=_signal_stats(db, user),
            order_total=int(
                db.scalar(
                    select(func.count()).select_from(OrderLog).where(OrderLog.user_id == user.id)
                )
                or 0
            ),
            signal_statuses=[str(s) for s in SignalStatus],
        )
    )
