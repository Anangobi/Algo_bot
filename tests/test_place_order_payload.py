"""
Regression tests for the order payload wire format.

Delta rejects the internal BUY/SELL + LIMIT/MARKET vocabulary with:
    bad_schema: Allowed values are buy,sell / limit_order,market_order
and it expects "limit_price" (a string), not "price". This failed silently -
_make_request returns None on error, so the webhook still answered
{"status": "ok", ..., "response": null} while placing nothing.
"""
import json

import pytest
import requests_mock

from delta_exchange_api import DeltaExchangeAPI


@pytest.fixture
def api():
    return DeltaExchangeAPI("key", "secret", base_url="https://example.test")


def _sent_body(m):
    return json.loads(m.request_history[0].text)


def test_market_buy_uses_delta_wire_values(api):
    with requests_mock.Mocker() as m:
        m.post("https://example.test/v2/orders", json={"success": True, "result": {}})
        api.place_order(product_id=84, side="BUY", size=1, order_type="MARKET")
        body = _sent_body(m)

    assert body["side"] == "buy"
    assert body["order_type"] == "market_order"
    assert body["product_id"] == 84
    assert body["size"] == 1
    # market orders must not carry a price
    assert "limit_price" not in body
    assert "price" not in body


def test_limit_sell_sends_limit_price_as_string(api):
    with requests_mock.Mocker() as m:
        m.post("https://example.test/v2/orders", json={"success": True, "result": {}})
        api.place_order(product_id=84, side="SELL", size=2, price=64000, order_type="LIMIT")
        body = _sent_body(m)

    assert body["side"] == "sell"
    assert body["order_type"] == "limit_order"
    assert body["limit_price"] == "64000"
    assert isinstance(body["limit_price"], str)
    # the old, rejected key name must be gone
    assert "price" not in body


def test_limit_order_without_price_is_refused(api):
    with requests_mock.Mocker() as m:
        m.post("https://example.test/v2/orders", json={"success": True, "result": {}})
        assert api.place_order(product_id=84, side="BUY", size=1, order_type="LIMIT") is None
        assert m.call_count == 0


@pytest.mark.parametrize("bad_side", ["LONG", "b", "", "buy_now"])
def test_invalid_side_is_refused_before_sending(api, bad_side):
    with requests_mock.Mocker() as m:
        m.post("https://example.test/v2/orders", json={"success": True, "result": {}})
        assert api.place_order(product_id=84, side=bad_side, size=1, order_type="MARKET") is None
        assert m.call_count == 0


@pytest.mark.parametrize("bad_type", ["STOP", "market order", ""])
def test_invalid_order_type_is_refused_before_sending(api, bad_type):
    with requests_mock.Mocker() as m:
        m.post("https://example.test/v2/orders", json={"success": True, "result": {}})
        assert api.place_order(product_id=84, side="BUY", size=1, order_type=bad_type) is None
        assert m.call_count == 0


def test_delta_native_enum_names_are_accepted(api):
    """Callers may already pass Delta's own names."""
    with requests_mock.Mocker() as m:
        m.post("https://example.test/v2/orders", json={"success": True, "result": {}})
        api.place_order(product_id=84, side="buy", size=1, order_type="market_order")
        body = _sent_body(m)

    assert body["side"] == "buy"
    assert body["order_type"] == "market_order"


def test_auth_headers_use_delta_names_and_second_timestamps(api):
    with requests_mock.Mocker() as m:
        m.post("https://example.test/v2/orders", json={"success": True, "result": {}})
        api.place_order(product_id=84, side="BUY", size=1, order_type="MARKET")
        headers = m.request_history[0].headers

    assert "api-key" in headers and headers["api-key"] == "key"
    assert "signature" in headers
    assert "User-Agent" in headers
    # seconds, not milliseconds - ms is rejected as expired_signature
    assert len(headers["timestamp"]) == 10
