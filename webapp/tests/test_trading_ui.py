"""Tests for the trading console: overview, settings, positions, orders.

Owned by the trading-ui agent. Deliberately self-contained: it configures its
own in-memory database inside the fixture rather than relying on a shared
``conftest.py``, so it passes whether or not one exists and cannot be broken by
another module rebinding the engine between tests.

EVERY outbound HTTP call is mocked with ``requests_mock``. Nothing in this file
can reach a real exchange, and there is no code path here that places an order -
the console screens only ever issue signed GETs.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
import requests
import requests_mock
from fastapi import FastAPI
from starlette.testclient import TestClient

from webapp import dashboard
from webapp.crypto import encrypt_secret
from webapp.db import SessionLocal, configure_engine
from webapp.models import (
    ApiCredential,
    OrderLog,
    OrderStatus,
    SignalLog,
    SignalStatus,
    TradingSettings,
    User,
    utcnow,
)
from webapp.security import create_session_token, hash_password

TESTNET = "https://cdn-ind.testnet.deltaex.org"
LIVE = "https://api.india.delta.exchange"

#: Sentinel plaintext. If this string ever reaches a rendered page, the app is
#: leaking a credential that can move a customer's money.
SECRET_PLAINTEXT = "PLAINTEXT-API-SECRET-MUST-NEVER-BE-RENDERED"

PRODUCTS_OK = {
    "success": True,
    "result": [
        {"id": 84, "symbol": "BTCUSD"},
        {"id": 85, "symbol": "ETHUSD"},
    ],
}
POSITIONS_OK = {
    "success": True,
    "result": [
        {
            "product_id": 84,
            "product_symbol": "BTCUSD",
            "size": 3,
            "entry_price": "64100.5",
            "mark_price": "64250.0",
            "liquidation_price": "51000.0",
            "margin": "12.5",
            "unrealized_pnl": "4.5",
        },
        # Delta leaves zero-size rows behind after a position closes.
        {"product_id": 85, "product_symbol": "ETHUSD", "size": 0},
    ],
}
WALLET_OK = {
    "success": True,
    "result": [{"asset_symbol": "USD", "balance": "1450.25", "available_balance": "1400.00"}],
}


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def app() -> FastAPI:
    """A FastAPI app with only the dashboard router mounted.

    ``main.py`` belongs to another agent; these screens must stand up on their
    own, so the test builds the smallest app that can serve them.
    """
    configure_engine("sqlite://", create_all=True)
    dashboard.clear_exchange_caches()
    application = FastAPI()
    application.include_router(dashboard.router)
    return application


@pytest.fixture
def user_id() -> int:
    with SessionLocal() as db:
        user = User(email="trader@example.test", password_hash=hash_password("Correct-Horse-9!"))
        db.add(user)
        db.commit()
        return user.id


@pytest.fixture
def client(app: FastAPI, user_id: int) -> TestClient:
    with SessionLocal() as db:
        user = db.get(User, user_id)
        token = create_session_token(user.id, user.password_hash)
    test_client = TestClient(app, base_url="http://testserver")
    test_client.cookies.set("algo_session", token)
    return test_client


@pytest.fixture
def anon(app: FastAPI) -> TestClient:
    return TestClient(app, base_url="http://testserver")


def add_credential(user_id: int, base_url: str = TESTNET, verified: bool = True) -> int:
    with SessionLocal() as db:
        credential = ApiCredential(
            user_id=user_id,
            label="Delta key",
            base_url=base_url,
            api_key="uHaG57abcdefghijUSYe",
            api_secret_encrypted=encrypt_secret(SECRET_PLAINTEXT),
            verified_at=utcnow() if verified else None,
        )
        db.add(credential)
        db.commit()
        return credential.id


def get_settings_row(user_id: int) -> TradingSettings:
    with SessionLocal() as db:
        return db.query(TradingSettings).filter_by(user_id=user_id).one()


def mock_exchange(m, host: str = TESTNET, positions=None, wallet=None, products=None) -> None:
    m.get(f"{host}/v2/products", json=PRODUCTS_OK if products is None else products)
    m.get(f"{host}/v2/positions/margined", json=POSITIONS_OK if positions is None else positions)
    m.get(f"{host}/v2/wallet/balances", json=WALLET_OK if wallet is None else wallet)


# ---------------------------------------------------------------------------
# access control
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/settings", "/positions", "/orders"])
def test_console_pages_require_a_session(anon: TestClient, path: str) -> None:
    response = anon.get(path, follow_redirects=False)
    assert response.status_code == 303
    assert "/login" in response.headers["location"]


@pytest.mark.parametrize("path", ["/dashboard", "/settings", "/positions", "/orders"])
def test_console_pages_are_never_cached(client: TestClient, path: str) -> None:
    """Balances and order history must not sit in a proxy or the bfcache."""
    assert "no-store" in client.get(path).headers.get("cache-control", "")


def test_order_history_is_per_tenant(client: TestClient, app: FastAPI, user_id: int) -> None:
    with SessionLocal() as db:
        db.add(SignalLog(user_id=user_id, signal="BUY", symbol="BTCUSD",
                         raw_payload="{}", status=SignalStatus.EXECUTED))
        other = User(email="someone.else@example.test",
                     password_hash=hash_password("Correct-Horse-9!"))
        db.add(other)
        db.commit()
        other_token = create_session_token(other.id, other.password_hash)

    assert "of 1 alerts" in client.get("/orders?view=signals").text

    intruder = TestClient(app, base_url="http://testserver")
    intruder.cookies.set("algo_session", other_token)
    assert "No alerts have arrived yet" in intruder.get("/orders?view=signals").text


# ---------------------------------------------------------------------------
# overview
# ---------------------------------------------------------------------------


def test_new_account_is_told_its_next_step(client: TestClient) -> None:
    body = client.get("/dashboard").text
    assert "Next step" in body
    assert "Store your Delta API key" in body
    assert "TRADING OFF" in body
    # the webhook URL is rendered from WEBAPP_BASE_URL + the user's own token
    assert "/hook/" in body


def test_overview_shows_position_and_counts_once_configured(
    client: TestClient, user_id: int
) -> None:
    add_credential(user_id)
    with SessionLocal() as db:
        settings_row = db.query(TradingSettings).filter_by(user_id=user_id).one_or_none()
        if settings_row is None:
            settings_row = TradingSettings(user_id=user_id)
            db.add(settings_row)
        settings_row.trading_enabled = True
        db.add(SignalLog(user_id=user_id, signal="BUY", symbol="BTCUSD",
                         raw_payload="{}", status=SignalStatus.EXECUTED))
        db.commit()

    with requests_mock.Mocker() as m:
        mock_exchange(m)
        body = client.get("/dashboard").text

    assert "TRADING ON" in body
    assert "LONG" in body and "BTCUSD" in body
    assert "Alerts today" in body
    assert SECRET_PLAINTEXT not in body


# ---------------------------------------------------------------------------
# settings: validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "form, expected",
    [
        ({"symbol": "BTCUSD", "position_size": "0", "order_type": "MARKET",
          "max_position_size": "10"}, "at least 1"),
        ({"symbol": "BTCUSD", "position_size": "50", "order_type": "MARKET",
          "max_position_size": "10"}, "larger than the maximum position size"),
        ({"symbol": "  ", "position_size": "1", "order_type": "MARKET",
          "max_position_size": "10"}, "Symbol is required"),
        ({"symbol": "BTCUSD", "position_size": "x", "order_type": "MARKET",
          "max_position_size": "10"}, "whole number"),
        ({"symbol": "BTCUSD", "position_size": "1", "order_type": "STOP_LOSS",
          "max_position_size": "10"}, "MARKET or LIMIT"),
        ({"symbol": "BTC USD!", "position_size": "1", "order_type": "MARKET",
          "max_position_size": "10"}, "may only contain"),
    ],
)
def test_invalid_settings_are_rejected_with_a_reason(
    client: TestClient, form: dict, expected: str
) -> None:
    response = client.post("/settings", data=form, follow_redirects=False)
    assert response.status_code == 400
    assert expected in response.text


def test_rejected_settings_are_not_persisted_and_keep_what_was_typed(
    client: TestClient, user_id: int
) -> None:
    client.post("/settings", data={"symbol": "ETHUSD", "position_size": "99",
                                   "order_type": "LIMIT", "max_position_size": "5"},
                follow_redirects=False)
    row = get_settings_row(user_id)
    assert (row.symbol, row.position_size, row.max_position_size) == ("BTCUSD", 1, 10)

    # and the form comes back with the user's own input, not the stored row
    response = client.post("/settings", data={"symbol": "ETHUSD", "position_size": "99",
                                              "order_type": "LIMIT", "max_position_size": "5"},
                           follow_redirects=False)
    assert 'value="99"' in response.text


def test_valid_settings_are_saved(client: TestClient, user_id: int) -> None:
    with requests_mock.Mocker() as m:
        mock_exchange(m)
        response = client.post(
            "/settings",
            data={"symbol": "btcusd", "position_size": "3", "order_type": "LIMIT",
                  "max_position_size": "12"},
            follow_redirects=False,
        )
    assert response.status_code == 303
    assert "settings_saved" in response.headers["location"]

    row = get_settings_row(user_id)
    assert row.symbol == "BTCUSD"      # normalised
    assert row.position_size == 3
    assert row.order_type == "LIMIT"
    assert row.max_position_size == 12
    assert row.trading_enabled is False  # saving parameters never arms trading


# ---------------------------------------------------------------------------
# settings: symbol resolution against the exchange
# ---------------------------------------------------------------------------


def test_unknown_symbol_is_saved_but_warned_about_by_name(
    client: TestClient, user_id: int
) -> None:
    """BTCUSDT does not exist on Delta India testnet. Catch it here, not at 3am."""
    with requests_mock.Mocker() as m:
        mock_exchange(m)
        response = client.post(
            "/settings",
            data={"symbol": "BTCUSDT", "position_size": "1", "order_type": "MARKET",
                  "max_position_size": "10"},
            follow_redirects=False,
        )

    assert response.status_code == 200        # rendered inline, not lost in a redirect
    assert "does not list a product called BTCUSDT" in response.text
    assert "BTCUSD" in response.text          # the suggestion
    # stored verbatim: nothing is silently "corrected" behind the user's back
    assert get_settings_row(user_id).symbol == "BTCUSDT"


def test_unreachable_catalogue_warns_without_blocking_the_save(
    client: TestClient, user_id: int
) -> None:
    with requests_mock.Mocker() as m:
        m.get(f"{TESTNET}/v2/products", exc=requests.exceptions.ConnectTimeout)
        response = client.post(
            "/settings",
            data={"symbol": "BTCUSD", "position_size": "2", "order_type": "MARKET",
                  "max_position_size": "10"},
            follow_redirects=False,
        )
    assert response.status_code == 200
    assert "could not confirm" in response.text
    assert get_settings_row(user_id).position_size == 2


def test_known_symbol_check_reports_ok() -> None:
    with requests_mock.Mocker() as m:
        m.get(f"{TESTNET}/v2/products", json=PRODUCTS_OK)
        result = dashboard.check_symbol(TESTNET, "btcusd")
    assert result.known is True
    assert result.kind == "ok"


# ---------------------------------------------------------------------------
# settings: the kill switch
# ---------------------------------------------------------------------------


def test_kill_switch_cannot_be_armed_without_a_credential(
    client: TestClient, user_id: int
) -> None:
    response = client.post("/settings/kill-switch", data={"enable": "1", "next": "/settings"},
                           follow_redirects=False)
    assert "trading_needs_key" in response.headers["location"]
    assert get_settings_row(user_id).trading_enabled is False


def test_kill_switch_arms_and_disarms(client: TestClient, user_id: int) -> None:
    add_credential(user_id)

    response = client.post("/settings/kill-switch", data={"enable": "1", "next": "/settings"},
                           follow_redirects=False)
    assert "trading_on" in response.headers["location"]
    assert get_settings_row(user_id).trading_enabled is True
    assert "TRADING ON" in client.get("/settings").text

    response = client.post("/settings/kill-switch", data={"enable": "0", "next": "/settings"},
                           follow_redirects=False)
    assert "trading_off" in response.headers["location"]
    assert get_settings_row(user_id).trading_enabled is False
    assert "TRADING OFF" in client.get("/settings").text


def test_kill_switch_next_cannot_be_turned_into_an_open_redirect(
    client: TestClient, user_id: int
) -> None:
    add_credential(user_id)
    response = client.post(
        "/settings/kill-switch",
        data={"enable": "1", "next": "https://evil.example/steal"},
        follow_redirects=False,
    )
    assert response.headers["location"].startswith("/settings")


def test_live_host_settings_page_warns_before_arming(client: TestClient, user_id: int) -> None:
    add_credential(user_id, base_url=LIVE)
    body = client.get("/settings").text
    assert "real money" in body
    assert "LIVE Delta host" in body      # the submit confirmation


# ---------------------------------------------------------------------------
# webhook panel
# ---------------------------------------------------------------------------


def test_webhook_panel_renders_url_alert_body_and_copy_button(client: TestClient) -> None:
    body = client.get("/settings").text
    assert "/hook/" in body
    assert 'data-copy="webhook-url"' in body            # plain-JS copy button
    assert "idempotency_key" in body                    # the alert body to paste
    assert "{{strategy.order.action}}" in body          # TradingView's placeholder


def test_alert_body_json_is_valid_json_naming_the_users_symbol() -> None:
    parsed = json.loads(dashboard.alert_body_json("ETHUSD"))
    assert parsed["symbol"] == "ETHUSD"
    assert parsed["signal"] == "{{strategy.order.action}}"
    assert parsed["idempotency_key"] == "{{timenow}}"


def test_rotating_the_token_warns_and_invalidates_the_old_url(client: TestClient) -> None:
    before = client.get("/settings").text
    old_token = before.split("/hook/")[1].split('"')[0]

    response = client.post("/webhook/rotate", data={"next": "/settings"},
                           follow_redirects=False)
    assert "webhook_rotated" in response.headers["location"]

    after = client.get("/settings?msg=webhook_rotated").text
    new_token = after.split("/hook/")[1].split('"')[0]
    assert new_token != old_token
    assert "previous URL is dead" in after
    # the page also warns before you do it
    assert "Rotating breaks every existing alert" in after


# ---------------------------------------------------------------------------
# positions
# ---------------------------------------------------------------------------


def test_positions_without_a_credential_explains_the_fix(client: TestClient) -> None:
    response = client.get("/positions")
    assert response.status_code == 200
    assert "No API key stored" in response.text
    assert 'href="/credentials"' in response.text


def test_positions_renders_open_positions_and_balances(
    client: TestClient, user_id: int
) -> None:
    add_credential(user_id)
    with requests_mock.Mocker() as m:
        mock_exchange(m)
        response = client.get("/positions")

    assert response.status_code == 200
    body = response.text
    assert "BTCUSD" in body and "LONG" in body
    assert "64100.5" in body            # entry price
    assert "1450.25" in body            # wallet balance
    assert ">ETHUSD<" not in body       # zero-size row is not an open position
    assert SECRET_PLAINTEXT not in body
    assert "uHaG..." in body            # api key masked, never whole


def test_positions_says_flat_rather_than_showing_nothing(
    client: TestClient, user_id: int
) -> None:
    add_credential(user_id)
    with requests_mock.Mocker() as m:
        mock_exchange(m, positions={"success": True, "result": []})
        body = client.get("/positions").text
    assert "Flat" in body


@pytest.mark.parametrize(
    "code", ["invalid_api_key", "ip_not_whitelisted_for_api_key", "expired_signature"]
)
def test_named_delta_failures_are_surfaced_by_name(
    client: TestClient, user_id: int, code: str
) -> None:
    add_credential(user_id)
    with requests_mock.Mocker() as m:
        m.get(f"{TESTNET}/v2/positions/margined", status_code=401,
              json={"success": False, "error": {"code": code}})
        m.get(f"{TESTNET}/v2/wallet/balances", status_code=401,
              json={"success": False, "error": {"code": code}})
        response = client.get("/positions")

    assert response.status_code == 200       # a broken key is not a 500
    assert code in response.text


def test_ip_whitelist_failure_shows_the_ip_delta_reported(
    client: TestClient, user_id: int
) -> None:
    credential_id = add_credential(user_id)
    with requests_mock.Mocker() as m:
        m.get(f"{TESTNET}/v2/positions/margined", status_code=401,
              json={"success": False, "error": {
                  "code": "ip_not_whitelisted_for_api_key",
                  "context": {"client_ip": "203.0.113.77"}}})
        m.get(f"{TESTNET}/v2/wallet/balances", status_code=401, json={"success": False})
        body = client.get("/positions").text

    assert "203.0.113.77" in body
    # a key Delta just rejected must not keep a green tick
    with SessionLocal() as db:
        credential = db.get(ApiCredential, credential_id)
        assert credential.verified_at is None
        assert "ip_not_whitelisted" in (credential.last_error or "")


def test_network_failure_does_not_revoke_the_verified_tick(
    client: TestClient, user_id: int
) -> None:
    """A timeout says nothing about the key, so it must not clear verified_at."""
    credential_id = add_credential(user_id, verified=True)
    with requests_mock.Mocker() as m:
        m.get(f"{TESTNET}/v2/positions/margined", exc=requests.exceptions.ConnectionError)
        body = client.get("/positions").text

    assert "Could not reach Delta" in body
    with SessionLocal() as db:
        assert db.get(ApiCredential, credential_id).verified_at is not None


def test_wallet_failure_alone_still_shows_positions(client: TestClient, user_id: int) -> None:
    add_credential(user_id)
    with requests_mock.Mocker() as m:
        m.get(f"{TESTNET}/v2/positions/margined", json=POSITIONS_OK)
        m.get(f"{TESTNET}/v2/wallet/balances", status_code=500, json={"success": False})
        body = client.get("/positions").text

    assert "64100.5" in body
    assert "specific to the wallet endpoint" in body


# ---------------------------------------------------------------------------
# orders: the audit trail
# ---------------------------------------------------------------------------


def seed_history(user_id: int, executed: int = 30) -> None:
    base = utcnow()
    with SessionLocal() as db:
        for i in range(executed):
            signal = SignalLog(
                user_id=user_id,
                received_at=base - timedelta(minutes=i),
                source_ip="52.89.214.238",
                raw_payload='{"signal": "BUY", "symbol": "BTCUSD"}',
                signal="BUY",
                symbol="BTCUSD",
                idempotency_key=f"ok-{i}",
                status=SignalStatus.EXECUTED,
            )
            db.add(signal)
            db.flush()
            db.add(OrderLog(
                user_id=user_id, signal_log_id=signal.id, exchange_order_id=f"77{i}",
                side="BUY", order_type="MARKET", size=3, status=OrderStatus.PLACED,
                raw_response='{"success": true}',
                created_at=base - timedelta(minutes=i),
            ))

        failed = SignalLog(
            user_id=user_id, received_at=base, source_ip="1.2.3.4",
            raw_payload='{"signal":"BUY","symbol":"BTCUSDT"}',
            signal="BUY", symbol="BTCUSDT", idempotency_key="bad-1",
            status=SignalStatus.FAILED,
            error="Delta rejected the order: invalid product symbol BTCUSDT",
        )
        db.add(failed)
        db.add(SignalLog(user_id=user_id, received_at=base, raw_payload="{}", signal="BUY",
                         symbol="BTCUSD", idempotency_key="dis-1",
                         status=SignalStatus.DISABLED,
                         error="Trading is disabled for this account."))
        db.add(SignalLog(user_id=user_id, received_at=base, raw_payload="{}", signal="BUY",
                         symbol="BTCUSD", idempotency_key="blk-1",
                         status=SignalStatus.BLOCKED,
                         error="Order of 40 units would breach max_position_size 12."))
        db.add(SignalLog(user_id=user_id, received_at=base, raw_payload="not json at all",
                         idempotency_key=None, status=SignalStatus.REJECTED,
                         error="Payload was not valid JSON."))
        db.flush()
        db.add(OrderLog(user_id=user_id, signal_log_id=failed.id, side="BUY",
                        order_type="MARKET", size=3, status=OrderStatus.FAILED,
                        raw_response='{"success": false, "error": {"code": "invalid_product"}}',
                        created_at=base))
        db.commit()


def test_empty_log_tells_the_user_what_to_do(client: TestClient) -> None:
    assert "No orders have been placed yet" in client.get("/orders").text
    body = client.get("/orders?view=signals").text
    assert "No alerts have arrived yet" in body
    # (the sentence wraps in the template, so match a line-safe fragment)
    assert "TradingView never reached this" in body


def test_orders_are_paginated_newest_first(client: TestClient, user_id: int) -> None:
    seed_history(user_id)
    first = client.get("/orders")
    assert first.status_code == 200
    assert f"of {31} orders" in first.text
    assert f"Page 1 of 2" in first.text

    second = client.get("/orders?page=2")
    assert "Page 2 of 2" in second.text


@pytest.mark.parametrize("page", ["abc", "-4", "0", "999999", ""])
def test_hand_edited_page_numbers_never_error(
    client: TestClient, user_id: int, page: str
) -> None:
    seed_history(user_id, executed=3)
    assert client.get(f"/orders?page={page}").status_code == 200


def test_failures_are_legible_not_hidden(client: TestClient, user_id: int) -> None:
    seed_history(user_id, executed=1)
    body = client.get("/orders?view=signals&only=problems").text

    # the exact reason for every alert that did not trade
    assert "invalid product symbol BTCUSDT" in body
    assert "Trading is disabled for this account." in body
    assert "breach max_position_size" in body
    assert "Payload was not valid JSON." in body
    # and the vocabulary is explained rather than assumed
    assert "What each outcome means" in body


def test_signal_rows_show_what_actually_arrived(client: TestClient, user_id: int) -> None:
    seed_history(user_id, executed=1)
    body = client.get("/orders?view=signals").text
    assert "not json at all" in body            # the raw payload, untouched
    assert "52.89.214.238" in body              # who sent it
    assert "Idempotency key" in body


def test_failed_orders_expose_the_exchange_response(client: TestClient, user_id: int) -> None:
    seed_history(user_id, executed=1)
    body = client.get("/orders?only=problems").text
    assert "of 1 orders" in body
    assert "invalid_product" in body
    assert "row-bad" in body                    # visually distinct, not a quiet row


def test_problem_filter_narrows_both_views(client: TestClient, user_id: int) -> None:
    seed_history(user_id, executed=5)
    assert "of 4 alerts" in client.get("/orders?view=signals&only=problems").text
    assert "of 1 orders" in client.get("/orders?only=problems").text
    assert "of 9 alerts" in client.get("/orders?view=signals").text


def test_orders_page_survives_a_deleted_signal_link(client: TestClient, user_id: int) -> None:
    """OrderLog.signal_log_id is ON DELETE SET NULL - the row must still render."""
    with SessionLocal() as db:
        db.add(OrderLog(user_id=user_id, signal_log_id=None, side="SELL",
                        order_type="LIMIT", size=2, price=64000.0,
                        status=OrderStatus.PLACED, raw_response='{"success": true}'))
        db.commit()
    body = client.get("/orders").text
    assert "No linked alert" in body
    assert "64000" in body


# ---------------------------------------------------------------------------
# formatting helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [(None, "—"), ("", "—"), (3, "3"), (3.0, "3"), ("0.10000000", "0.1"), ("abc", "abc")],
)
def test_fmt_number_strips_exchange_float_noise(value, expected) -> None:
    assert dashboard.fmt_number(value) == expected


def test_fmt_json_pretty_prints_but_passes_through_non_json() -> None:
    assert dashboard.fmt_json('{"b":1,"a":2}') == '{\n  "a": 2,\n  "b": 1\n}'
    assert dashboard.fmt_json("not json") == "not json"
    assert dashboard.fmt_json(None) == ""


def test_validate_settings_form_is_pure_and_normalises() -> None:
    cleaned, errors = dashboard.validate_settings_form(" btcusd ", "2", "limit", "10")
    assert errors == []
    assert cleaned == {"symbol": "BTCUSD", "position_size": 2,
                       "order_type": "LIMIT", "max_position_size": 10}

    cleaned, errors = dashboard.validate_settings_form("BTCUSD", "11", "MARKET", "10")
    assert cleaned is None
    assert any("larger than the maximum" in message for message in errors)
