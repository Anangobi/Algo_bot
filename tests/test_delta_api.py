import hmac
import hashlib
import json
import pytest
from delta_exchange_api import DeltaExchangeAPI


def _expected(message):
    return hmac.new(b"secret", message.encode(), hashlib.sha256).hexdigest()


def test_generate_signature_body_timestamp():
    api = DeltaExchangeAPI("key", "secret", signing_mode="body_timestamp")
    request_body = json.dumps({"a": 1})
    timestamp = "1234567890"
    signature = api._generate_signature("POST", "/v2/orders", request_body, timestamp)
    assert signature == _expected(f"{request_body}{timestamp}")


def test_generate_signature_delta_v2_is_default():
    """Delta v2: method + timestamp + path + query + body, timestamp in seconds."""
    api = DeltaExchangeAPI("key", "secret")
    assert api.signing_mode == "delta_v2"
    body = json.dumps({"a": 1}, separators=(',', ':'))
    timestamp = "1234567890"
    signature = api._generate_signature("POST", "/v2/orders", body, timestamp)
    assert signature == _expected(f"POST{timestamp}/v2/orders{body}")


def test_generate_signature_delta_v2_includes_query_string():
    api = DeltaExchangeAPI("key", "secret")
    timestamp = "1234567890"
    signature = api._generate_signature(
        "GET", "/v2/products", "", timestamp, "?symbol=BTCUSD"
    )
    assert signature == _expected(f"GET{timestamp}/v2/products?symbol=BTCUSD")


@pytest.mark.parametrize("mode,message_template", [
    ("path_body_timestamp", "{endpoint}{body}{timestamp}"),
    ("method_path_body_timestamp", "{method}{endpoint}{body}{timestamp}"),
])
def test_generate_signature_other_modes(mode, message_template):
    api = DeltaExchangeAPI("key", "secret", signing_mode=mode)
    body = json.dumps({"a": 1})
    timestamp = "1234567890"
    signature = api._generate_signature("post", "/v2/orders", body, timestamp)
    expected_message = message_template.format(
        method="POST", endpoint="/v2/orders", body=body, timestamp=timestamp
    )
    assert signature == _expected(expected_message)


def test_get_product_by_symbol_monkeypatch(monkeypatch):
    sample = {
        'result': [
            {'symbol': 'BTCUSD', 'id': 123},
            {'symbol': 'ETHUSD', 'id': 456},
            {'symbol': 'BTCUSD.P', 'id': 789}
        ]
    }

    def fake_get_products(self):
        return sample

    monkeypatch.setattr(DeltaExchangeAPI, "get_products", fake_get_products, raising=False)
    api = DeltaExchangeAPI("k", "s")
    prod = api.get_product_by_symbol("BTCUSD.P")
    assert prod and prod['id'] == 789
