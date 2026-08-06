"""Per-user signal execution: the only code in this app that moves money.

This module turns one parsed TradingView alert into zero or more real orders on
ONE customer's Delta Exchange account, and returns an honest verdict about what
happened. :mod:`webapp.hooks` owns HTTP, tokens and the ``SignalLog`` row;
everything below owns the trading decision.

Guarantees this module is built to keep
--------------------------------------
1. **The kill switch wins.** ``TradingSettings.trading_enabled`` is checked
   before anything reaches the network. When it is off, not a single HTTP
   request is made.
2. **No in-memory position state.** EXIT and REV read the ACTUAL position from
   ``GET /v2/positions/margined`` every time. This process restarts constantly
   in production; anything it remembered would be a lie.
3. **Fail closed.** If the position cannot be read, no order is sent. We refuse
   rather than guess, because guessing wrong here doubles a customer's exposure
   or sells a position they do not own.
4. **Never fake success.** A non-2xx ``http_status`` is returned whenever the
   trade did not happen, including the subtle case where Delta answers HTTP 200
   and then immediately cancels an unfilled order.
5. **The secret never leaves.** The decrypted API secret exists only inside the
   :class:`DeltaExchangeAPI` instance that ``deps.build_delta_client`` returns.
   It is never logged, never stored, never rendered, never returned.

Why the response-recording plumbing exists
------------------------------------------
The root ``DeltaExchangeAPI._make_request`` logs the error and returns ``None``
for every non-2xx response, so the caller cannot tell "your key is on the wrong
host" from "the network is down". This app must name those failures for the
user, so :func:`_invoke` temporarily attaches a ``requests`` response hook to the
client's session and reads the real status code and body afterwards. That keeps
the request signing in exactly one place - the root module - which is where it
belongs.

Signal vocabulary
-----------------
``BUY`` ``SELL`` ``EXIT`` ``REV BUY`` ``REV SELL`` (plus common spellings). This
platform is execution infrastructure: it never invents a signal, it only carries
out the one the customer's own strategy sent.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

from sqlalchemy.orm import Session

from .deps import build_delta_client, get_active_credential, get_or_create_trading_settings
from .models import (
    MAX_RAW_PAYLOAD_CHARS,
    ApiCredential,
    OrderLog,
    OrderStatus,
    SignalLog,
    SignalStatus,
    TradingSettings,
    User,
    utcnow,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AlertPayload",
    "ExecutionResult",
    "parse_alert_payload",
    "normalize_signal",
    "execute_signal",
    "unknown_signal_message",
    "SIGNAL_BUY",
    "SIGNAL_SELL",
    "SIGNAL_EXIT",
    "SIGNAL_REV_BUY",
    "SIGNAL_REV_SELL",
    "KNOWN_SIGNALS",
    "POSITIONS_PATH",
]

#: The authenticated read that tells us the truth about an open position.
POSITIONS_PATH = "/v2/positions/margined"

SIGNAL_BUY = "BUY"
SIGNAL_SELL = "SELL"
SIGNAL_EXIT = "EXIT"
SIGNAL_REV_BUY = "REV BUY"
SIGNAL_REV_SELL = "REV SELL"

KNOWN_SIGNALS: tuple[str, ...] = (
    SIGNAL_BUY,
    SIGNAL_SELL,
    SIGNAL_EXIT,
    SIGNAL_REV_BUY,
    SIGNAL_REV_SELL,
)

# Accepted spellings. Matching is EXACT against the normalized string - never a
# prefix match, because "REV BUY" must never be mistaken for "BUY".
_SIGNAL_ALIASES: dict[str, str] = {
    "BUY": SIGNAL_BUY,
    "LONG": SIGNAL_BUY,
    "GO LONG": SIGNAL_BUY,
    "OPEN LONG": SIGNAL_BUY,
    "ENTER LONG": SIGNAL_BUY,
    "SELL": SIGNAL_SELL,
    "SHORT": SIGNAL_SELL,
    "GO SHORT": SIGNAL_SELL,
    "OPEN SHORT": SIGNAL_SELL,
    "ENTER SHORT": SIGNAL_SELL,
    "EXIT": SIGNAL_EXIT,
    "CLOSE": SIGNAL_EXIT,
    "FLAT": SIGNAL_EXIT,
    "EXIT ALL": SIGNAL_EXIT,
    "CLOSE ALL": SIGNAL_EXIT,
    "EXIT POSITION": SIGNAL_EXIT,
    "CLOSE POSITION": SIGNAL_EXIT,
    "REV BUY": SIGNAL_REV_BUY,
    "REVBUY": SIGNAL_REV_BUY,
    "REVERSE BUY": SIGNAL_REV_BUY,
    "REV LONG": SIGNAL_REV_BUY,
    "REVERSE LONG": SIGNAL_REV_BUY,
    "REVERSE TO LONG": SIGNAL_REV_BUY,
    "REV SELL": SIGNAL_REV_SELL,
    "REVSELL": SIGNAL_REV_SELL,
    "REVERSE SELL": SIGNAL_REV_SELL,
    "REV SHORT": SIGNAL_REV_SELL,
    "REVERSE SHORT": SIGNAL_REV_SELL,
    "REVERSE TO SHORT": SIGNAL_REV_SELL,
}

_SIGNAL_KEYS = ("signal", "action", "side", "order_action", "command")
_SYMBOL_KEYS = ("symbol", "ticker", "pair", "instrument")
_ORDER_TYPE_KEYS = ("order_type", "ordertype", "type")
_SIZE_KEYS = ("size", "qty", "quantity", "contracts", "position_size", "amount")
_PRICE_KEYS = ("price", "limit_price", "limitprice")

#: Delta order states that mean "this order will never fill".
_DEAD_ORDER_STATES = {"cancelled", "canceled", "rejected", "expired"}

#: Error codes that say the CREDENTIAL is the problem, not the order. These get
#: written to ``ApiCredential.last_error`` so the dashboard can show them.
_CREDENTIAL_ERROR_CODES = {
    "invalid_api_key",
    "ip_not_whitelisted_for_api_key",
    "expired_signature",
    "unauthorized",
    "invalid_api_key_signature",
    "UnauthorizedApiAccess",
}

# HTTP status vocabulary used throughout this module.
_HTTP_OK = 200
_HTTP_BAD_REQUEST = 400          # the alert itself is wrong
_HTTP_CONFLICT = 409             # account state forbids the trade
_HTTP_SERVER_ERROR = 500         # our bug
_HTTP_BAD_GATEWAY = 502          # Delta refused us or is unreachable


# ---------------------------------------------------------------------------
# parsing the alert
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AlertPayload:
    """One inbound TradingView alert, normalized but not yet validated.

    ``signal`` is ``None`` when the wording was not recognised; ``raw_signal``
    keeps what the user actually sent so the error message can quote it back.
    Every other field is ``None`` when the alert omitted it, which means "use my
    saved :class:`TradingSettings`".
    """

    signal: Optional[str] = None
    raw_signal: Optional[str] = None
    symbol: Optional[str] = None
    order_type: Optional[str] = None
    size: Optional[int] = None
    price: Optional[float] = None
    idempotency_key: Optional[str] = None
    errors: tuple[str, ...] = ()

    @property
    def is_valid(self) -> bool:
        return self.signal is not None and not self.errors


def normalize_signal(raw: Any) -> Optional[str]:
    """Map any accepted spelling onto the canonical signal, or ``None``.

    Case, surrounding whitespace, hyphens and underscores are all irrelevant:
    ``" rev_buy "`` and ``"Reverse Buy"`` both become ``"REV BUY"``.
    """
    if raw is None:
        return None
    text = str(raw).strip().upper().replace("-", " ").replace("_", " ")
    text = " ".join(text.split())
    if not text:
        return None
    return _SIGNAL_ALIASES.get(text)


def _lower_keys(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Case/format-insensitive view of the alert body's top-level keys."""
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(key, str):
            out.setdefault(key.strip().lower().replace("-", "_"), value)
    return out


def _first(data: Mapping[str, Any], keys: Sequence[str]) -> Any:
    """First present, non-empty value among ``keys``."""
    for key in keys:
        if key not in data:
            continue
        value = data[key]
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _coerce_size(raw: Any) -> tuple[Optional[int], Optional[str]]:
    """Parse an order size into a positive whole number of contracts."""
    if raw is None:
        return None, None
    if isinstance(raw, bool):  # bool is an int subclass; never a size
        return None, f"size {raw!r} is not a number."
    try:
        number = float(str(raw).strip())
    except (TypeError, ValueError):
        return None, f"size {raw!r} is not a number."
    if number != int(number):
        return None, (
            f"size {raw!r} is fractional. Delta trades whole contracts, so the "
            f"size must be a positive integer."
        )
    size = int(number)
    if size <= 0:
        return None, f"size {size} must be a positive whole number of contracts."
    return size, None


def _coerce_price(raw: Any) -> tuple[Optional[float], Optional[str]]:
    if raw is None:
        return None, None
    try:
        price = float(str(raw).strip())
    except (TypeError, ValueError):
        return None, f"price {raw!r} is not a number."
    if price <= 0:
        return None, f"price {price} must be greater than zero."
    return price, None


def _coerce_order_type(raw: Any) -> tuple[Optional[str], Optional[str]]:
    if raw is None:
        return None, None
    token = str(raw).strip().upper().replace("-", "_")
    mapping = {
        "MARKET": "MARKET",
        "MARKET_ORDER": "MARKET",
        "LIMIT": "LIMIT",
        "LIMIT_ORDER": "LIMIT",
    }
    resolved = mapping.get(token)
    if resolved is None:
        return None, f"order_type {raw!r} is not supported. Use MARKET or LIMIT."
    return resolved, None


def parse_alert_payload(payload: Mapping[str, Any]) -> AlertPayload:
    """Normalize a decoded alert body into an :class:`AlertPayload`.

    Never raises: malformed fields are collected into ``errors`` so the caller
    can log the alert first and reject it with a message the user can act on.
    """
    if not isinstance(payload, Mapping):
        return AlertPayload(errors=("The alert body must be a JSON object.",))

    data = _lower_keys(payload)
    errors: list[str] = []

    raw_signal = _first(data, _SIGNAL_KEYS)
    signal = normalize_signal(raw_signal)

    raw_symbol = _first(data, _SYMBOL_KEYS)
    symbol = str(raw_symbol).strip().upper() if raw_symbol is not None else None

    order_type, order_type_error = _coerce_order_type(_first(data, _ORDER_TYPE_KEYS))
    if order_type_error:
        errors.append(order_type_error)

    size, size_error = _coerce_size(_first(data, _SIZE_KEYS))
    if size_error:
        errors.append(size_error)

    price, price_error = _coerce_price(_first(data, _PRICE_KEYS))
    if price_error:
        errors.append(price_error)

    return AlertPayload(
        signal=signal,
        raw_signal=None if raw_signal is None else str(raw_signal).strip(),
        symbol=symbol,
        order_type=order_type,
        size=size,
        price=price,
        errors=tuple(errors),
    )


# ---------------------------------------------------------------------------
# the verdict
# ---------------------------------------------------------------------------


@dataclass
class ExecutionResult:
    """What the platform did with one alert, and why.

    ``http_status`` is authoritative: anything outside 2xx means no trade
    happened (or only part of one did), and :mod:`webapp.hooks` returns it
    verbatim so the failure appears in the customer's TradingView alert log.
    """

    status: SignalStatus
    http_status: int
    message: str
    signal: Optional[str] = None
    symbol: Optional[str] = None
    orders: list[dict] = field(default_factory=list)
    detail: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.http_status < 300

    def to_dict(self) -> dict:
        body = {
            "status": str(self.status),
            "message": self.message,
            "signal": self.signal,
            "symbol": self.symbol,
            "orders": self.orders,
        }
        if self.detail:
            body["detail"] = self.detail
        if not self.ok:
            # FastAPI clients and humans both look for "detail" on an error;
            # make sure the plain-language reason is impossible to miss.
            body["error"] = self.message
        return body


# ---------------------------------------------------------------------------
# talking to Delta without losing the error
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Outcome:
    """A single call to Delta, with the real HTTP response preserved."""

    ok: bool
    payload: Any
    http_status: Optional[int]
    body_text: str
    error_code: Optional[str]
    client_ip: Optional[str]

    @property
    def is_credential_problem(self) -> bool:
        return bool(self.error_code) and self.error_code in _CREDENTIAL_ERROR_CODES


class _ResponseRecorder:
    """``requests`` response hook that remembers the last response seen."""

    __slots__ = ("last",)

    def __init__(self) -> None:
        self.last = None

    def __call__(self, response, *args, **kwargs):
        self.last = response
        return response


@contextmanager
def _record_responses(api) -> Iterator[_ResponseRecorder]:
    """Temporarily capture the raw responses ``api`` receives.

    The root client returns ``None`` for every non-2xx answer, which throws away
    the very information the customer needs (which error code, and which IP to
    whitelist). A response hook recovers it without touching request signing.
    """
    recorder = _ResponseRecorder()
    session = getattr(api, "session", None)
    hooks = getattr(session, "hooks", None) if session is not None else None
    bucket: Optional[list] = None
    if isinstance(hooks, dict):
        existing = hooks.get("response")
        if isinstance(existing, list):
            bucket = existing
        else:
            bucket = [] if existing is None else [existing]
            hooks["response"] = bucket
        bucket.append(recorder)
    try:
        yield recorder
    finally:
        if bucket is not None:
            try:
                bucket.remove(recorder)
            except ValueError:  # pragma: no cover - defensive
                pass


def _extract_error(obj: Any) -> tuple[Optional[str], Optional[str]]:
    """Pull Delta's error code and (for IP problems) the client_ip out of a body."""
    if not isinstance(obj, Mapping):
        return None, None

    error = obj.get("error")
    code: Optional[str] = None
    context: Any = None

    if isinstance(error, str) and error.strip():
        code = error.strip()
    elif isinstance(error, Mapping):
        raw_code = error.get("code") or error.get("message") or error.get("name")
        code = str(raw_code).strip() if raw_code else None
        context = error.get("context")

    if code is None:
        raw_code = obj.get("code") or obj.get("error_code")
        code = str(raw_code).strip() if raw_code else None
    if context is None:
        context = obj.get("context")

    client_ip = None
    if isinstance(context, Mapping):
        raw_ip = context.get("client_ip") or context.get("ip")
        client_ip = str(raw_ip).strip() if raw_ip else None

    return code, client_ip


def _invoke(api, func: Callable, *args, **kwargs) -> _Outcome:
    """Call one root-client method and report what really happened."""
    with _record_responses(api) as recorder:
        try:
            payload = func(*args, **kwargs)
        except Exception as exc:  # the root client normally swallows these
            logger.warning("Delta call %s raised %s", getattr(func, "__name__", func), exc)
            payload = None

    response = recorder.last
    http_status = getattr(response, "status_code", None)

    body_text = ""
    body_json: Any = None
    if response is not None:
        try:
            body_text = (response.text or "")[:MAX_RAW_PAYLOAD_CHARS]
        except Exception:  # pragma: no cover - defensive
            body_text = ""
        try:
            body_json = response.json()
        except Exception:
            body_json = None

    source = body_json if body_json is not None else payload
    error_code, client_ip = _extract_error(source)

    ok = payload is not None
    if isinstance(payload, Mapping) and payload.get("success") is False:
        ok = False  # Delta can answer HTTP 200 with success:false
    if http_status is not None and not (200 <= http_status < 300):
        ok = False

    return _Outcome(
        ok=ok,
        payload=payload,
        http_status=http_status,
        body_text=body_text,
        error_code=error_code,
        client_ip=client_ip,
    )


def _failure_message(action: str, outcome: _Outcome, base_url: str) -> str:
    """Explain a Delta failure in words the customer can act on.

    The three failure modes below are the ones every new Delta integration hits,
    so each one names itself and says exactly what to change.
    """
    code = outcome.error_code

    if code == "ip_not_whitelisted_for_api_key":
        ip = outcome.client_ip or "this server's public IP address"
        return (
            f"{action} failed: Delta refused the API key because this server's IP address "
            f"is not whitelisted (ip_not_whitelisted_for_api_key). Add {ip} to this API "
            f"key's IP whitelist in your Delta account, save, then send the alert again."
        )
    if code == "invalid_api_key":
        return (
            f"{action} failed: Delta refused the API key (invalid_api_key). Delta keys are "
            f"host-specific, and this credential is saved against {base_url}. Check that "
            f"the key was created on that exact host - a testnet key never works on the "
            f"live host, and a live key never works on testnet."
        )
    if code == "expired_signature":
        return (
            f"{action} failed: Delta rejected the request signature as expired "
            f"(expired_signature). This server's clock has drifted out of sync with Delta. "
            f"The operator needs to resynchronise it (NTP) - there is nothing to change in "
            f"your account."
        )
    if code == "insufficient_margin":
        return (
            f"{action} failed: Delta reported insufficient_margin. Your Delta wallet does "
            f"not have enough free margin for this order size."
        )
    if code:
        return f"{action} failed: Delta returned '{code}'."
    if outcome.http_status is not None:
        return f"{action} failed: Delta responded with HTTP {outcome.http_status}."
    return (
        f"{action} failed: no response from Delta at {base_url}. The host is unreachable, "
        f"timed out, or the request never left this server."
    )


def _raw_text(outcome: _Outcome) -> str:
    """The audit-trail body for an ``OrderLog``. Contains no credentials."""
    if outcome.body_text:
        return outcome.body_text
    if outcome.payload is not None:
        try:
            return json.dumps(outcome.payload, default=str)[:MAX_RAW_PAYLOAD_CHARS]
        except Exception:  # pragma: no cover - defensive
            return str(outcome.payload)[:MAX_RAW_PAYLOAD_CHARS]
    return json.dumps(
        {"error": "no response from Delta", "http_status": outcome.http_status}
    )


# ---------------------------------------------------------------------------
# reading the truth from the exchange
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Position:
    """The exchange's own view of one product's position.

    ``size`` is SIGNED: positive is long, negative is short, zero is flat.
    """

    size: int
    entry_price: Optional[float] = None

    @property
    def is_long(self) -> bool:
        return self.size > 0

    @property
    def is_short(self) -> bool:
        return self.size < 0

    @property
    def is_flat(self) -> bool:
        return self.size == 0

    @property
    def side_word(self) -> str:
        if self.size > 0:
            return "LONG"
        if self.size < 0:
            return "SHORT"
        return "FLAT"


def _as_int(raw: Any) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return None


def _as_float(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _read_position(api, product_id: int, symbol: str) -> tuple[Optional[_Position], _Outcome]:
    """Read the live position for ``product_id`` from Delta.

    Returns ``(None, outcome)`` when the read failed. A failed read is NOT a
    flat position - callers must refuse to trade rather than assume.
    """
    outcome = _invoke(api, api._make_request, "GET", POSITIONS_PATH)
    if not outcome.ok:
        return None, outcome

    payload = outcome.payload
    rows: Any = payload
    if isinstance(payload, Mapping):
        rows = payload.get("result", [])
    if isinstance(rows, Mapping):
        rows = [rows]
    if rows is None:
        rows = []
    if not isinstance(rows, (list, tuple)):
        logger.warning("Unexpected positions payload shape: %s", type(rows).__name__)
        return _Position(0), outcome

    wanted_symbol = (symbol or "").strip().upper()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        row_product_id = _as_int(row.get("product_id"))
        row_symbol = str(
            row.get("product_symbol") or row.get("symbol") or ""
        ).strip().upper()

        matches = False
        if row_product_id is not None and row_product_id == product_id:
            matches = True
        elif row_product_id is None and wanted_symbol and row_symbol == wanted_symbol:
            matches = True
        if not matches:
            continue

        size = _as_int(row.get("size"))
        if size is None:
            logger.warning("Position row for %s has an unreadable size: %r", symbol, row.get("size"))
            continue
        return _Position(size, _as_float(row.get("entry_price"))), outcome

    # No row for this product means genuinely flat - Delta omits closed positions.
    return _Position(0), outcome


def _order_rejection_reason(payload: Any) -> Optional[str]:
    """Detect an order that Delta accepted and then killed, e.g. no liquidity."""
    if not isinstance(payload, Mapping):
        return None
    result = payload.get("result")
    if not isinstance(result, Mapping):
        return None
    state = str(result.get("state") or "").strip().lower()
    if state not in _DEAD_ORDER_STATES:
        return None
    unfilled = _as_int(result.get("unfilled_size"))
    size = _as_int(result.get("size"))
    if unfilled == 0:
        return None  # cancelled after filling completely - that is a fill
    filled = None
    if unfilled is not None and size is not None:
        filled = size - unfilled
    if filled:
        return (
            f"Delta only filled {filled} of {size} contracts and then set the order to "
            f"'{state}'."
        )
    return (
        f"Delta accepted the order and immediately set it to '{state}' without filling it. "
        f"That usually means there was no liquidity at that price, or not enough free "
        f"margin in your Delta wallet."
    )


def _exchange_order_id(payload: Any) -> Optional[str]:
    if not isinstance(payload, Mapping):
        return None
    result = payload.get("result")
    if isinstance(result, Mapping):
        for key in ("id", "order_id", "client_order_id"):
            value = result.get(key)
            if value not in (None, ""):
                return str(value)
    value = payload.get("id")
    return str(value) if value not in (None, "") else None


# ---------------------------------------------------------------------------
# placing one order
# ---------------------------------------------------------------------------


@dataclass
class _Leg:
    """One attempted order plus its persisted audit row."""

    ok: bool
    purpose: str
    side: str
    size: int
    order_log: OrderLog
    outcome: _Outcome
    message: str

    def summary(self) -> dict:
        return {
            "purpose": self.purpose,
            "side": self.side,
            "size": self.size,
            "order_type": self.order_log.order_type,
            "price": self.order_log.price,
            "status": str(self.order_log.status),
            "exchange_order_id": self.order_log.exchange_order_id,
            "order_log_id": self.order_log.id,
        }


def _place_order(
    db: Session,
    user: User,
    signal_log: SignalLog,
    credential: ApiCredential,
    api,
    *,
    product_id: int,
    side: str,
    size: int,
    order_type: str,
    price: Optional[float],
    purpose: str,
) -> _Leg:
    """Send one order, persist an :class:`OrderLog` for it, and report honestly.

    The ``OrderLog`` is committed before this returns, so a crash between the
    two legs of a reversal still leaves a complete audit trail.
    """
    limit_price = price if order_type == "LIMIT" else None

    logger.info(
        "user=%s %s %s %s %s (product_id=%s) purpose=%s",
        user.id, side, size, order_type, signal_log.symbol, product_id, purpose,
    )

    outcome = _invoke(
        api,
        api.place_order,
        product_id=product_id,
        side=side,
        size=size,
        price=limit_price,
        order_type=order_type,
    )

    rejection = _order_rejection_reason(outcome.payload) if outcome.ok else None
    succeeded = outcome.ok and rejection is None

    if succeeded:
        message = f"{side} {size} {order_type}"
    elif rejection is not None:
        message = f"{side} {size} {order_type} was not filled: {rejection}"
    else:
        message = _failure_message(
            f"{side} {size} {order_type}", outcome, credential.base_url
        )

    order_log = OrderLog(
        user_id=user.id,
        signal_log_id=signal_log.id,
        exchange_order_id=_exchange_order_id(outcome.payload),
        side=side,
        order_type=order_type,
        size=size,
        price=limit_price,
        status=OrderStatus.PLACED if succeeded else OrderStatus.FAILED,
        raw_response=_raw_text(outcome),
    )
    db.add(order_log)

    # A successful call proves the credential works; a credential-class error
    # is what the dashboard needs to show. Neither ever carries the secret.
    if succeeded:
        credential.verified_at = utcnow()
        credential.last_error = None
    elif outcome.is_credential_problem:
        credential.last_error = message

    db.commit()

    if succeeded:
        logger.info(
            "user=%s order placed id=%s %s %s", user.id, order_log.exchange_order_id, side, size
        )
    else:
        logger.warning("user=%s order failed: %s", user.id, message)

    return _Leg(
        ok=succeeded,
        purpose=purpose,
        side=side,
        size=size,
        order_log=order_log,
        outcome=outcome,
        message=message,
    )


# ---------------------------------------------------------------------------
# the entry point
# ---------------------------------------------------------------------------


def execute_signal(
    db: Session,
    user: User,
    signal_log: SignalLog,
    alert: AlertPayload,
) -> ExecutionResult:
    """Carry out one alert for one user and report exactly what happened.

    ``signal_log`` must already be persisted (it needs an ``id`` so orders can
    reference it). This function commits its own ``OrderLog`` rows; the caller
    owns the final ``SignalLog.status`` update.
    """
    signal = alert.signal
    if signal is None:
        # hooks.py normally catches this first; belt and braces.
        return ExecutionResult(
            SignalStatus.REJECTED,
            _HTTP_BAD_REQUEST,
            unknown_signal_message(alert.raw_signal),
            signal=alert.raw_signal,
        )

    trading: TradingSettings = get_or_create_trading_settings(db, user)

    # 1. KILL SWITCH - before any network call, before anything else.
    if not trading.trading_enabled:
        logger.warning("user=%s signal=%s refused: trading disabled", user.id, signal)
        return ExecutionResult(
            SignalStatus.DISABLED,
            _HTTP_CONFLICT,
            "Trading is switched OFF for this account. The alert was recorded but no "
            "order was placed. Turn 'Trading enabled' on in your settings to arm this "
            "webhook.",
            signal=signal,
            symbol=alert.symbol or trading.symbol,
        )

    # 2. Resolve the alert against the user's saved defaults.
    symbol = (alert.symbol or trading.symbol or "").strip().upper()
    order_type = alert.order_type or trading.order_type or "MARKET"
    size = alert.size if alert.size is not None else trading.position_size
    price = alert.price
    max_size = trading.max_position_size

    # Record what we are actually acting on, so the audit row is not ambiguous.
    if symbol and signal_log.symbol != symbol:
        signal_log.symbol = symbol

    if not symbol:
        return ExecutionResult(
            SignalStatus.REJECTED, _HTTP_BAD_REQUEST,
            "No symbol in the alert and no default symbol saved in your settings.",
            signal=signal,
        )
    if size is None or size <= 0:
        return ExecutionResult(
            SignalStatus.REJECTED, _HTTP_BAD_REQUEST,
            f"Order size must be a positive whole number of contracts, got {size!r}.",
            signal=signal, symbol=symbol,
        )
    if order_type == "LIMIT" and price is None and signal != SIGNAL_EXIT:
        return ExecutionResult(
            SignalStatus.REJECTED, _HTTP_BAD_REQUEST,
            "A LIMIT order needs a price. Add \"price\" to the alert JSON, or switch your "
            "settings to MARKET orders.",
            signal=signal, symbol=symbol,
        )

    # 3. The user's own Delta credential.
    credential = get_active_credential(db, user)
    if credential is None:
        logger.warning("user=%s signal=%s refused: no credential", user.id, signal)
        return ExecutionResult(
            SignalStatus.BLOCKED, _HTTP_CONFLICT,
            "No Delta API key is saved for this account, so there is nothing to trade "
            "with. Add your own Delta API key on the Credentials page first.",
            signal=signal, symbol=symbol,
        )

    try:
        api = build_delta_client(credential)
    except Exception as exc:
        logger.error("user=%s could not build Delta client: %s", user.id, exc.__class__.__name__)
        return ExecutionResult(
            SignalStatus.FAILED, _HTTP_SERVER_ERROR,
            "Your stored Delta API secret could not be unsealed on this server. Re-enter "
            "your API key and secret on the Credentials page.",
            signal=signal, symbol=symbol,
        )

    # 4. Resolve the symbol on THIS host. Symbols differ between testnet and live.
    product, product_error = _resolve_product(api, symbol, credential.base_url)
    if product_error is not None:
        return ExecutionResult(
            product_error[0], product_error[1], product_error[2],
            signal=signal, symbol=symbol,
        )
    if product is None:  # pragma: no cover - _resolve_product always sets one or the other
        return ExecutionResult(
            SignalStatus.FAILED, _HTTP_BAD_GATEWAY,
            f"Could not resolve '{symbol}' on {credential.base_url}.",
            signal=signal, symbol=symbol,
        )
    product_id = int(product["id"])
    resolved_symbol = str(product.get("symbol") or symbol).upper()

    context = _Context(
        db=db, user=user, signal_log=signal_log, credential=credential, api=api,
        signal=signal, symbol=symbol, resolved_symbol=resolved_symbol,
        product_id=product_id, order_type=order_type, size=size, price=price,
        max_size=max_size,
    )

    if signal in (SIGNAL_BUY, SIGNAL_SELL):
        return _handle_entry(context)
    if signal == SIGNAL_EXIT:
        return _handle_exit(context)
    return _handle_reversal(context)


def unknown_signal_message(raw_signal: Optional[str]) -> str:
    """The rejection text for a signal this platform does not recognise."""
    got = f"{raw_signal!r}" if raw_signal else "nothing"
    return (
        f"Unrecognised signal: got {got}. This webhook accepts "
        f"{', '.join(KNOWN_SIGNALS)}. Send it as JSON, for example "
        f'{{"signal": "BUY", "symbol": "BTCUSD", "size": 1}}.'
    )


@dataclass
class _Context:
    """Everything the four handlers below need, resolved once."""

    db: Session
    user: User
    signal_log: SignalLog
    credential: ApiCredential
    api: Any
    signal: str
    symbol: str
    resolved_symbol: str
    product_id: int
    order_type: str
    size: int
    price: Optional[float]
    max_size: int

    def place(self, side: str, size: int, purpose: str) -> _Leg:
        return _place_order(
            self.db, self.user, self.signal_log, self.credential, self.api,
            product_id=self.product_id, side=side, size=size,
            order_type=self.order_type, price=self.price, purpose=purpose,
        )

    def position(self) -> tuple[Optional[_Position], _Outcome]:
        return _read_position(self.api, self.product_id, self.resolved_symbol)

    def symbol_note(self) -> str:
        """Warn loudly if Delta matched a different symbol than the user asked for."""
        if self.resolved_symbol == self.symbol:
            return ""
        return (
            f" Note: '{self.symbol}' is not listed on this host, so it was matched to "
            f"'{self.resolved_symbol}' - check that this is the market you meant."
        )


def _resolve_product(
    api, symbol: str, base_url: str
) -> tuple[Optional[Mapping[str, Any]], Optional[tuple[SignalStatus, int, str]]]:
    """Look up ``symbol`` on this credential's host.

    Distinguishes "that symbol is not listed here" (the user's mistake, 400)
    from "the product list could not be fetched" (Delta's problem, 502).
    """
    outcome = _invoke(api, api.get_product_by_symbol, symbol)
    product = outcome.payload

    if product is None:
        reachable = outcome.http_status is not None and 200 <= outcome.http_status < 300
        if not reachable:
            return None, (
                SignalStatus.FAILED, _HTTP_BAD_GATEWAY,
                _failure_message("Looking up the product list", outcome, base_url),
            )
        return None, (
            SignalStatus.REJECTED, _HTTP_BAD_REQUEST,
            f"'{symbol}' is not a tradable symbol on {base_url}. Symbols differ between "
            f"Delta hosts - the India testnet lists BTCUSD, not BTCUSDT. Fix the symbol in "
            f"your TradingView alert or in your saved settings.",
        )

    if not isinstance(product, Mapping) or product.get("id") in (None, ""):
        return None, (
            SignalStatus.FAILED, _HTTP_BAD_GATEWAY,
            f"Delta returned a product record for '{symbol}' with no id, so no order could "
            f"be addressed to it.",
        )

    state = str(product.get("state") or "").strip().lower()
    if state and state not in ("live", "operational", "active"):
        return None, (
            SignalStatus.REJECTED, _HTTP_BAD_REQUEST,
            f"'{product.get('symbol', symbol)}' is not currently tradable on {base_url} "
            f"(Delta reports state '{state}').",
        )

    return product, None


# ---------------------------------------------------------------------------
# handlers
# ---------------------------------------------------------------------------


def _position_read_failure(ctx: _Context, outcome: _Outcome) -> ExecutionResult:
    """Fail closed: never trade on an unknown position."""
    reason = _failure_message("Reading your open position", outcome, ctx.credential.base_url)
    logger.warning("user=%s could not read position, refusing to trade: %s", ctx.user.id, reason)
    if outcome.is_credential_problem:
        ctx.credential.last_error = reason
        ctx.db.commit()
    return ExecutionResult(
        SignalStatus.FAILED, _HTTP_BAD_GATEWAY,
        reason + " No order was placed: this platform refuses to trade without knowing "
                 "your current position.",
        signal=ctx.signal, symbol=ctx.symbol,
    )


def _handle_entry(ctx: _Context) -> ExecutionResult:
    """BUY / SELL: open or add to a position, respecting ``max_position_size``."""
    side = "BUY" if ctx.signal == SIGNAL_BUY else "SELL"

    position, outcome = ctx.position()
    if position is None:
        return _position_read_failure(ctx, outcome)

    blocked = _check_max_position(ctx, position.size, side)
    if blocked is not None:
        return blocked

    leg = ctx.place(side, ctx.size, purpose="entry")
    if not leg.ok:
        return ExecutionResult(
            SignalStatus.FAILED, _HTTP_BAD_GATEWAY, leg.message,
            signal=ctx.signal, symbol=ctx.symbol, orders=[leg.summary()],
        )

    resulting = position.size + (ctx.size if side == "BUY" else -ctx.size)
    return ExecutionResult(
        SignalStatus.EXECUTED, _HTTP_OK,
        f"{side} {ctx.size} {ctx.resolved_symbol} placed as a {ctx.order_type} order. "
        f"Position was {position.size:+d}, now approximately {resulting:+d} contracts."
        + ctx.symbol_note(),
        signal=ctx.signal, symbol=ctx.symbol, orders=[leg.summary()],
        detail={"position_before": position.size, "position_after_expected": resulting},
    )


def _check_max_position(
    ctx: _Context, current: int, side: str
) -> Optional[ExecutionResult]:
    """Refuse an entry that would push the position past ``max_position_size``.

    Checked against the position the EXCHANGE reports, not against this order in
    isolation, so a strategy that fires ten BUY alerts cannot quietly stack to
    ten times the limit.
    """
    limit = ctx.max_size
    if limit is None or limit <= 0:
        return None

    if ctx.size > limit:
        logger.warning(
            "user=%s blocked: size %s exceeds max_position_size %s", ctx.user.id, ctx.size, limit
        )
        return ExecutionResult(
            SignalStatus.BLOCKED, _HTTP_CONFLICT,
            f"Refused: this alert asks for {ctx.size} contracts but your max position size "
            f"is {limit}. No order was placed. Raise the limit in your settings if that is "
            f"really what you want.",
            signal=ctx.signal, symbol=ctx.symbol,
            detail={"requested_size": ctx.size, "max_position_size": limit},
        )

    delta = ctx.size if side == "BUY" else -ctx.size
    resulting = current + delta
    if abs(resulting) > limit:
        logger.warning(
            "user=%s blocked: %+d -> %+d exceeds max_position_size %s",
            ctx.user.id, current, resulting, limit,
        )
        return ExecutionResult(
            SignalStatus.BLOCKED, _HTTP_CONFLICT,
            f"Refused: you already hold {abs(current)} contracts "
            f"{'long' if current > 0 else 'short'} on {ctx.resolved_symbol}, and a "
            f"{side} of {ctx.size} would take you to {abs(resulting)} contracts - past your "
            f"max position size of {limit}. No order was placed.",
            signal=ctx.signal, symbol=ctx.symbol,
            detail={
                "position_before": current,
                "position_after_expected": resulting,
                "max_position_size": limit,
            },
        )
    return None


def _handle_exit(ctx: _Context) -> ExecutionResult:
    """EXIT: close whatever is ACTUALLY open, read fresh from the exchange.

    The size closed comes from Delta, never from ``TradingSettings`` and never
    from anything this process remembered - it restarts constantly.
    """
    position, outcome = ctx.position()
    if position is None:
        return _position_read_failure(ctx, outcome)

    if position.is_flat:
        logger.info("user=%s EXIT with no open %s position", ctx.user.id, ctx.resolved_symbol)
        return ExecutionResult(
            SignalStatus.REJECTED, _HTTP_CONFLICT,
            f"Nothing to close: Delta reports no open {ctx.resolved_symbol} position on "
            f"this account. No order was placed.",
            signal=ctx.signal, symbol=ctx.symbol,
            detail={"position_before": 0},
        )

    close_size = abs(position.size)
    side = "SELL" if position.is_long else "BUY"
    leg = ctx.place(side, close_size, purpose="exit")

    if not leg.ok:
        return ExecutionResult(
            SignalStatus.FAILED, _HTTP_BAD_GATEWAY,
            f"Could not close your {position.side_word} position of {close_size} "
            f"{ctx.resolved_symbol}. {leg.message} The position is still open.",
            signal=ctx.signal, symbol=ctx.symbol, orders=[leg.summary()],
            detail={"position_before": position.size},
        )

    return ExecutionResult(
        SignalStatus.EXECUTED, _HTTP_OK,
        f"Closed your {position.side_word} position: {side} {close_size} "
        f"{ctx.resolved_symbol} as a {ctx.order_type} order. The size came from Delta's own "
        f"position record." + ctx.symbol_note(),
        signal=ctx.signal, symbol=ctx.symbol, orders=[leg.summary()],
        detail={"position_before": position.size, "closed_size": close_size},
    )


def _handle_reversal(ctx: _Context) -> ExecutionResult:
    """REV BUY / REV SELL: flatten the opposing side, then open the new one.

    Two separate orders, each with its own ``OrderLog``, so the audit trail
    shows precisely which leg worked. If the close succeeds and the entry fails,
    that is reported as a failure with the position stated plainly - the
    customer is flat, not reversed, and must be told so.
    """
    target_side = "BUY" if ctx.signal == SIGNAL_REV_BUY else "SELL"

    position, outcome = ctx.position()
    if position is None:
        return _position_read_failure(ctx, outcome)

    opposing = (target_side == "BUY" and position.is_short) or (
        target_side == "SELL" and position.is_long
    )

    legs: list[_Leg] = []
    closed_size = 0

    if opposing:
        closed_size = abs(position.size)
        close_side = "BUY" if position.is_short else "SELL"
        close_leg = ctx.place(close_side, closed_size, purpose="reversal-close")
        legs.append(close_leg)
        if not close_leg.ok:
            return ExecutionResult(
                SignalStatus.FAILED, _HTTP_BAD_GATEWAY,
                f"Could not close your existing {position.side_word} position of "
                f"{closed_size} {ctx.resolved_symbol}, so the reversal was abandoned before "
                f"opening the new side. {close_leg.message} Your original position is "
                f"unchanged.",
                signal=ctx.signal, symbol=ctx.symbol,
                orders=[leg.summary() for leg in legs],
                detail={"position_before": position.size},
            )

    # After a successful close we are flat; otherwise the position is unchanged.
    position_after_close = 0 if opposing else position.size

    blocked = _check_max_position(ctx, position_after_close, target_side)
    if blocked is not None:
        blocked.orders = [leg.summary() for leg in legs]
        if opposing:
            blocked.message += (
                f" Your previous {position.side_word} position of {closed_size} was already "
                f"closed, so this account is now flat."
            )
        return blocked

    entry_leg = ctx.place(target_side, ctx.size, purpose="reversal-entry")
    legs.append(entry_leg)

    if not entry_leg.ok:
        if opposing:
            message = (
                f"Half done, and you need to know which half: your {position.side_word} "
                f"position of {closed_size} {ctx.resolved_symbol} WAS closed, but the new "
                f"{target_side} of {ctx.size} failed. This account is now FLAT, not "
                f"reversed. {entry_leg.message}"
            )
        else:
            message = (
                f"There was no opposing position to close, and the {target_side} of "
                f"{ctx.size} {ctx.resolved_symbol} failed. Nothing changed. "
                f"{entry_leg.message}"
            )
        return ExecutionResult(
            SignalStatus.FAILED, _HTTP_BAD_GATEWAY, message,
            signal=ctx.signal, symbol=ctx.symbol,
            orders=[leg.summary() for leg in legs],
            detail={"position_before": position.size, "closed_size": closed_size},
        )

    if opposing:
        summary = (
            f"Reversed: closed {closed_size} {position.side_word}, then opened "
            f"{target_side} {ctx.size} {ctx.resolved_symbol} as {ctx.order_type} orders."
        )
    elif position.is_flat:
        summary = (
            f"No position was open, so there was nothing to reverse: opened "
            f"{target_side} {ctx.size} {ctx.resolved_symbol} as a {ctx.order_type} order."
        )
    else:
        summary = (
            f"Position was already {position.side_word}, so nothing was closed: added "
            f"{target_side} {ctx.size} {ctx.resolved_symbol} as a {ctx.order_type} order."
        )

    return ExecutionResult(
        SignalStatus.EXECUTED, _HTTP_OK, summary + ctx.symbol_note(),
        signal=ctx.signal, symbol=ctx.symbol,
        orders=[leg.summary() for leg in legs],
        detail={
            "position_before": position.size,
            "closed_size": closed_size,
            "opened_size": ctx.size,
        },
    )
