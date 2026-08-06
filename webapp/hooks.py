"""``POST /hook/{token}`` - the endpoint TradingView calls.

This is the only unauthenticated write path in the application, so it is written
defensively:

* The token is the ONLY credential. It is looked up by exact match and then
  re-checked with a constant-time comparison, and every failure - unknown token,
  rotated token, deactivated token, deactivated account - returns the identical
  ``404`` with the identical body. Nothing here reveals whether a token ever
  existed.
* A :class:`~webapp.models.SignalLog` row is written for EVERY request that
  carries a valid token, BEFORE any trading happens, including requests that are
  then rejected. That row is the customer's audit trail and it is the thing that
  makes the endpoint idempotent.
* Idempotency is enforced by the DATABASE. The insert of that ``SignalLog`` hits
  ``uq_signal_logs_user_idempotency``; a duplicate raises ``IntegrityError`` and
  we replay the original outcome instead of trading again. Two concurrent
  deliveries of the same alert cannot both get past an INSERT, which an
  ``if already_exists`` check could never guarantee.
* Failures return non-2xx with a plain-language body, so they show up in the
  customer's TradingView alert log instead of silently doing nothing.

The handler body runs in a worker thread (:func:`run_in_threadpool`) because
every database and exchange call below is blocking, and blocking the event loop
would stall every other customer's webhook.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .db import get_db
from .deps import touch_webhook_token
from .executor import (
    AlertPayload,
    ExecutionResult,
    execute_signal,
    parse_alert_payload,
    unknown_signal_message,
)
from .models import SignalLog, SignalStatus, User, WebhookToken, utcnow
from .security import constant_time_compare

logger = logging.getLogger(__name__)

router = APIRouter(tags=["webhook"])

__all__ = ["router", "handle_webhook", "resolve_webhook_token", "extract_idempotency_key"]

#: TradingView alert bodies are tiny. Anything bigger is a bug or an attack.
MAX_BODY_BYTES = 64 * 1024

#: ``SignalLog.idempotency_key`` is VARCHAR(191); longer keys are hashed to fit.
MAX_IDEMPOTENCY_KEY_CHARS = 191

#: How recent a duplicate has to be for us to call the replay "recent" in the
#: response. Deduplication itself never expires - see :func:`_replay_original`.
DUPLICATE_REPLAY_WINDOW = timedelta(hours=24)

#: One message for every authentication failure. Never says which part failed.
UNKNOWN_TOKEN_MESSAGE = (
    "Unknown webhook URL. Check the URL in your TradingView alert against the one "
    "on your dashboard - it changes if you rotate your webhook token."
)

_IDEMPOTENCY_HEADERS = (
    "idempotency-key",
    "x-idempotency-key",
    "x-request-id",
    "x-alert-id",
    "x-signal-id",
)
_IDEMPOTENCY_FIELDS = (
    "idempotency_key",
    "idempotencykey",
    "alert_id",
    "alertid",
    "signal_id",
    "signalid",
    "event_id",
    "eventid",
    "uuid",
)

#: Compared against when no token row was found, so the lookup miss and the
#: lookup hit run the same comparison work.
_DUMMY_TOKEN = "x" * 43

#: How a replayed outcome maps back onto an HTTP status.
_STATUS_TO_HTTP: dict[str, int] = {
    str(SignalStatus.EXECUTED): 200,
    str(SignalStatus.REJECTED): 400,
    str(SignalStatus.DISABLED): 409,
    str(SignalStatus.BLOCKED): 409,
    str(SignalStatus.DUPLICATE): 409,
    str(SignalStatus.RECEIVED): 409,
    str(SignalStatus.FAILED): 502,
}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _json(status_code: int, body: dict) -> JSONResponse:
    """Every response from this router goes through here.

    ``detail`` is duplicated from ``message`` because that is the key humans and
    HTTP clients look at first when something went wrong.
    """
    if status_code >= 400 and "detail" not in body:
        body = {**body, "detail": body.get("message", "")}
    return JSONResponse(status_code=status_code, content=body)


def _as_aware(moment: Optional[datetime]) -> Optional[datetime]:
    """Force a timestamp read back from the database into an aware UTC value.

    SQLite has no timezone type, so a ``DateTime(timezone=True)`` column hands
    back a NAIVE datetime even though an aware one was written. Subtracting that
    from :func:`utcnow` raises ``TypeError: can't subtract offset-naive and
    offset-aware datetimes`` - which, on the duplicate-replay path, would turn a
    correctly-deduplicated alert into a 500. Everything stored here is UTC, so
    reattaching UTC is safe.
    """
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


#: Networks a reverse proxy of ours could legitimately connect from. Only a peer
#: inside one of these is allowed to tell us who the real client was.
_TRUSTED_PROXY_NETS = tuple(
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


def _valid_ip(value: Optional[str]) -> Optional[str]:
    """Return ``value`` only if it really parses as an IP address.

    This is the gate that keeps attacker-controlled bytes out of the audit trail
    and the log stream: ``source_ip`` is written to ``SignalLog.source_ip`` and
    interpolated into log lines, so a header containing CR/LF (or HTML, or 64
    bytes of anything) must never reach either.
    """
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def _is_trusted_peer(value: Optional[str]) -> bool:
    """True when the TCP peer is loopback/RFC1918, i.e. our own reverse proxy."""
    address = _valid_ip(value)
    if address is None:
        return False
    parsed = ipaddress.ip_address(address)
    return any(parsed in net for net in _TRUSTED_PROXY_NETS)


def _client_ip(request: Request) -> str:
    """Source IP for the audit trail, honouring a reverse proxy we control.

    ``X-Forwarded-For`` and ``X-Real-IP`` are consulted ONLY when the TCP peer is
    loopback or RFC1918 - that is, when our own Caddy is in front of us. Anyone
    talking to this app directly can set those headers to whatever they like, so
    trusting them unconditionally would let a caller forge the ``source_ip`` on
    their own ``SignalLog`` rows and inject arbitrary text into the logs.

    When the headers are trusted we take the RIGHT-most entry, because that is
    the one our own proxy appended; entries to the left of it were supplied by
    the client and are not evidence of anything.

    Every candidate must parse as a real IP address or it is discarded.
    """
    peer = request.client.host if request.client else ""

    if _is_trusted_peer(peer):
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            candidate = _valid_ip(forwarded.split(",")[-1])
            if candidate:
                return candidate
        candidate = _valid_ip(request.headers.get("x-real-ip"))
        if candidate:
            return candidate

    # Not behind a trusted proxy (or the proxy sent nothing usable): the only
    # trustworthy value is the peer we are actually talking to. It comes from the
    # ASGI server rather than the request bytes, but it is still scrubbed of
    # anything that could break a log line (a unix-socket peer, say).
    address = _valid_ip(peer)
    if address:
        return address
    scrubbed = "".join(ch for ch in (peer or "") if ch.isalnum() or ch in ".:-_[]")
    return scrubbed[:64] or "unknown"


def _decode_body(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _parse_body(text: str) -> tuple[Optional[dict], Optional[str]]:
    """Turn an alert body into a dict.

    Accepts a JSON object, and also a bare word such as ``BUY`` because
    TradingView's alert box defaults to plain text and plenty of strategies send
    exactly that.
    """
    stripped = text.strip()
    if not stripped:
        return None, "The alert body was empty. Send JSON such as {\"signal\": \"BUY\"}."

    try:
        parsed = json.loads(stripped)
    except ValueError:
        if len(stripped) <= 64 and "\n" not in stripped:
            return {"signal": stripped}, None
        return None, (
            "The alert body is not valid JSON. Paste a JSON object into the TradingView "
            "alert message box, for example {\"signal\": \"BUY\", \"symbol\": \"BTCUSD\", "
            "\"size\": 1}."
        )

    if isinstance(parsed, Mapping):
        return dict(parsed), None
    if isinstance(parsed, str) and parsed.strip():
        return {"signal": parsed.strip()}, None
    return None, (
        "The alert body must be a JSON object, for example "
        "{\"signal\": \"BUY\", \"symbol\": \"BTCUSD\", \"size\": 1}."
    )


def extract_idempotency_key(
    payload: Optional[Mapping[str, Any]], header_value: Optional[str]
) -> Optional[str]:
    """Find the caller's idempotency key in the body or the headers.

    Keys longer than the column are replaced by their SHA-256 digest rather than
    truncated: truncation could make two genuinely different alerts collide and
    silently drop the second trade.
    """
    candidate: Optional[str] = None

    if isinstance(payload, Mapping):
        lowered = {
            key.strip().lower().replace("-", "_"): value
            for key, value in payload.items()
            if isinstance(key, str)
        }
        for field in _IDEMPOTENCY_FIELDS:
            value = lowered.get(field)
            if value is not None and str(value).strip():
                candidate = str(value).strip()
                break

    if candidate is None and header_value and header_value.strip():
        candidate = header_value.strip()

    if candidate is None:
        return None
    if len(candidate) > MAX_IDEMPOTENCY_KEY_CHARS:
        return "sha256:" + hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    return candidate


def _header_idempotency_key(request: Request) -> Optional[str]:
    for name in _IDEMPOTENCY_HEADERS:
        value = request.headers.get(name)
        if value and value.strip():
            return value.strip()
    return None


# ---------------------------------------------------------------------------
# token resolution
# ---------------------------------------------------------------------------


def resolve_webhook_token(db: Session, raw_token: str) -> Optional[WebhookToken]:
    """Resolve a URL token to its active :class:`WebhookToken`, or ``None``.

    The indexed equality lookup finds the candidate row; the constant-time
    comparison is what the caller's timing can observe, and it runs whether or
    not a row was found. Every rejection path returns ``None`` - the caller must
    not distinguish them in its response.
    """
    if not raw_token or len(raw_token) > 128:
        return None

    row = db.scalar(select(WebhookToken).where(WebhookToken.token == raw_token).limit(1))
    reference = row.token if row is not None else _DUMMY_TOKEN
    matched = constant_time_compare(reference, raw_token)

    if row is None or not matched or not row.is_active:
        return None
    return row


# ---------------------------------------------------------------------------
# idempotent replay
# ---------------------------------------------------------------------------


def _order_summaries(signal_log: SignalLog) -> list[dict]:
    return [
        {
            "side": order.side,
            "size": order.size,
            "order_type": order.order_type,
            "price": order.price,
            "status": str(order.status),
            "exchange_order_id": order.exchange_order_id,
            "order_log_id": order.id,
        }
        for order in signal_log.orders
    ]


def _replay_original(db: Session, user: User, key: str) -> JSONResponse:
    """Answer a duplicate delivery with the ORIGINAL outcome, placing no order.

    Deduplication has no expiry on purpose: the unique constraint is permanent,
    so an alert id that comes back a week later still cannot trade twice. The
    ``recent`` flag only tells the caller whether the original is fresh enough
    (:data:`DUPLICATE_REPLAY_WINDOW`) to be the retry of a live alert rather than
    an accidental key reuse.
    """
    original = db.scalar(
        select(SignalLog)
        .where(SignalLog.user_id == user.id, SignalLog.idempotency_key == key)
        .order_by(SignalLog.id.asc())
        .limit(1)
    )

    if original is None:
        # The unique constraint fired for something other than this key.
        logger.error("user=%s duplicate insert with no original row for key %r", user.id, key)
        return _json(
            409,
            {
                "status": str(SignalStatus.DUPLICATE),
                "duplicate": True,
                "message": "This alert could not be recorded and was not executed. Retry it.",
            },
        )

    status = str(original.status)
    http_status = _STATUS_TO_HTTP.get(status, 409)
    received_at = _as_aware(original.received_at)
    age = utcnow() - received_at if received_at else None

    if status == str(SignalStatus.RECEIVED):
        # The first delivery is still executing right now. Do not race it.
        message = (
            "This alert is already being processed by an earlier delivery with the same "
            "idempotency key. No second order was placed."
        )
    elif http_status == 200:
        message = (
            "Already handled: this idempotency key was executed earlier, so no second order "
            "was placed."
        )
    else:
        message = (
            f"Already handled: this idempotency key was seen before and the original outcome "
            f"was '{status}'. No second order was placed."
        )
        if original.error:
            message += f" Original reason: {original.error}"

    logger.info(
        "user=%s duplicate alert key=%r replaying original signal_log=%s status=%s",
        user.id, key, original.id, status,
    )

    return _json(
        http_status,
        {
            "status": status,
            "duplicate": True,
            "recent": bool(age is not None and age <= DUPLICATE_REPLAY_WINDOW),
            "message": message,
            "signal": original.signal,
            "symbol": original.symbol,
            "signal_log_id": original.id,
            "original_received_at": received_at.isoformat() if received_at else None,
            "orders": _order_summaries(original),
        },
    )


# ---------------------------------------------------------------------------
# the handler
# ---------------------------------------------------------------------------


def _finalize(db: Session, signal_log: SignalLog, result: ExecutionResult) -> None:
    """Write the verdict back onto the audit row. Must never raise."""
    try:
        row = db.get(SignalLog, signal_log.id)
        if row is None:  # pragma: no cover - defensive
            return
        row.status = result.status
        row.error = None if result.ok else result.message
        db.commit()
    except Exception:  # pragma: no cover - defensive
        logger.exception("Could not record the outcome for signal_log %s", signal_log.id)
        db.rollback()


def _response_for(result: ExecutionResult, signal_log: SignalLog) -> JSONResponse:
    body = result.to_dict()
    body["duplicate"] = False
    body["signal_log_id"] = signal_log.id
    return _json(result.http_status, body)


def handle_webhook(
    db: Session,
    token: str,
    raw_body: bytes,
    source_ip: str,
    header_key: Optional[str] = None,
) -> JSONResponse:
    """Synchronous body of ``POST /hook/{token}``.

    Split out from the route so the whole path can be driven directly from tests
    and so the blocking work can run in a worker thread.
    """
    token_row = resolve_webhook_token(db, token)
    if token_row is None:
        logger.warning("Webhook rejected from %s: unknown or inactive token", source_ip)
        return _json(404, {"status": str(SignalStatus.REJECTED), "message": UNKNOWN_TOKEN_MESSAGE})

    user = token_row.user
    if user is None or not user.is_active:
        # Same 404, same body: a deactivated account must not be distinguishable.
        logger.warning("Webhook rejected from %s: account inactive", source_ip)
        return _json(404, {"status": str(SignalStatus.REJECTED), "message": UNKNOWN_TOKEN_MESSAGE})

    # The token was used, whatever happens next.
    touch_webhook_token(db, token_row)
    db.commit()

    body_text = _decode_body(raw_body)
    payload, parse_error = _parse_body(body_text)
    alert = parse_alert_payload(payload) if payload is not None else AlertPayload()
    idempotency_key = extract_idempotency_key(payload, header_key)

    # 1. AUDIT FIRST. This insert is also the idempotency gate.
    signal_log = SignalLog(
        user_id=user.id,
        received_at=utcnow(),
        source_ip=source_ip,
        raw_payload=body_text,
        signal=alert.signal or alert.raw_signal,
        symbol=alert.symbol,
        idempotency_key=idempotency_key,
        status=SignalStatus.RECEIVED,
    )
    db.add(signal_log)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if idempotency_key is None:  # pragma: no cover - defensive
            logger.exception("user=%s could not record an alert", user.id)
            return _json(
                500,
                {
                    "status": str(SignalStatus.FAILED),
                    "message": "The alert could not be recorded, so it was not executed.",
                },
            )
        return _replay_original(db, user, idempotency_key)

    logger.info(
        "user=%s alert accepted signal_log=%s signal=%r idempotency=%r from %s",
        user.id, signal_log.id, signal_log.signal, idempotency_key, source_ip,
    )

    # 2. Reject bad payloads - but only now that they are on the record.
    if parse_error is not None:
        result = ExecutionResult(SignalStatus.REJECTED, 400, parse_error)
        _finalize(db, signal_log, result)
        return _response_for(result, signal_log)

    if alert.errors:
        result = ExecutionResult(
            SignalStatus.REJECTED, 400,
            "The alert could not be used: " + " ".join(alert.errors),
            signal=alert.raw_signal, symbol=alert.symbol,
        )
        _finalize(db, signal_log, result)
        return _response_for(result, signal_log)

    if alert.signal is None:
        result = ExecutionResult(
            SignalStatus.REJECTED, 400, unknown_signal_message(alert.raw_signal),
            signal=alert.raw_signal, symbol=alert.symbol,
        )
        _finalize(db, signal_log, result)
        return _response_for(result, signal_log)

    # 3. Trade.
    try:
        result = execute_signal(db, user, signal_log, alert)
    except Exception:
        logger.exception("user=%s execution crashed for signal_log %s", user.id, signal_log.id)
        db.rollback()
        result = ExecutionResult(
            SignalStatus.FAILED, 500,
            "This platform hit an internal error while handling the alert. Nothing was "
            "assumed about your position - check your open orders and positions on Delta "
            "before re-sending.",
            signal=alert.signal, symbol=alert.symbol,
        )

    _finalize(db, signal_log, result)
    return _response_for(result, signal_log)


@router.post("/hook/{token}", summary="TradingView alert endpoint")
async def receive_webhook(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Receive one TradingView alert and execute it for the token's owner."""
    raw_body = await request.body()
    source_ip = _client_ip(request)

    if len(raw_body) > MAX_BODY_BYTES:
        logger.warning("Webhook body of %d bytes rejected from %s", len(raw_body), source_ip)
        return _json(
            413,
            {
                "status": str(SignalStatus.REJECTED),
                "message": (
                    f"Alert body too large ({len(raw_body)} bytes). TradingView alerts are "
                    f"small JSON objects; the limit here is {MAX_BODY_BYTES} bytes."
                ),
            },
        )

    header_key = _header_idempotency_key(request)

    # Everything below blocks (database + exchange), so keep it off the event
    # loop or one slow customer stalls every other customer's alerts.
    return await run_in_threadpool(handle_webhook, db, token, raw_body, source_ip, header_key)


@router.get("/hook/{token}", include_in_schema=False)
async def webhook_wrong_method(token: str) -> JSONResponse:
    """Answer browser visits helpfully without confirming the token exists.

    Deliberately does no lookup at all, so it reveals nothing.
    """
    return _json(
        405,
        {
            "status": str(SignalStatus.REJECTED),
            "message": (
                "This webhook accepts POST only. Paste this URL into a TradingView alert's "
                "webhook field - opening it in a browser sends a GET and will always land "
                "here."
            ),
        },
    )
