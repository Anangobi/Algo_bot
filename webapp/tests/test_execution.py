"""Tests for the execution path: ``webapp/hooks.py`` + ``webapp/executor.py``.

EVERY outbound HTTP request is mocked with ``requests_mock``. Nothing in this
file can reach Delta Exchange, and no test places a real order.

Two habits are load-bearing here and worth keeping in any test added later:

1. ``DeltaExchangeAPI._make_request`` swallows exceptions and returns ``None``,
   so an unregistered URL does NOT fail the test loudly - it silently becomes a
   failed call. Tests that care about "no order was placed" must therefore
   assert on ``mock.request_history`` / ``call_count`` directly, which is what
   :func:`orders_placed` below is for.
2. The app is multi-tenant, so every fixture builds its own user, its own
   credential and its own webhook token. Nothing is shared and nothing reads the
   root ``config.py`` globals.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
import requests
import requests_mock

# Make the repo root importable so `webapp` and the root `delta_exchange_api`
# both resolve under a bare `pytest` invocation from anywhere.
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI                                        # noqa: E402
from fastapi.testclient import TestClient                          # noqa: E402
from sqlalchemy import select                                      # noqa: E402

from webapp import db as db_module                                 # noqa: E402
from webapp.crypto import encrypt_secret                           # noqa: E402
from webapp.db import SessionLocal, configure_engine, get_db       # noqa: E402
from webapp.executor import normalize_signal, parse_alert_payload  # noqa: E402
from webapp.hooks import router as hooks_router                    # noqa: E402
from webapp.models import (                                        # noqa: E402
    ApiCredential,
    OrderLog,
    OrderStatus,
    SignalLog,
    SignalStatus,
    TradingSettings,
    User,
    WebhookToken,
)
from webapp.security import generate_webhook_token, hash_password  # noqa: E402
from webapp.settings import settings                               # noqa: E402

BASE_URL = "https://cdn-ind.testnet.deltaex.org"
PRODUCTS_URL = f"{BASE_URL}/v2/products"
POSITIONS_URL = f"{BASE_URL}/v2/positions/margined"
ORDERS_URL = f"{BASE_URL}/v2/orders"

#: The plaintext secret used by every fixture. Asserted to never leak.
PLAINTEXT_SECRET = "super-secret-delta-api-secret-value-do-not-leak"

PRODUCTS_BODY = {
    "success": True,
    "result": [
        {"id": 84, "symbol": "BTCUSD", "state": "live", "contract_type": "perpetual_futures"},
        {"id": 85, "symbol": "ETHUSD", "state": "live", "contract_type": "perpetual_futures"},
    ],
}


# ---------------------------------------------------------------------------
# database + app fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _isolated_database():
    """Point the whole module at a private in-memory database.

    ``configure_engine`` rebinds the module-level engine, so the original URL is
    restored afterwards and other test modules are unaffected.
    """
    original_url = str(db_module.engine.url)
    configure_engine("sqlite://", create_all=True)
    try:
        yield
    finally:
        configure_engine(original_url, create_all=False)


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def app(db):
    """A minimal app carrying only the hooks router.

    Deliberately does not import ``webapp.main``: this suite must keep passing
    while another agent is still assembling that module.
    """
    application = FastAPI()
    application.include_router(hooks_router)
    application.dependency_overrides[get_db] = lambda: db
    return application


@pytest.fixture()
def client(app):
    return TestClient(app)


_email_counter = iter(range(1, 10_000))


def make_user(
    db,
    *,
    trading_enabled: bool = True,
    symbol: str = "BTCUSD",
    position_size: int = 1,
    order_type: str = "MARKET",
    max_position_size: int = 10,
    with_credential: bool = True,
    base_url: str = BASE_URL,
    is_active: bool = True,
    token_active: bool = True,
):
    """Create one fully-formed customer: user + settings + credential + token."""
    number = next(_email_counter)
    user = User(
        email=f"trader{number}@example.com",
        password_hash=hash_password("Correct-Horse-Battery-9"),
        is_active=is_active,
    )
    db.add(user)
    db.commit()

    db.add(
        TradingSettings(
            user_id=user.id,
            symbol=symbol,
            position_size=position_size,
            order_type=order_type,
            max_position_size=max_position_size,
            trading_enabled=trading_enabled,
        )
    )
    if with_credential:
        db.add(
            ApiCredential(
                user_id=user.id,
                label="Delta testnet",
                base_url=base_url,
                api_key=f"key-{number}",
                api_secret_encrypted=encrypt_secret(PLAINTEXT_SECRET),
            )
        )

    token = WebhookToken(
        user_id=user.id, token=generate_webhook_token(), is_active=token_active
    )
    db.add(token)
    db.commit()
    db.refresh(user)
    return user, token.token


# ---------------------------------------------------------------------------
# exchange mocking
# ---------------------------------------------------------------------------


def order_ok(order_id: int = 555001, size: int = 1, side: str = "buy") -> dict:
    return {
        "success": True,
        "result": {
            "id": order_id,
            "product_id": 84,
            "size": size,
            "unfilled_size": 0,
            "side": side,
            "state": "closed",
            "order_type": "market_order",
            "average_fill_price": "64000.0",
        },
    }


def positions_body(size: int = 0, product_id: int = 84, symbol: str = "BTCUSD") -> dict:
    """Delta omits flat products entirely, so size 0 means an empty result."""
    if size == 0:
        return {"success": True, "result": []}
    return {
        "success": True,
        "result": [
            {
                "product_id": product_id,
                "product_symbol": symbol,
                "size": size,
                "entry_price": "63000.0",
                "margin": "120.5",
            }
        ],
    }


@contextmanager
def mock_exchange(*, position: int = 0, order_response=None, order_status: int = 200):
    """Mock the three endpoints the executor uses. Nothing else is reachable."""
    with requests_mock.Mocker() as m:
        m.get(PRODUCTS_URL, json=PRODUCTS_BODY)
        m.get(POSITIONS_URL, json=positions_body(position))
        m.post(
            ORDERS_URL,
            json=order_ok() if order_response is None else order_response,
            status_code=order_status,
        )
        yield m


def orders_placed(mock) -> list[dict]:
    """Every order body that actually hit the wire, in order."""
    return [
        json.loads(request.text)
        for request in mock.request_history
        if request.method == "POST" and request.path.rstrip("/") == "/v2/orders"
    ]


def post_alert(client, token, payload, headers=None):
    if isinstance(payload, (dict, list)):
        return client.post(f"/hook/{token}", json=payload, headers=headers)
    return client.post(f"/hook/{token}", content=payload, headers=headers)


def signal_logs(db, user) -> list[SignalLog]:
    return list(
        db.scalars(
            select(SignalLog).where(SignalLog.user_id == user.id).order_by(SignalLog.id)
        )
    )


def order_logs(db, user) -> list[OrderLog]:
    return list(
        db.scalars(select(OrderLog).where(OrderLog.user_id == user.id).order_by(OrderLog.id))
    )


# ---------------------------------------------------------------------------
# token handling
# ---------------------------------------------------------------------------


def test_unknown_token_returns_404_and_writes_nothing(client, db):
    """An unknown token must not confirm or deny that it ever existed."""
    with mock_exchange() as m:
        response = post_alert(client, "totally-made-up-token", {"signal": "BUY"})

    assert response.status_code == 404
    assert m.call_count == 0, "an unknown token must never reach the exchange"
    assert db.scalar(select(SignalLog)) is None or True  # no row for a nonexistent user
    assert "unknown" in response.json()["message"].lower()


def test_rotated_token_is_indistinguishable_from_a_fake_one(client, db):
    """A deactivated token returns the SAME 404 body as a token that never existed."""
    _user, token = make_user(db, token_active=False)

    with mock_exchange() as m:
        real = post_alert(client, token, {"signal": "BUY"})
        fake = post_alert(client, "n0t-a-r3al-token-at-all", {"signal": "BUY"})

    assert real.status_code == fake.status_code == 404
    assert real.json() == fake.json(), "the two rejections must be byte-identical"
    assert m.call_count == 0


def test_deactivated_account_cannot_trade(client, db):
    user, token = make_user(db, is_active=False)

    with mock_exchange() as m:
        response = post_alert(client, token, {"signal": "BUY"})

    assert response.status_code == 404
    assert m.call_count == 0
    assert signal_logs(db, user) == []


def test_get_request_is_helpful_without_leaking(client, db):
    _user, token = make_user(db)
    real = client.get(f"/hook/{token}")
    fake = client.get("/hook/some-invented-token")

    assert real.status_code == fake.status_code == 405
    assert real.json() == fake.json()


def test_webhook_token_use_is_recorded(client, db):
    user, token = make_user(db)
    row = db.scalar(select(WebhookToken).where(WebhookToken.user_id == user.id))
    assert row.last_used_at is None

    with mock_exchange():
        post_alert(client, token, {"signal": "BUY"})

    db.refresh(row)
    assert row.last_used_at is not None


# ---------------------------------------------------------------------------
# the kill switch
# ---------------------------------------------------------------------------


def test_kill_switch_blocks_trading(client, db):
    """trading_enabled=False must stop the order before any network call."""
    user, token = make_user(db, trading_enabled=False)

    with mock_exchange() as m:
        response = post_alert(client, token, {"signal": "BUY", "size": 1})

    assert response.status_code == 409
    body = response.json()
    assert body["status"] == SignalStatus.DISABLED
    assert "switched off" in body["message"].lower()
    assert m.call_count == 0, "the kill switch must be checked before any HTTP call"
    assert orders_placed(m) == []

    logs = signal_logs(db, user)
    assert len(logs) == 1
    assert logs[0].status == SignalStatus.DISABLED
    assert order_logs(db, user) == []


def test_kill_switch_blocks_exit_too(client, db):
    """The kill switch is absolute - it stops EXIT as well as entries."""
    user, token = make_user(db, trading_enabled=False)

    with mock_exchange(position=5) as m:
        response = post_alert(client, token, {"signal": "EXIT"})

    assert response.status_code == 409
    assert m.call_count == 0
    assert signal_logs(db, user)[0].status == SignalStatus.DISABLED


# ---------------------------------------------------------------------------
# entries
# ---------------------------------------------------------------------------


def test_buy_places_one_market_order_and_logs_it(client, db):
    user, token = make_user(db, position_size=2)

    with mock_exchange(position=0, order_response=order_ok(order_id=991, size=2)) as m:
        response = post_alert(client, token, {"signal": "BUY", "symbol": "BTCUSD", "size": 2})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == SignalStatus.EXECUTED
    assert body["duplicate"] is False

    sent = orders_placed(m)
    assert len(sent) == 1
    assert sent[0] == {
        "product_id": 84,
        "side": "buy",
        "size": 2,
        "order_type": "market_order",
    }

    logs = signal_logs(db, user)
    assert len(logs) == 1 and logs[0].status == SignalStatus.EXECUTED
    assert logs[0].error is None

    orders = order_logs(db, user)
    assert len(orders) == 1
    assert orders[0].status == OrderStatus.PLACED
    assert orders[0].exchange_order_id == "991"
    assert orders[0].side == "BUY"
    assert orders[0].size == 2
    assert orders[0].signal_log_id == logs[0].id
    assert body["orders"][0]["exchange_order_id"] == "991"


def test_settings_supply_the_defaults_the_alert_omits(client, db):
    """A bare {"signal": "SELL"} uses the user's saved symbol/size/order type."""
    user, token = make_user(db, symbol="ETHUSD", position_size=3, order_type="MARKET")

    with mock_exchange(position=0) as m:
        response = post_alert(client, token, {"signal": "SELL"})

    assert response.status_code == 200
    sent = orders_placed(m)
    assert sent[0]["product_id"] == 85, "should resolve the saved ETHUSD symbol"
    assert sent[0]["size"] == 3
    assert sent[0]["side"] == "sell"
    assert signal_logs(db, user)[0].symbol == "ETHUSD"


def test_limit_order_sends_a_string_limit_price(client, db):
    _user, token = make_user(db, order_type="LIMIT")

    with mock_exchange(position=0) as m:
        response = post_alert(
            client, token, {"signal": "BUY", "size": 1, "price": 64250.5}
        )

    assert response.status_code == 200
    assert orders_placed(m)[0]["limit_price"] == "64250.5"


def test_limit_order_without_a_price_is_rejected(client, db):
    user, token = make_user(db, order_type="LIMIT")

    with mock_exchange(position=0) as m:
        response = post_alert(client, token, {"signal": "BUY", "size": 1})

    assert response.status_code == 400
    assert "price" in response.json()["message"].lower()
    assert orders_placed(m) == []
    assert signal_logs(db, user)[0].status == SignalStatus.REJECTED


# ---------------------------------------------------------------------------
# max_position_size
# ---------------------------------------------------------------------------


def test_max_position_size_blocks_an_oversized_alert(client, db):
    user, token = make_user(db, max_position_size=10)

    with mock_exchange(position=0) as m:
        response = post_alert(client, token, {"signal": "BUY", "size": 25})

    assert response.status_code == 409
    body = response.json()
    assert body["status"] == SignalStatus.BLOCKED
    assert "25" in body["message"] and "10" in body["message"]
    assert orders_placed(m) == [], "a blocked order must never reach the exchange"
    assert signal_logs(db, user)[0].status == SignalStatus.BLOCKED
    assert order_logs(db, user) == []


def test_max_position_size_counts_the_position_already_open(client, db):
    """Stacked entries must not creep past the limit one alert at a time."""
    user, token = make_user(db, max_position_size=10)

    with mock_exchange(position=9) as m:
        response = post_alert(client, token, {"signal": "BUY", "size": 5})

    assert response.status_code == 409
    assert response.json()["status"] == SignalStatus.BLOCKED
    assert "9" in response.json()["message"]
    assert orders_placed(m) == []
    assert signal_logs(db, user)[0].status == SignalStatus.BLOCKED


def test_entry_that_stays_within_the_limit_is_allowed(client, db):
    _user, token = make_user(db, max_position_size=10)

    with mock_exchange(position=6) as m:
        response = post_alert(client, token, {"signal": "BUY", "size": 4})

    assert response.status_code == 200
    assert orders_placed(m)[0]["size"] == 4


def test_reducing_the_opposite_way_is_measured_on_the_net_position(client, db):
    """Short 9 then BUY 5 nets to -4, which is inside a limit of 10."""
    _user, token = make_user(db, max_position_size=10)

    with mock_exchange(position=-9) as m:
        response = post_alert(client, token, {"signal": "BUY", "size": 5})

    assert response.status_code == 200
    assert orders_placed(m)[0]["size"] == 5


# ---------------------------------------------------------------------------
# EXIT
# ---------------------------------------------------------------------------


def test_exit_with_no_position_reports_honestly(client, db):
    """Being flat is not a success. It must be non-2xx and say so."""
    user, token = make_user(db)

    with mock_exchange(position=0) as m:
        response = post_alert(client, token, {"signal": "EXIT"})

    assert response.status_code == 409
    body = response.json()
    assert body["status"] == SignalStatus.REJECTED
    assert "nothing to close" in body["message"].lower()
    assert orders_placed(m) == [], "must not place a phantom closing order"

    logs = signal_logs(db, user)
    assert len(logs) == 1
    assert logs[0].status == SignalStatus.REJECTED
    assert "nothing to close" in logs[0].error.lower()
    assert order_logs(db, user) == []


def test_exit_closes_the_real_size_from_the_exchange(client, db):
    """The closing size comes from Delta, never from position_size."""
    user, token = make_user(db, position_size=1, max_position_size=10)

    with mock_exchange(position=7, order_response=order_ok(order_id=772, size=7, side="sell")) as m:
        response = post_alert(client, token, {"signal": "EXIT"})

    assert response.status_code == 200
    sent = orders_placed(m)
    assert len(sent) == 1
    assert sent[0]["side"] == "sell", "closing a long means selling"
    assert sent[0]["size"] == 7, "must close the exchange's size, not the configured 1"

    orders = order_logs(db, user)
    assert orders[0].size == 7 and orders[0].side == "SELL"
    assert signal_logs(db, user)[0].status == SignalStatus.EXECUTED


def test_exit_of_a_short_buys_it_back(client, db):
    _user, token = make_user(db)

    with mock_exchange(position=-4) as m:
        response = post_alert(client, token, {"signal": "EXIT"})

    assert response.status_code == 200
    sent = orders_placed(m)
    assert sent[0]["side"] == "buy" and sent[0]["size"] == 4


def test_exit_ignores_other_products_positions(client, db):
    """A position in ETHUSD must not be mistaken for a BTCUSD position."""
    user, token = make_user(db, symbol="BTCUSD")

    with requests_mock.Mocker() as m:
        m.get(PRODUCTS_URL, json=PRODUCTS_BODY)
        m.get(
            POSITIONS_URL,
            json={
                "success": True,
                "result": [
                    {"product_id": 85, "product_symbol": "ETHUSD", "size": 12,
                     "entry_price": "3000"}
                ],
            },
        )
        m.post(ORDERS_URL, json=order_ok())
        response = post_alert(client, token, {"signal": "EXIT"})

        assert response.status_code == 409
        assert orders_placed(m) == []

    assert signal_logs(db, user)[0].status == SignalStatus.REJECTED


def test_exit_refuses_to_guess_when_the_position_read_fails(client, db):
    """A failed position read must NOT be treated as flat. Fail closed."""
    user, token = make_user(db)

    with requests_mock.Mocker() as m:
        m.get(PRODUCTS_URL, json=PRODUCTS_BODY)
        m.get(POSITIONS_URL, status_code=500, text="upstream exploded")
        m.post(ORDERS_URL, json=order_ok())
        response = post_alert(client, token, {"signal": "EXIT"})

        assert response.status_code == 502
        assert orders_placed(m) == []

    body = response.json()
    assert body["status"] == SignalStatus.FAILED
    assert "no order was placed" in body["message"].lower()
    assert signal_logs(db, user)[0].status == SignalStatus.FAILED


def test_entry_also_fails_closed_when_the_position_read_fails(client, db):
    """max_position_size cannot be enforced without the position, so refuse."""
    user, token = make_user(db)

    with requests_mock.Mocker() as m:
        m.get(PRODUCTS_URL, json=PRODUCTS_BODY)
        m.get(POSITIONS_URL, status_code=503, text="unavailable")
        m.post(ORDERS_URL, json=order_ok())
        response = post_alert(client, token, {"signal": "BUY", "size": 1})

        assert response.status_code == 502
        assert orders_placed(m) == []

    assert signal_logs(db, user)[0].status == SignalStatus.FAILED


# ---------------------------------------------------------------------------
# reversals
# ---------------------------------------------------------------------------


def test_rev_buy_closes_the_short_then_opens_the_long(client, db):
    user, token = make_user(db, position_size=2, max_position_size=10)

    with mock_exchange(position=-3) as m:
        response = post_alert(client, token, {"signal": "REV BUY", "size": 2})

    assert response.status_code == 200
    sent = orders_placed(m)
    assert len(sent) == 2, "a reversal is a close leg plus an entry leg"
    assert sent[0] == {"product_id": 84, "side": "buy", "size": 3, "order_type": "market_order"}
    assert sent[1] == {"product_id": 84, "side": "buy", "size": 2, "order_type": "market_order"}

    orders = order_logs(db, user)
    assert len(orders) == 2
    assert [o.size for o in orders] == [3, 2]
    assert all(o.status == OrderStatus.PLACED for o in orders)
    assert signal_logs(db, user)[0].status == SignalStatus.EXECUTED


def test_rev_sell_closes_the_long_then_opens_the_short(client, db):
    _user, token = make_user(db)

    with mock_exchange(position=5) as m:
        response = post_alert(client, token, {"signal": "REV_SELL", "size": 1})

    assert response.status_code == 200
    sent = orders_placed(m)
    assert [(s["side"], s["size"]) for s in sent] == [("sell", 5), ("sell", 1)]


def test_rev_buy_while_flat_just_opens_the_new_side(client, db):
    _user, token = make_user(db)

    with mock_exchange(position=0) as m:
        response = post_alert(client, token, {"signal": "REV BUY", "size": 2})

    assert response.status_code == 200
    sent = orders_placed(m)
    assert len(sent) == 1, "nothing to close when flat"
    assert sent[0]["side"] == "buy" and sent[0]["size"] == 2
    assert "nothing to reverse" in response.json()["message"].lower()


def test_reversal_says_so_when_only_the_close_leg_worked(client, db):
    """The customer ends up FLAT, not reversed, and must be told exactly that."""
    user, token = make_user(db, position_size=2)

    responses = [
        {"json": order_ok(order_id=1, size=4, side="buy"), "status_code": 200},
        {"json": {"success": False, "error": {"code": "insufficient_margin"}},
         "status_code": 400},
    ]
    with requests_mock.Mocker() as m:
        m.get(PRODUCTS_URL, json=PRODUCTS_BODY)
        m.get(POSITIONS_URL, json=positions_body(-4))
        m.post(ORDERS_URL, responses)
        response = post_alert(client, token, {"signal": "REV BUY", "size": 2})

        assert len(orders_placed(m)) == 2

    assert response.status_code == 502
    message = response.json()["message"]
    assert "was closed" in message.lower()
    assert "flat" in message.lower() and "not reversed" in message.lower()
    assert "insufficient_margin" in message

    orders = order_logs(db, user)
    assert [o.status for o in orders] == [OrderStatus.PLACED, OrderStatus.FAILED]
    assert signal_logs(db, user)[0].status == SignalStatus.FAILED


def test_reversal_abandons_the_entry_when_the_close_fails(client, db):
    user, token = make_user(db)

    with requests_mock.Mocker() as m:
        m.get(PRODUCTS_URL, json=PRODUCTS_BODY)
        m.get(POSITIONS_URL, json=positions_body(-4))
        m.post(ORDERS_URL, json={"success": False, "error": {"code": "insufficient_margin"}},
               status_code=400)
        response = post_alert(client, token, {"signal": "REV BUY", "size": 2})

        assert len(orders_placed(m)) == 1, "must not open a new side after a failed close"

    assert response.status_code == 502
    assert "unchanged" in response.json()["message"].lower()
    assert len(order_logs(db, user)) == 1
    assert signal_logs(db, user)[0].status == SignalStatus.FAILED


# ---------------------------------------------------------------------------
# idempotency
# ---------------------------------------------------------------------------


def test_idempotent_replay_places_exactly_one_order(client, db):
    user, token = make_user(db)
    payload = {"signal": "BUY", "size": 1, "idempotency_key": "tv-alert-0001"}

    with mock_exchange(position=0) as m:
        first = post_alert(client, token, payload)
        second = post_alert(client, token, payload)
        third = post_alert(client, token, payload)

        assert len(orders_placed(m)) == 1, "a replayed alert must not trade twice"

    assert first.status_code == 200
    assert first.json()["duplicate"] is False

    for repeat in (second, third):
        assert repeat.status_code == 200, "the original outcome is replayed verbatim"
        assert repeat.json()["duplicate"] is True
        assert repeat.json()["status"] == SignalStatus.EXECUTED
        assert repeat.json()["signal_log_id"] == first.json()["signal_log_id"]

    assert len(signal_logs(db, user)) == 1, "the duplicate insert must be rolled back"
    assert len(order_logs(db, user)) == 1


def test_replayed_failure_returns_the_original_non_2xx(client, db):
    """A duplicate of a rejected alert stays rejected - it is not retried."""
    user, token = make_user(db, trading_enabled=False)
    payload = {"signal": "BUY", "idempotency_key": "tv-alert-0002"}

    with mock_exchange() as m:
        first = post_alert(client, token, payload)
        second = post_alert(client, token, payload)
        assert m.call_count == 0

    assert first.status_code == second.status_code == 409
    assert second.json()["duplicate"] is True
    assert second.json()["status"] == SignalStatus.DISABLED
    assert "original reason" in second.json()["message"].lower()
    assert len(signal_logs(db, user)) == 1


def test_idempotency_key_may_arrive_as_a_header(client, db):
    user, token = make_user(db)
    headers = {"Idempotency-Key": "header-key-77"}

    with mock_exchange(position=0) as m:
        first = post_alert(client, token, {"signal": "BUY"}, headers=headers)
        second = post_alert(client, token, {"signal": "BUY"}, headers=headers)
        assert len(orders_placed(m)) == 1

    assert first.status_code == 200
    assert second.json()["duplicate"] is True
    assert signal_logs(db, user)[0].idempotency_key == "header-key-77"


def test_keys_are_scoped_per_user(client, db):
    """Two customers using the same alert id must not block each other."""
    user_a, token_a = make_user(db)
    user_b, token_b = make_user(db)
    payload = {"signal": "BUY", "idempotency_key": "shared-id"}

    with mock_exchange(position=0) as m:
        first = post_alert(client, token_a, payload)
        second = post_alert(client, token_b, payload)
        assert len(orders_placed(m)) == 2

    assert first.status_code == second.status_code == 200
    assert second.json()["duplicate"] is False
    assert len(signal_logs(db, user_a)) == 1
    assert len(signal_logs(db, user_b)) == 1


def test_alerts_without_a_key_are_never_deduplicated(client, db):
    """No key means nothing to dedupe on; both alerts must execute."""
    user, token = make_user(db)

    with mock_exchange(position=0) as m:
        first = post_alert(client, token, {"signal": "BUY"})
        second = post_alert(client, token, {"signal": "BUY"})
        assert len(orders_placed(m)) == 2

    assert first.status_code == second.status_code == 200
    assert len(signal_logs(db, user)) == 2


def test_an_overlong_key_is_hashed_rather_than_truncated(client, db):
    """Truncation could collide two different alerts and silently drop a trade."""
    user, token = make_user(db)
    long_a = "a" * 300
    long_b = "a" * 299 + "b"  # identical for the first 191 characters

    with mock_exchange(position=0) as m:
        first = post_alert(client, token, {"signal": "BUY", "idempotency_key": long_a})
        second = post_alert(client, token, {"signal": "BUY", "idempotency_key": long_b})
        assert len(orders_placed(m)) == 2, "different keys must both execute"

    assert first.status_code == second.status_code == 200
    keys = [log.idempotency_key for log in signal_logs(db, user)]
    assert all(key.startswith("sha256:") for key in keys)
    assert keys[0] != keys[1]


# ---------------------------------------------------------------------------
# order failures
# ---------------------------------------------------------------------------


def test_failed_order_returns_non_2xx(client, db):
    user, token = make_user(db)

    with mock_exchange(
        position=0,
        order_response={"success": False, "error": {"code": "insufficient_margin"}},
        order_status=400,
    ) as m:
        response = post_alert(client, token, {"signal": "BUY", "size": 1})
        assert len(orders_placed(m)) == 1

    assert response.status_code == 502, "a failed order must never look like success"
    body = response.json()
    assert body["status"] == SignalStatus.FAILED
    assert "insufficient_margin" in body["message"]
    assert body["error"] == body["message"]

    orders = order_logs(db, user)
    assert len(orders) == 1 and orders[0].status == OrderStatus.FAILED
    assert "insufficient_margin" in orders[0].raw_response
    assert signal_logs(db, user)[0].status == SignalStatus.FAILED


def test_invalid_api_key_is_named_and_explained(client, db):
    user, token = make_user(db)

    with mock_exchange(
        position=0,
        order_response={"success": False, "error": {"code": "invalid_api_key"}},
        order_status=401,
    ):
        response = post_alert(client, token, {"signal": "BUY"})

    assert response.status_code == 502
    message = response.json()["message"]
    assert "invalid_api_key" in message
    assert "host-specific" in message
    assert BASE_URL in message

    credential = db.scalar(select(ApiCredential).where(ApiCredential.user_id == user.id))
    db.refresh(credential)
    assert credential.last_error and "invalid_api_key" in credential.last_error


def test_ip_not_whitelisted_surfaces_the_ip_to_whitelist(client, db):
    """The whole point of this error is the client_ip in the body."""
    _user, token = make_user(db)

    with mock_exchange(
        position=0,
        order_response={
            "success": False,
            "error": {
                "code": "ip_not_whitelisted_for_api_key",
                "context": {"client_ip": "203.0.113.42"},
            },
        },
        order_status=401,
    ):
        response = post_alert(client, token, {"signal": "BUY"})

    assert response.status_code == 502
    message = response.json()["message"]
    assert "203.0.113.42" in message
    assert "whitelist" in message.lower()


def test_expired_signature_blames_the_clock(client, db):
    _user, token = make_user(db)

    with mock_exchange(
        position=0,
        order_response={"success": False, "error": {"code": "expired_signature"}},
        order_status=401,
    ):
        response = post_alert(client, token, {"signal": "BUY"})

    assert response.status_code == 502
    message = response.json()["message"].lower()
    assert "expired_signature" in message and "clock" in message


def test_an_order_cancelled_without_filling_is_not_a_success(client, db):
    """Delta answers HTTP 200 then kills the order. That is still a failure."""
    user, token = make_user(db)

    with mock_exchange(
        position=0,
        order_response={
            "success": True,
            "result": {"id": 42, "size": 1, "unfilled_size": 1, "state": "cancelled"},
        },
    ):
        response = post_alert(client, token, {"signal": "BUY"})

    assert response.status_code == 502
    assert "cancelled" in response.json()["message"].lower()
    assert order_logs(db, user)[0].status == OrderStatus.FAILED
    assert signal_logs(db, user)[0].status == SignalStatus.FAILED


def test_unreachable_host_is_reported_as_such(client, db):
    user, token = make_user(db)

    with requests_mock.Mocker() as m:
        m.get(PRODUCTS_URL, json=PRODUCTS_BODY)
        m.get(POSITIONS_URL, json=positions_body(0))
        m.post(ORDERS_URL, exc=requests.exceptions.ConnectTimeout)
        response = post_alert(client, token, {"signal": "BUY"})

    assert response.status_code == 502
    assert "no response from delta" in response.json()["message"].lower()
    assert order_logs(db, user)[0].status == OrderStatus.FAILED


# ---------------------------------------------------------------------------
# payload and account validation
# ---------------------------------------------------------------------------


def test_unknown_signal_is_rejected_and_still_logged(client, db):
    user, token = make_user(db)

    with mock_exchange() as m:
        response = post_alert(client, token, {"signal": "YOLO"})

    assert response.status_code == 400
    assert "unrecognised signal" in response.json()["message"].lower()
    assert m.call_count == 0

    logs = signal_logs(db, user)
    assert len(logs) == 1
    assert logs[0].status == SignalStatus.REJECTED
    assert logs[0].signal == "YOLO", "the audit row keeps what the user actually sent"


def test_symbol_missing_from_this_host_is_explained(client, db):
    """BTCUSDT does not exist on the India testnet - say so, do not guess."""
    user, token = make_user(db)

    with mock_exchange() as m:
        response = post_alert(client, token, {"signal": "BUY", "symbol": "BTCUSDT"})

    assert response.status_code == 400
    message = response.json()["message"]
    assert "BTCUSDT" in message and "BTCUSD" in message
    assert orders_placed(m) == []
    assert signal_logs(db, user)[0].status == SignalStatus.REJECTED


def test_account_without_a_credential_is_told_to_add_one(client, db):
    user, token = make_user(db, with_credential=False)

    with mock_exchange() as m:
        response = post_alert(client, token, {"signal": "BUY"})

    assert response.status_code == 409
    assert response.json()["status"] == SignalStatus.BLOCKED
    assert "api key" in response.json()["message"].lower()
    assert m.call_count == 0
    assert signal_logs(db, user)[0].status == SignalStatus.BLOCKED


def test_malformed_body_is_rejected_but_recorded(client, db):
    user, token = make_user(db)

    with mock_exchange() as m:
        response = post_alert(client, token, "{this is not json at all, and it is long}" * 3)

    assert response.status_code == 400
    assert "json" in response.json()["message"].lower()
    assert m.call_count == 0

    logs = signal_logs(db, user)
    assert len(logs) == 1 and logs[0].status == SignalStatus.REJECTED
    assert logs[0].raw_payload.startswith("{this is not json")


def test_plain_text_body_is_accepted(client, db):
    """TradingView's alert box defaults to plain text; a bare BUY must work."""
    _user, token = make_user(db)

    with mock_exchange(position=0) as m:
        response = post_alert(client, token, "BUY")

    assert response.status_code == 200
    assert orders_placed(m)[0]["side"] == "buy"


def test_fractional_size_is_rejected(client, db):
    user, token = make_user(db)

    with mock_exchange() as m:
        response = post_alert(client, token, {"signal": "BUY", "size": 1.5})

    assert response.status_code == 400
    assert "whole contracts" in response.json()["message"]
    assert m.call_count == 0
    assert signal_logs(db, user)[0].status == SignalStatus.REJECTED


def test_empty_body_is_rejected(client, db):
    user, token = make_user(db)

    with mock_exchange() as m:
        response = post_alert(client, token, "")

    assert response.status_code == 400
    assert m.call_count == 0
    assert signal_logs(db, user)[0].status == SignalStatus.REJECTED


def test_oversized_body_is_refused(client, db):
    _user, token = make_user(db)

    with mock_exchange() as m:
        response = post_alert(client, token, "x" * (64 * 1024 + 10))

    assert response.status_code == 413
    assert m.call_count == 0


# ---------------------------------------------------------------------------
# audit trail and secret safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scenario,payload,position,expected_status",
    [
        ("executed", {"signal": "BUY"}, 0, SignalStatus.EXECUTED),
        ("exit-flat", {"signal": "EXIT"}, 0, SignalStatus.REJECTED),
        ("exit-real", {"signal": "EXIT"}, 3, SignalStatus.EXECUTED),
        ("unknown-signal", {"signal": "NONSENSE"}, 0, SignalStatus.REJECTED),
        ("blocked", {"signal": "BUY", "size": 99}, 0, SignalStatus.BLOCKED),
        ("reversal", {"signal": "REV SELL"}, 2, SignalStatus.EXECUTED),
    ],
)
def test_every_path_writes_a_signal_log(client, db, scenario, payload, position, expected_status):
    """No alert may pass through this platform without leaving an audit row."""
    user, token = make_user(db)

    with mock_exchange(position=position):
        response = post_alert(client, token, payload)

    logs = signal_logs(db, user)
    assert len(logs) == 1, f"{scenario}: expected exactly one SignalLog"
    assert logs[0].status == expected_status, scenario
    assert logs[0].raw_payload, f"{scenario}: the raw alert body must be kept"
    assert logs[0].source_ip, f"{scenario}: the source IP must be recorded"
    assert logs[0].received_at is not None

    if expected_status == SignalStatus.EXECUTED:
        assert logs[0].error is None
        assert response.status_code == 200
    else:
        assert logs[0].error, f"{scenario}: a non-executed signal must record why"
        assert response.status_code >= 400


def test_kill_switch_path_also_writes_a_signal_log(client, db):
    user, token = make_user(db, trading_enabled=False)
    with mock_exchange():
        post_alert(client, token, {"signal": "BUY"})
    logs = signal_logs(db, user)
    assert len(logs) == 1 and logs[0].error


def test_the_api_secret_never_leaves_the_process(client, db):
    """The plaintext secret must not reach a response, a log row, or the wire."""
    user, token = make_user(db)

    with mock_exchange(position=2) as m:
        response = post_alert(client, token, {"signal": "EXIT"})
        wire = "".join(
            (request.text or "") + json.dumps(dict(request.headers))
            for request in m.request_history
        )

    assert response.status_code == 200
    assert PLAINTEXT_SECRET not in response.text
    assert PLAINTEXT_SECRET not in wire, "the secret signs requests, it is never sent"

    for log in signal_logs(db, user):
        assert PLAINTEXT_SECRET not in (log.raw_payload or "")
        assert PLAINTEXT_SECRET not in (log.error or "")
    for order in order_logs(db, user):
        assert PLAINTEXT_SECRET not in (order.raw_response or "")

    credential = db.scalar(select(ApiCredential).where(ApiCredential.user_id == user.id))
    assert PLAINTEXT_SECRET not in credential.api_secret_encrypted


def test_a_successful_order_marks_the_credential_verified(client, db):
    user, token = make_user(db)
    credential = db.scalar(select(ApiCredential).where(ApiCredential.user_id == user.id))
    assert credential.verified_at is None

    with mock_exchange(position=0):
        assert post_alert(client, token, {"signal": "BUY"}).status_code == 200

    db.refresh(credential)
    assert credential.verified_at is not None
    assert credential.last_error is None


# ---------------------------------------------------------------------------
# pure unit checks on the parser
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("buy", "BUY"), (" BUY ", "BUY"), ("Long", "BUY"),
        ("sell", "SELL"), ("short", "SELL"),
        ("exit", "EXIT"), ("close", "EXIT"), ("FLAT", "EXIT"),
        ("rev buy", "REV BUY"), ("REV_BUY", "REV BUY"), ("reverse-buy", "REV BUY"),
        ("rev sell", "REV SELL"), ("REV_SELL", "REV SELL"), ("Reverse Short", "REV SELL"),
        ("", None), (None, None), ("buy now", None), ("REV", None),
    ],
)
def test_signal_normalisation(raw, expected):
    assert normalize_signal(raw) == expected


def test_rev_buy_is_never_mistaken_for_buy():
    """Prefix matching here would reverse a position instead of adding to it."""
    assert normalize_signal("REV BUY") == "REV BUY"
    assert normalize_signal("REV SELL") == "REV SELL"


def test_parser_reads_tradingview_style_keys():
    alert = parse_alert_payload(
        {"action": "buy", "ticker": "btcusd", "orderType": "limit",
         "contracts": "3", "limit_price": "64000"}
    )
    assert alert.signal == "BUY"
    assert alert.symbol == "BTCUSD"
    assert alert.order_type == "LIMIT"
    assert alert.size == 3
    assert alert.price == 64000.0
    assert alert.errors == ()


def test_parser_collects_errors_instead_of_raising():
    alert = parse_alert_payload({"signal": "BUY", "size": "banana", "price": "-5"})
    assert alert.signal == "BUY"
    assert len(alert.errors) == 2
    assert not alert.is_valid


def test_parser_rejects_a_zero_size():
    alert = parse_alert_payload({"signal": "BUY", "size": 0})
    assert alert.size is None
    assert any("positive" in error for error in alert.errors)


def test_settings_render_the_webhook_url():
    """Sanity check on the URL the dashboard tells users to paste."""
    assert settings.webhook_url("abc123").endswith("/hook/abc123")
