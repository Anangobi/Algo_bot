"""
Restart-safety regression tests.

The bot runs unattended on a VPS, so the process WILL be restarted: deploy,
crash, reboot, OOM. Position state used to live only in
OrderManager.entry_order, cached in webhook_receiver._managers, so a restart
erased it. The next EXIT alert hit `if not self.entry_order:` in
place_exit_order(), logged "No entry order to close", returned None - and the
webhook still answered 200 {"status": "ok", "response": null}. The position
stayed open while the user believed they were flat.

These tests pin the fix:
  * exits are resolved from GET /v2/positions/margined, not from memory,
  * a genuinely flat account is never reported as a successful exit,
  * a position query that FAILS is reported as unknown, never as flat,
  * the close order is sized from the real position,
  * duplicate simultaneous alerts cannot double-close,
  * the webhook surfaces all of the above as non-2xx instead of "ok".

All HTTP is mocked. Nothing here may ever reach a real exchange.
"""
import json
import threading
from types import SimpleNamespace

import pytest
import requests_mock

import webhook_receiver
from delta_exchange_api import DeltaExchangeAPI
from order_manager import ExitStatus, OrderManager

BASE = "https://example.test"
PRODUCTS_URL = f"{BASE}/v2/products"
POSITIONS_URL = f"{BASE}/v2/positions/margined"
ORDERS_URL = f"{BASE}/v2/orders"

PRODUCTS = {"result": [{"symbol": "BTCUSD", "id": 84}, {"symbol": "ETHUSD", "id": 3136}]}
ACCEPTED_ORDER = {"success": True, "result": {"id": 555, "state": "closed"}}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def position(size, product_id=84, entry_price="64000"):
    """One row of /v2/positions/margined. Positive size = long, negative = short."""
    return {"product_id": product_id, "size": size, "entry_price": entry_price}


def positions(*rows):
    return {"success": True, "result": list(rows)}


def register(m, position_payload=None, position_status=200, order_status=200):
    m.get(PRODUCTS_URL, json=PRODUCTS)

    if position_status == 200:
        m.get(POSITIONS_URL, json=positions() if position_payload is None else position_payload)
    else:
        m.get(POSITIONS_URL, status_code=position_status,
              json={"success": False, "error": {"code": "unavailable"}})

    if order_status == 200:
        m.post(ORDERS_URL, json=ACCEPTED_ORDER)
    else:
        m.post(ORDERS_URL, status_code=order_status,
               json={"success": False, "error": {"code": "insufficient_margin"}})


def fresh_manager(symbol="BTCUSD"):
    """
    An OrderManager exactly as it exists one second after a container restart:
    correct product, zero memory of any trade.
    """
    api = DeltaExchangeAPI("key", "secret", base_url=BASE)
    mgr = OrderManager(api, symbol, position_size=1)
    assert mgr.entry_order is None, "fixture must model the post-restart state"
    return mgr


def orders_posted(m):
    return [
        json.loads(r.text)
        for r in m.request_history
        if r.method == "POST" and r.path == "/v2/orders"
    ]


def call_webhook(headers=None, **payload_fields):
    payload = webhook_receiver.WebhookPayload(**payload_fields)
    request = SimpleNamespace(headers=headers if headers is not None else {})
    return webhook_receiver.webhook(request, payload)


def body(response):
    return json.loads(response.body)


@pytest.fixture
def webhook_env(monkeypatch):
    """Deterministic settings plus an empty manager cache."""
    monkeypatch.setenv("WEBHOOK_SECRET", "s3cret")
    monkeypatch.setenv("DEFAULT_SYMBOL", "BTCUSD")
    monkeypatch.setenv("DEFAULT_POSITION_SIZE", "1")
    monkeypatch.delenv("ALLOW_INSECURE_WEBHOOK", raising=False)
    webhook_receiver._managers.clear()
    yield
    webhook_receiver._managers.clear()


AUTH = {"X-WEBHOOK-SECRET": "s3cret"}


def seed_manager(mgr, symbol="BTCUSD"):
    """Put a mock-backed manager in the cache so the webhook cannot dial out."""
    webhook_receiver._managers[symbol.upper()] = mgr
    return mgr


# ---------------------------------------------------------------------------
# THE restart case
# ---------------------------------------------------------------------------

def test_exit_after_restart_closes_the_live_position():
    """
    The regression. No entry_order in memory, but the exchange reports 3 long.
    The old code returned None here and closed nothing.
    """
    with requests_mock.Mocker() as m:
        register(m, positions(position(3)))
        mgr = fresh_manager()

        response = mgr.place_exit_order(order_type="MARKET")

        sent = orders_posted(m)

    assert response is not None, "post-restart EXIT must still close the position"
    assert len(sent) == 1
    assert sent[0]["product_id"] == 84
    assert sent[0]["side"] == "sell"
    assert sent[0]["order_type"] == "market_order"


def test_exit_after_restart_reports_structured_success():
    with requests_mock.Mocker() as m:
        register(m, positions(position(3)))
        mgr = fresh_manager()
        result = mgr.exit_position(order_type="MARKET")

    assert result["ok"] is True
    assert result["status"] == ExitStatus.CLOSED
    assert result["side"] == "SELL"
    assert result["size"] == 3


def test_exit_ignores_stale_memory_and_follows_the_exchange():
    """
    In-memory state says we are long; the exchange says we are short. The
    exchange wins - otherwise we would double our position instead of closing.
    """
    with requests_mock.Mocker() as m:
        register(m, positions(position(-2)))
        mgr = fresh_manager()
        mgr.entry_order = {
            "response": {}, "signal_type": "BUY", "entry_price": 1,
            "status": "pending", "size": 99,
        }

        mgr.place_exit_order(order_type="MARKET")
        sent = orders_posted(m)

    assert len(sent) == 1
    assert sent[0]["side"] == "buy"
    assert sent[0]["size"] == 2


# ---------------------------------------------------------------------------
# flat account
# ---------------------------------------------------------------------------

def test_exit_on_a_flat_account_does_not_report_success():
    with requests_mock.Mocker() as m:
        register(m, positions())
        mgr = fresh_manager()

        result = mgr.exit_position(order_type="MARKET")
        legacy = mgr.place_exit_order(order_type="MARKET")

        assert orders_posted(m) == [], "must not invent an order when flat"

    assert result["ok"] is False
    assert result["status"] == ExitStatus.FLAT
    assert legacy is None


def test_zero_size_row_counts_as_flat():
    with requests_mock.Mocker() as m:
        register(m, positions(position(0)))
        mgr = fresh_manager()
        result = mgr.exit_position(order_type="MARKET")
        assert orders_posted(m) == []

    assert result["status"] == ExitStatus.FLAT


def test_position_on_another_product_is_not_ours():
    """An open ETH position must not make the BTC bot think it is long."""
    with requests_mock.Mocker() as m:
        register(m, positions(position(7, product_id=3136)))
        mgr = fresh_manager()
        result = mgr.exit_position(order_type="MARKET")
        assert orders_posted(m) == []

    assert result["status"] == ExitStatus.FLAT


# ---------------------------------------------------------------------------
# unknown != flat
# ---------------------------------------------------------------------------

def test_failed_position_query_is_unknown_not_flat():
    """
    If we cannot read the position we must not claim success and must not
    claim we are flat - either lie loses money.
    """
    with requests_mock.Mocker() as m:
        register(m, position_status=500)
        mgr = fresh_manager()

        result = mgr.exit_position(order_type="MARKET")

        assert orders_posted(m) == [], "never guess an order from an unknown state"

    assert result["ok"] is False
    assert result["status"] == ExitStatus.UNKNOWN
    assert result["status"] != ExitStatus.FLAT


def test_unsuccessful_position_payload_is_unknown():
    with requests_mock.Mocker() as m:
        register(m, {"success": False, "error": {"code": "unauthorized"}})
        mgr = fresh_manager()
        result = mgr.exit_position(order_type="MARKET")

    assert result["status"] == ExitStatus.UNKNOWN


def test_has_open_position_reports_none_when_unreadable():
    with requests_mock.Mocker() as m:
        register(m, position_status=500)
        mgr = fresh_manager()
        assert mgr.has_open_position() is None

    with requests_mock.Mocker() as m:
        register(m, positions(position(4)))
        mgr = fresh_manager()
        assert mgr.has_open_position() is True

    with requests_mock.Mocker() as m:
        register(m, positions())
        mgr = fresh_manager()
        assert mgr.has_open_position() is False


# ---------------------------------------------------------------------------
# sizing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("live_size,expected_side,expected_size", [
    (1, "sell", 1),
    (7, "sell", 7),
    (-4, "buy", 4),
])
def test_exit_size_matches_the_real_position(live_size, expected_side, expected_size):
    """Not the hardcoded DEFAULT_POSITION_SIZE of 1."""
    with requests_mock.Mocker() as m:
        register(m, positions(position(live_size)))
        mgr = fresh_manager()           # position_size=1
        mgr.place_exit_order(order_type="MARKET")
        sent = orders_posted(m)

    assert len(sent) == 1
    assert sent[0]["side"] == expected_side
    assert sent[0]["size"] == expected_size


def test_requested_exit_size_is_clamped_to_the_real_position():
    """Closing more than we hold would open an opposite position."""
    with requests_mock.Mocker() as m:
        register(m, positions(position(3)))
        mgr = fresh_manager()
        mgr.place_exit_order(order_type="MARKET", size=10)
        sent = orders_posted(m)

    assert sent[0]["size"] == 3


def test_partial_exit_size_is_honoured():
    with requests_mock.Mocker() as m:
        register(m, positions(position(5)))
        mgr = fresh_manager()
        result = mgr.exit_position(order_type="MARKET", size=2)
        sent = orders_posted(m)

    assert sent[0]["size"] == 2
    assert result["ok"] is True
    # a partial close leaves the position on the books
    assert mgr.exit_order["size"] == 2


# ---------------------------------------------------------------------------
# rejected close order
# ---------------------------------------------------------------------------

def test_rejected_close_order_is_a_failure_not_a_success():
    with requests_mock.Mocker() as m:
        register(m, positions(position(3)), order_status=400)
        mgr = fresh_manager()

        result = mgr.exit_position(order_type="MARKET")
        legacy_result = mgr.place_exit_order(order_type="MARKET")

    assert result["ok"] is False
    assert result["status"] == ExitStatus.FAILED
    assert "STILL OPEN" in result["detail"]
    assert legacy_result is None


# ---------------------------------------------------------------------------
# race
# ---------------------------------------------------------------------------

def test_two_simultaneous_exits_do_not_double_close():
    """
    TradingView retries and duplicate alerts land together. A second close
    while the first is in flight would flip us into an opposite position.
    """
    with requests_mock.Mocker() as m:
        register(m, positions(position(3)))
        mgr = fresh_manager()

        placed = []
        first_reached_exchange = threading.Event()
        release_first = threading.Event()

        def slow_place_order(**kwargs):
            placed.append(kwargs)
            first_reached_exchange.set()
            release_first.wait(5)
            return ACCEPTED_ORDER

        mgr.api.place_order = slow_place_order

        outcomes = []
        worker = threading.Thread(
            target=lambda: outcomes.append(mgr.exit_position(order_type="MARKET"))
        )
        worker.start()
        try:
            assert first_reached_exchange.wait(5), "first exit never reached the exchange"
            second = mgr.exit_position(order_type="MARKET")
        finally:
            release_first.set()
            worker.join(5)

    assert len(placed) == 1, "the duplicate alert must not place a second close order"
    assert second["ok"] is False
    assert second["status"] == ExitStatus.BUSY
    assert outcomes and outcomes[0]["ok"] is True


# ---------------------------------------------------------------------------
# webhook: failures must be visible to TradingView
# ---------------------------------------------------------------------------

def test_webhook_exit_after_restart_returns_ok(webhook_env):
    with requests_mock.Mocker() as m:
        register(m, positions(position(3)))
        seed_manager(fresh_manager())

        response = call_webhook(headers=AUTH, signal="EXIT", order_type="MARKET")
        payload = body(response)

    assert response.status_code == 200
    assert payload["status"] == "ok"
    assert payload["side"] == "SELL"
    assert payload["size"] == 3


def test_webhook_exit_when_flat_is_not_ok(webhook_env):
    """The headline bug: 200 + {"status": "ok"} while the account was untouched."""
    with requests_mock.Mocker() as m:
        register(m, positions())
        seed_manager(fresh_manager())

        response = call_webhook(headers=AUTH, signal="EXIT", order_type="MARKET")
        payload = body(response)

        assert orders_posted(m) == []

    assert response.status_code == 409
    assert response.status_code >= 400, "TradingView only surfaces non-2xx in its alert log"
    assert payload["status"] == "error"
    assert payload["reason"] == ExitStatus.FLAT


def test_webhook_exit_when_position_is_unreadable_is_a_gateway_error(webhook_env):
    with requests_mock.Mocker() as m:
        register(m, position_status=500)
        seed_manager(fresh_manager())

        response = call_webhook(headers=AUTH, signal="EXIT", order_type="MARKET")
        payload = body(response)

    assert response.status_code == 502
    assert payload["status"] == "error"
    assert payload["reason"] == ExitStatus.UNKNOWN


def test_webhook_exit_when_exchange_rejects_the_close_is_not_ok(webhook_env):
    with requests_mock.Mocker() as m:
        register(m, positions(position(3)), order_status=400)
        seed_manager(fresh_manager())

        response = call_webhook(headers=AUTH, signal="EXIT", order_type="MARKET")
        payload = body(response)

    assert response.status_code == 502
    assert payload["status"] == "error"
    assert payload["reason"] == ExitStatus.FAILED


def test_webhook_entry_rejection_is_not_ok(webhook_env):
    with requests_mock.Mocker() as m:
        register(m, positions(), order_status=400)
        seed_manager(fresh_manager())

        response = call_webhook(headers=AUTH, signal="BUY", order_type="MARKET")
        payload = body(response)

    assert response.status_code == 502
    assert payload["status"] == "error"
    assert payload["reason"] == "order_rejected"
    assert payload["detail"]


def test_webhook_successful_entry_keeps_its_shape(webhook_env):
    with requests_mock.Mocker() as m:
        register(m, positions())
        seed_manager(fresh_manager())

        response = call_webhook(headers=AUTH, signal="BUY", order_type="MARKET")
        payload = body(response)

    assert response.status_code == 200
    assert payload["status"] == "ok"
    assert payload["action"] == "entry"
    assert payload["signal"] == "BUY"
    assert payload["response"] == ACCEPTED_ORDER


# ---------------------------------------------------------------------------
# webhook: auth and health
# ---------------------------------------------------------------------------

def test_webhook_rejects_a_wrong_secret(webhook_env):
    with requests_mock.Mocker() as m:
        register(m, positions(position(3)))
        seed_manager(fresh_manager())

        with pytest.raises(Exception) as excinfo:
            call_webhook(headers={"X-WEBHOOK-SECRET": "nope"}, signal="EXIT")

        assert orders_posted(m) == []

    assert excinfo.value.status_code == 403


def test_webhook_accepts_the_secret_in_the_alert_body(webhook_env):
    """TradingView alerts cannot always set custom headers."""
    with requests_mock.Mocker() as m:
        register(m, positions(position(1)))
        seed_manager(fresh_manager())

        response = call_webhook(signal="EXIT", order_type="MARKET", secret="s3cret")

    assert response.status_code == 200


def test_missing_secret_refuses_to_trade(webhook_env, monkeypatch):
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)

    with requests_mock.Mocker() as m:
        register(m, positions(position(3)))
        seed_manager(fresh_manager())

        with pytest.raises(Exception) as excinfo:
            call_webhook(signal="EXIT", order_type="MARKET")

        assert orders_posted(m) == []

    assert excinfo.value.status_code == 503


def test_allow_insecure_webhook_opts_out(webhook_env, monkeypatch):
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("ALLOW_INSECURE_WEBHOOK", "true")

    with requests_mock.Mocker() as m:
        register(m, positions(position(1)))
        seed_manager(fresh_manager())

        response = call_webhook(signal="EXIT", order_type="MARKET")

    assert response.status_code == 200


def test_health_is_unauthenticated_and_cheap():
    assert webhook_receiver.health() == {"status": "ok"}
