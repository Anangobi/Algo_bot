"""
TradingView -> Delta Exchange webhook receiver.

Two things this file is careful about:

1. It never answers {"status": "ok"} for an action that did not happen.
   TradingView records the HTTP status of every alert delivery, so a non-2xx
   reply is the only channel we have to tell the user "your EXIT closed
   nothing". The old handler returned 200 with "response": null when an order
   was rejected or when an exit found no in-memory entry, which is how a
   position could stay open while the user believed they were flat.

2. Exits are resolved against the live exchange position (see
   order_manager.exit_position), so they still work after a container restart.
"""
import hmac
import os
import threading

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from dotenv import load_dotenv

from logger import setup_logger
from delta_exchange_api import DeltaExchangeAPI
from order_manager import ExitStatus, OrderManager

load_dotenv()
logger = setup_logger(__name__)

# docs_url / redoc_url / openapi_url are disabled at the application itself, not
# only at the reverse proxy. The Caddyfile 404s /docs, /redoc and /openapi.json,
# but that is one config file away from being wrong: publish port 8000 by
# mistake, put a second proxy in front, or run this process outside the compose
# stack, and FastAPI would otherwise hand an anonymous visitor the exact request
# schema of an endpoint that places real orders. Verified: with the app reachable
# directly, GET /docs returned 200 before this change.
app = FastAPI(
    title="TradingView Webhook Receiver",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# Simple in-memory manager cache per symbol. Handlers run in a threadpool, so
# guard the cache - two simultaneous alerts must share one OrderManager (and
# therefore one exit lock), not build one each.
_managers = {}
_managers_lock = threading.Lock()

_TRUTHY = ("1", "true", "yes", "on")

# How an exit outcome maps onto HTTP. 409 = "your request conflicts with the
# real state of the account"; 502 = "the exchange leg failed".
_EXIT_STATUS_CODES = {
    ExitStatus.CLOSED: 200,
    ExitStatus.FLAT: 409,
    ExitStatus.BUSY: 409,
    ExitStatus.UNKNOWN: 502,
    ExitStatus.FAILED: 502,
    ExitStatus.NO_PRODUCT: 502,
    ExitStatus.INVALID_SIZE: 400,
}


class WebhookPayload(BaseModel):
    signal: str
    symbol: str | None = None
    order_type: str | None = "MARKET"
    size: float | None = None
    price: float | None = None
    # TradingView alerts cannot set custom headers on every plan, so the shared
    # secret may also travel inside the JSON body.
    secret: str | None = None


# ---------------------------------------------------------------------------
# Settings are read per request, not at import time, so a restarted container
# always sees the current .env and tests can override them.
# ---------------------------------------------------------------------------

def _env_flag(name, default="false"):
    return str(os.getenv(name, default) or "").strip().lower() in _TRUTHY


def _default_symbol():
    return (os.getenv('DEFAULT_SYMBOL') or 'BTCUSD').strip()


def _default_position_size():
    raw = os.getenv('DEFAULT_POSITION_SIZE', '1')
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        logger.warning(f"Invalid DEFAULT_POSITION_SIZE={raw!r}; falling back to 1")
        return 1


def _json(status_code, payload):
    return JSONResponse(status_code=status_code, content=payload)


def _authorize(request, payload):
    """
    Verify the shared secret. Accepts the X-WEBHOOK-SECRET header or a
    "secret" field in the alert body.

    Raises HTTPException on failure.
    """
    secret = (os.getenv('WEBHOOK_SECRET') or "").strip()

    if not secret:
        if not _env_flag('ALLOW_INSECURE_WEBHOOK'):
            logger.error("WEBHOOK_SECRET is not set - refusing unauthenticated webhook")
            raise HTTPException(
                status_code=503,
                detail=(
                    "WEBHOOK_SECRET is not configured. Refusing to trade on "
                    "unauthenticated requests. Set WEBHOOK_SECRET, or set "
                    "ALLOW_INSECURE_WEBHOOK=true to accept the risk."
                ),
            )
        logger.warning("ALLOW_INSECURE_WEBHOOK=true - accepting unauthenticated webhook")
        return

    headers = getattr(request, 'headers', {}) or {}
    provided = (
        headers.get('X-WEBHOOK-SECRET')
        or headers.get('x-webhook-secret')
        or payload.secret
        or ""
    )

    # Compare bytes, not str: compare_digest rejects non-ASCII str arguments.
    if not hmac.compare_digest(str(provided).encode('utf-8'), secret.encode('utf-8')):
        logger.warning("Invalid webhook secret")
        raise HTTPException(status_code=403, detail="Invalid webhook secret")


def _get_manager_for_symbol(symbol: str) -> OrderManager:
    key = symbol.upper()

    with _managers_lock:
        manager = _managers.get(key)
        if manager is not None:
            return manager

        api = DeltaExchangeAPI(os.getenv('DELTA_API_KEY'), os.getenv('DELTA_API_SECRET'))
        manager = OrderManager(api, symbol, position_size=_default_position_size())
        _managers[key] = manager
        return manager


def _handle_entry(mgr, action, side, signal, symbol, price, order_type, size):
    response = mgr.place_entry_order(
        signal_type=side,
        entry_price=price,
        order_type=order_type,
        size=size,
    )

    if response is None:
        detail = mgr.last_entry_error or "Order was not accepted by the exchange"
        logger.error(f"{action} failed for {symbol}: {detail}")
        return _json(502, {
            "status": "error",
            "action": action,
            "signal": signal,
            "symbol": symbol,
            "reason": "order_rejected",
            "detail": detail,
            "response": None,
        })

    return _json(200, {
        "status": "ok",
        "action": action,
        "signal": signal,
        "symbol": symbol,
        "response": response,
    })


def _handle_exit(mgr, signal, symbol, price, order_type, size):
    result = mgr.exit_position(exit_price=price, order_type=order_type, size=size)
    status_code = _EXIT_STATUS_CODES.get(result['status'], 502)

    if result['ok']:
        return _json(status_code, {
            "status": "ok",
            "action": "exit",
            "signal": signal,
            "symbol": symbol,
            "side": result['side'],
            "size": result['size'],
            "detail": result['detail'],
            "response": result['response'],
        })

    # Nothing was closed. Say so loudly - a 2xx here is how a user ends up
    # thinking they are flat while carrying an open position.
    logger.error(f"EXIT for {symbol} closed nothing ({result['status']}): {result['detail']}")
    return _json(status_code, {
        "status": "error",
        "action": "exit",
        "signal": signal,
        "symbol": symbol,
        "reason": result['status'],
        "detail": result['detail'],
        "side": result['side'],
        "size": result['size'],
        "response": None,
    })


@app.post("/webhook")
def webhook(request: Request, payload: WebhookPayload):
    # Defined with `def`, not `async def`: every exchange call below is
    # blocking IO. FastAPI runs sync handlers in a threadpool, so a slow order
    # cannot stall the event loop (and therefore /health).
    _authorize(request, payload)

    signal = payload.signal.strip().upper()
    symbol = (payload.symbol or _default_symbol()).strip()
    order_type = (payload.order_type or "MARKET").upper()
    size = payload.size
    price = payload.price

    logger.info(
        f"Received webhook: signal={signal}, symbol={symbol}, "
        f"order_type={order_type}, size={size}"
    )

    try:
        mgr = _get_manager_for_symbol(symbol)

        if signal in ("BUY", "SELL"):
            return _handle_entry(mgr, "entry", signal, signal, symbol, price, order_type, size)

        if signal == "EXIT":
            return _handle_exit(mgr, signal, symbol, price, order_type, size)

        if signal in ("REV BUY", "REV SELL", "REVBUY", "REVSELL"):
            # Map REV BUY -> BUY reversal; REV SELL -> SELL reversal
            side = "BUY" if "BUY" in signal else "SELL"
            return _handle_entry(mgr, "reverse", side, signal, symbol, price, order_type, size)

        logger.warning(f"Unknown signal: {signal}")
        raise HTTPException(status_code=400, detail=f"Unknown signal: {signal}")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error processing webhook: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/health")
def health():
    """
    Liveness probe for the Docker HEALTHCHECK and for Caddy. Deliberately
    unauthenticated and free of exchange calls, so it stays fast and honest
    about the process itself.
    """
    return {"status": "ok"}


@app.get("/")
def root():
    return {"status": "webhook-receiver", "version": "1.0"}
