"""Integration tests for the app as it actually ships.

WHY THIS FILE EXISTS
--------------------
Every other test in this repo builds its own throwaway ``FastAPI()`` and mounts a
single router into it. ``test_execution.py`` says so out loud ("Deliberately does
not import ``webapp.main``"), and ``test_trading_ui.py`` does the same. That was
the right call while four agents were writing four files in parallel - but it
means the object that is actually served, ``webapp.main.app``, was never imported
by a single test, and 19 of its 31 routes had no coverage at all.

So this module does the opposite of the others on purpose: it imports the real
assembled application, exactly as ``uvicorn webapp.main:app`` would, and drives
it over HTTP. If auth, dashboard, hooks and main disagree about a path, a cookie
name, a redirect target or a template context, it fails here and nowhere else.

Every outbound HTTP call is mocked with ``requests_mock``. There is no code path
in this file that can reach a real exchange, and the only order-placing test
asserts against a mocked ``POST /v2/orders``.
"""

from __future__ import annotations

import importlib
import json
from contextlib import contextmanager

import pytest
import requests_mock
from starlette.testclient import TestClient

from webapp import auth, dashboard
from webapp.crypto import encrypt_secret
from webapp.db import SessionLocal, configure_engine
from webapp.main import RouteInfo, app as real_app, iter_routes, route_paths
from webapp.models import (
    ApiCredential,
    OrderLog,
    SignalLog,
    SignalStatus,
    TradingSettings,
    User,
    WebhookToken,
)

TESTNET = "https://cdn-ind.testnet.deltaex.org"
PRODUCTS_URL = f"{TESTNET}/v2/products"
POSITIONS_URL = f"{TESTNET}/v2/positions/margined"
ORDERS_URL = f"{TESTNET}/v2/orders"
WALLET_URL = f"{TESTNET}/v2/wallet/balances"

PASSWORD = "Correct-Horse-Battery-9!"

#: If this string ever reaches a rendered page or a log line, the app is leaking
#: a credential that can move a customer's money.
PLAINTEXT_SECRET = "super-secret-delta-api-secret-value-do-not-leak"


# ===========================================================================
# THE ROUTE CONTRACT
# ===========================================================================
#
# One line per route the assembled app must serve, reconciled against what each
# feature agent reported building. This is the regression guard: delete a route,
# rename a handler, or forget to include a router in main.py, and this fails
# with a readable diff instead of a 404 in production.
#
# ``/docs``, ``/docs/oauth2-redirect`` and ``/openapi.json`` are deliberately
# absent - main.py registers them only when settings.debug is on, so they are
# environment-dependent and asserted separately.

#: (path, method, handler name, which agent claimed it)
EXPECTED_ROUTES: tuple[tuple[str, str, str, str], ...] = (
    # --- auth.py (auth-ui agent) -------------------------------------------
    ("/login", "GET", "login_form", "auth-ui"),
    ("/login", "POST", "login_submit", "auth-ui"),
    ("/register", "GET", "register_form", "auth-ui"),
    ("/register", "POST", "register_submit", "auth-ui"),
    ("/logout", "GET", "logout_link", "auth-ui"),
    ("/logout", "POST", "logout", "auth-ui"),
    # --- dashboard.py SECTION 1 (credentials-ui agent) ---------------------
    ("/credentials", "GET", "credentials_page", "credentials-ui"),
    ("/credentials", "POST", "save_credential", "credentials-ui"),
    ("/credentials/verify", "POST", "verify_credential_route", "credentials-ui"),
    ("/credentials/delete", "POST", "delete_credential", "credentials-ui"),
    ("/account", "GET", "account_page", "credentials-ui"),
    ("/account/password", "POST", "change_password", "credentials-ui"),
    ("/account/deactivate", "POST", "deactivate_account", "credentials-ui"),
    ("/account/delete", "POST", "delete_account", "credentials-ui"),
    # --- dashboard.py SECTION 2 (trading-ui agent) -------------------------
    ("/", "GET", "root_page", "trading-ui"),
    ("/dashboard", "GET", "dashboard_page", "trading-ui"),
    ("/settings", "GET", "settings_page", "trading-ui"),
    ("/settings", "POST", "save_settings", "trading-ui"),
    ("/settings/kill-switch", "POST", "toggle_kill_switch", "trading-ui"),
    ("/webhook/rotate", "POST", "rotate_webhook", "trading-ui"),
    ("/positions", "GET", "positions_page", "trading-ui"),
    ("/orders", "GET", "orders_page", "trading-ui"),
    # --- hooks.py (execution agent) ----------------------------------------
    ("/hook/{token}", "POST", "receive_webhook", "execution"),
    ("/hook/{token}", "GET", "webhook_wrong_method", "execution"),
    # --- main.py (shell-ui agent) ------------------------------------------
    ("/health", "GET", "health", "shell-ui"),
    ("/healthz", "GET", "health", "shell-ui"),
    ("/favicon.ico", "GET", "favicon", "shell-ui"),
)

#: Paths that must refuse an anonymous caller. Everything a signed-out stranger
#: could otherwise use to read or change a customer's trading configuration.
PRIVATE_PATHS: tuple[tuple[str, str], ...] = (
    ("GET", "/dashboard"),
    ("GET", "/settings"),
    ("GET", "/positions"),
    ("GET", "/orders"),
    ("GET", "/credentials"),
    ("GET", "/account"),
    ("POST", "/settings"),
    ("POST", "/settings/kill-switch"),
    ("POST", "/webhook/rotate"),
    ("POST", "/credentials"),
    ("POST", "/credentials/verify"),
    ("POST", "/credentials/delete"),
    ("POST", "/account/password"),
    ("POST", "/account/deactivate"),
    ("POST", "/account/delete"),
)

#: Reachable without a session. ``/`` is the marketing/landing route.
PUBLIC_PATHS = ("/", "/login", "/register", "/health", "/healthz", "/favicon.ico")


# ===========================================================================
# fixtures
# ===========================================================================


@pytest.fixture
def client() -> TestClient:
    """A TestClient over the REAL assembled app, on a fresh in-memory database.

    ``webapp.main.app`` is a module-level singleton, so process-wide state has to
    be reset per test: the engine (or tests share rows) and auth.py's in-process
    login/registration throttles (or the 10-registrations-per-hour limiter
    starts failing tests halfway through the file for reasons that look nothing
    like a rate limit).
    """
    configure_engine("sqlite://", create_all=True)
    auth.reset_throttles()
    dashboard.clear_exchange_caches()
    with TestClient(real_app, base_url="http://testserver", follow_redirects=False) as test_client:
        yield test_client


def register(client: TestClient, email: str = "trader@example.com") -> str:
    """Create an account through the real registration form. Returns the email."""
    response = client.post(
        "/register",
        data={"email": email, "password": PASSWORD, "password_confirm": PASSWORD},
    )
    assert response.status_code == 303, (
        f"registration failed with {response.status_code}; "
        "the assembled app cannot create an account"
    )
    return email


@pytest.fixture
def signed_in(client: TestClient) -> TestClient:
    """A client with a live session, created the way a real customer would."""
    register(client)
    return client


def current_user_id() -> int:
    with SessionLocal() as db:
        user = db.query(User).one()
        return user.id


def add_credential(user_id: int, base_url: str = TESTNET) -> None:
    with SessionLocal() as db:
        db.add(
            ApiCredential(
                user_id=user_id,
                label="Delta testnet",
                base_url=base_url,
                api_key="uHaG57integrationUSYe",
                api_secret_encrypted=encrypt_secret(PLAINTEXT_SECRET),
            )
        )
        db.commit()


def arm_trading(user_id: int, **overrides) -> str:
    """Turn the kill switch on and return the user's webhook token."""
    with SessionLocal() as db:
        settings_row = db.query(TradingSettings).filter_by(user_id=user_id).one()
        settings_row.trading_enabled = True
        for key, value in overrides.items():
            setattr(settings_row, key, value)
        token_row = db.query(WebhookToken).filter_by(user_id=user_id).one()
        db.commit()
        return token_row.token


@contextmanager
def mock_exchange(*, position: int = 0, order_response=None, order_status: int = 200):
    """Mock every Delta endpoint the app can touch. Nothing else is reachable."""
    ok_order = {
        "success": True,
        "result": {
            "id": 900123,
            "product_id": 84,
            "size": 1,
            "unfilled_size": 0,
            "side": "buy",
            "state": "closed",
            "order_type": "market_order",
            "average_fill_price": "64000.0",
        },
    }
    positions = (
        {"success": True, "result": []}
        if position == 0
        else {
            "success": True,
            "result": [
                {
                    "product_id": 84,
                    "product_symbol": "BTCUSD",
                    "size": position,
                    "entry_price": "63000.0",
                    "margin": "120.5",
                }
            ],
        }
    )
    with requests_mock.Mocker() as mock:
        mock.get(
            PRODUCTS_URL,
            json={
                "success": True,
                "result": [
                    {"id": 84, "symbol": "BTCUSD", "state": "live"},
                    {"id": 85, "symbol": "ETHUSD", "state": "live"},
                ],
            },
        )
        mock.get(POSITIONS_URL, json=positions)
        mock.get(
            WALLET_URL,
            json={"success": True, "result": [{"asset_symbol": "USD", "balance": "1450.25"}]},
        )
        mock.post(
            ORDERS_URL,
            json=ok_order if order_response is None else order_response,
            status_code=order_status,
        )
        yield mock


def orders_placed(mock) -> list[dict]:
    return [
        json.loads(request.text)
        for request in mock.request_history
        if request.method == "POST" and request.path.rstrip("/") == "/v2/orders"
    ]


# ===========================================================================
# 1. the route contract
# ===========================================================================


def test_the_assembled_app_serves_every_route_its_authors_claimed():
    """Reconciles main.py's real route table against every agent's report."""
    actual = {
        (route.path, method)
        for route in iter_routes(real_app)
        for method in (route.methods or ("",))
    }
    missing = [
        f"{method} {path}  (claimed by {owner}, handler {handler})"
        for path, method, handler, owner in EXPECTED_ROUTES
        if (path, method) not in actual
    ]
    assert not missing, "routes claimed by an agent but NOT served:\n  " + "\n  ".join(missing)


def test_route_handler_names_match_what_was_reported():
    """A renamed handler is a silently broken template link or url_for()."""
    by_key = {
        (route.path, method): route.name
        for route in iter_routes(real_app)
        for method in (route.methods or ("",))
    }
    wrong = [
        f"{method} {path}: expected handler {handler!r}, found {by_key[(path, method)]!r}"
        for path, method, handler, _ in EXPECTED_ROUTES
        if by_key.get((path, method)) != handler
    ]
    assert not wrong, "\n  ".join(wrong)


def test_no_unexpected_route_appeared():
    """New routes are fine, but they must be declared here so they get reviewed.

    A trading platform should not grow an endpoint nobody wrote down.
    """
    declared = {path for path, _, _, _ in EXPECTED_ROUTES}
    # Environment-dependent extras main.py documents and this suite asserts elsewhere.
    declared |= {"/static", "/docs", "/docs/oauth2-redirect", "/openapi.json"}
    surprises = sorted(set(route_paths(real_app)) - declared)
    assert not surprises, f"undeclared routes served by the app: {surprises}"


def test_all_three_routers_mounted_cleanly():
    """main.py degrades instead of crashing when a router fails; catch that."""
    assert real_app.state.router_errors == [], (
        "a router failed to import, so its routes are silently missing: "
        f"{real_app.state.router_errors}"
    )


def test_static_files_are_mounted():
    mounts = [route for route in iter_routes(real_app) if route.kind == "Mount"]
    assert any(route.path == "/static" for route in mounts), (
        "/static is not mounted; every page loses its stylesheet"
    )


# ===========================================================================
# 2. the route-introspection helper
# ===========================================================================
#
# FastAPI 0.141 stopped flattening included routers into ``app.routes``. The
# historical idiom ``[r.path for r in app.routes]`` now raises AttributeError,
# and the "defensive" version silently reports 10 routes instead of 31.


def test_naive_app_routes_iteration_is_the_trap_iter_routes_exists_to_avoid():
    naive = [route for route in real_app.routes if hasattr(route, "path")]
    assert len(naive) < len(iter_routes(real_app)), (
        "app.routes appears flat on this FastAPI version; iter_routes is still "
        "correct, but the docstring explaining why it exists is now stale"
    )


def test_iter_routes_returns_structured_records():
    routes = iter_routes(real_app)
    assert routes and all(isinstance(route, RouteInfo) for route in routes)
    login = next(r for r in routes if r.path == "/login" and "POST" in r.methods)
    assert login.name == "login_submit"
    assert str(login) == "POST /login"


def test_route_paths_is_sorted_and_deduplicated():
    paths = route_paths(real_app)
    assert paths == sorted(set(paths))
    assert "/hook/{token}" in paths  # both GET and POST collapse to one entry


def test_iter_routes_defaults_to_the_module_level_app():
    assert iter_routes() == iter_routes(real_app)


# ===========================================================================
# 3. service routes
# ===========================================================================


def test_health_returns_exactly_status_ok(client: TestClient):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_healthz_is_an_alias(client: TestClient):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_health_reports_degraded_when_the_database_is_gone(client: TestClient):
    from webapp import db as db_module

    db_module.engine.dispose()
    configure_engine("sqlite:///file:integration-missing?mode=ro&uri=true")
    try:
        response = client.get("/health")
        assert response.status_code == 503, "a broken instance must leave the LB pool"
        body = response.json()
        assert body["status"] == "degraded"
        assert body["problems"]
    finally:
        configure_engine("sqlite://", create_all=True)


def test_favicon_is_a_quiet_204(client: TestClient):
    assert client.get("/favicon.ico").status_code == 204


def test_stylesheet_is_served_and_has_no_external_references(client: TestClient):
    response = client.get("/static/app.css")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    body = response.text
    for forbidden in ("http://", "https://", "@import"):
        assert forbidden not in body, (
            f"app.css references {forbidden!r}; the app must render offline and "
            "under a strict CSP"
        )


def test_unknown_url_gets_a_readable_html_page_not_a_json_blob(client: TestClient):
    response = client.get("/definitely-not-a-page")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")


def test_webhook_errors_stay_json_because_tradingview_logs_the_body(client: TestClient):
    response = client.post("/hook/not-a-real-token", json={"signal": "BUY"})
    assert response.status_code == 404, "a bad token must be visible in the alert log"
    assert response.headers["content-type"].startswith("application/json")
    assert "message" in response.json()


def test_baseline_security_headers_are_present(client: TestClient):
    headers = client.get("/login").headers
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"
    assert "referrer-policy" in headers
    assert "content-security-policy" in headers


# ===========================================================================
# 4. authentication, on the assembled app
# ===========================================================================


def test_register_login_logout_round_trip(client: TestClient):
    response = client.post(
        "/register",
        data={
            "email": "Trader@Example.COM",
            "password": PASSWORD,
            "password_confirm": PASSWORD,
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"
    assert "algo_session" in client.cookies

    with SessionLocal() as db:
        user = db.query(User).one()
        assert user.email == "trader@example.com", "email must be stored lowercased"
        assert PASSWORD not in user.password_hash
        # Registration must build the whole account in one transaction.
        assert db.query(TradingSettings).filter_by(user_id=user.id).count() == 1
        assert db.query(WebhookToken).filter_by(user_id=user.id).count() == 1
        assert (
            db.query(TradingSettings).filter_by(user_id=user.id).one().trading_enabled
            is False
        ), "a brand-new account must not be able to trade"

    assert client.get("/dashboard").status_code == 200

    assert client.post("/logout").status_code == 303
    assert client.get("/dashboard").status_code == 303

    login = client.post("/login", data={"email": "trader@example.com", "password": PASSWORD})
    assert login.status_code == 303
    assert login.headers["location"] == "/dashboard"
    assert client.get("/dashboard").status_code == 200


def test_session_cookie_is_httponly_and_lax(client: TestClient):
    response = client.post(
        "/register",
        data={"email": "cookie@example.com", "password": PASSWORD, "password_confirm": PASSWORD},
    )
    raw = response.headers["set-cookie"].lower()
    assert "httponly" in raw
    assert "samesite=lax" in raw


def test_wrong_password_is_rejected_and_does_not_leak_account_existence(client: TestClient):
    register(client, "known@example.com")
    client.post("/logout")

    wrong = client.post("/login", data={"email": "known@example.com", "password": "wrong-password-x"})
    unknown = client.post("/login", data={"email": "nobody@example.com", "password": "wrong-password-x"})

    assert wrong.status_code == 401
    assert unknown.status_code == 401
    assert wrong.text.replace("known@", "nobody@") == unknown.text, (
        "the two responses differ, which tells an attacker which emails exist"
    )


def test_login_redirects_back_to_the_page_that_demanded_it(client: TestClient):
    gate = client.get("/orders")
    assert gate.status_code == 303
    assert gate.headers["location"] == "/login?next=%2Forders"


def test_next_parameter_cannot_be_turned_into_an_open_redirect(client: TestClient):
    register(client, "redirect@example.com")
    client.post("/logout")
    response = client.post(
        "/login?next=https://evil.example/steal",
        data={"email": "redirect@example.com", "password": PASSWORD},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"


def test_duplicate_registration_is_refused(client: TestClient):
    register(client, "dup@example.com")
    client.post("/logout")
    again = client.post(
        "/register",
        data={"email": "dup@example.com", "password": PASSWORD, "password_confirm": PASSWORD},
    )
    assert again.status_code >= 400
    with SessionLocal() as db:
        assert db.query(User).filter_by(email="dup@example.com").count() == 1


# ===========================================================================
# 5. every private route is actually gated
# ===========================================================================


@pytest.mark.parametrize("method,path", PRIVATE_PATHS)
def test_anonymous_callers_are_bounced_to_login(client: TestClient, method: str, path: str):
    response = client.request(method, path, data={})
    assert response.status_code == 303, f"{method} {path} did not require a session"
    assert response.headers["location"].startswith("/login")


@pytest.mark.parametrize("path", PUBLIC_PATHS)
def test_public_routes_need_no_session(client: TestClient, path: str):
    assert client.get(path).status_code in (200, 204)


@pytest.mark.parametrize(
    "path", ["/", "/dashboard", "/settings", "/positions", "/orders", "/credentials", "/account"]
)
def test_every_console_page_renders_for_a_signed_in_user(signed_in: TestClient, path: str):
    with mock_exchange():
        response = signed_in.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "</html>" in response.text, f"{path} rendered a truncated document"


# ===========================================================================
# 6. credentials and account, on the assembled app
# ===========================================================================


def test_saving_a_credential_encrypts_the_secret_and_never_renders_it(signed_in: TestClient):
    response = signed_in.post(
        "/credentials",
        data={
            "label": "Delta testnet",
            "base_url": TESTNET,
            "api_key": "uHaG57integrationUSYe",
            "api_secret": PLAINTEXT_SECRET,
        },
    )
    assert response.status_code == 303

    with SessionLocal() as db:
        credential = db.query(ApiCredential).one()
        assert credential.base_url == TESTNET
        assert PLAINTEXT_SECRET not in credential.api_secret_encrypted, (
            "the API secret is stored in plaintext"
        )

    # The secret must not come back out of any page the user can reach.
    with mock_exchange():
        for path in ("/credentials", "/account", "/dashboard", "/settings"):
            page = signed_in.get(path)
            assert PLAINTEXT_SECRET not in page.text, f"{path} leaked the API secret"
            assert PLAINTEXT_SECRET[:12] not in page.text, f"{path} leaked a secret prefix"


def test_verify_surfaces_the_ip_to_whitelist_instead_of_a_500(signed_in: TestClient):
    user_id = current_user_id()
    add_credential(user_id)

    with requests_mock.Mocker() as mock:
        mock.get(
            WALLET_URL,
            status_code=401,
            json={
                "success": False,
                "error": {
                    "code": "ip_not_whitelisted_for_api_key",
                    "context": {"client_ip": "203.0.113.77"},
                },
            },
        )
        response = signed_in.post("/credentials/verify", data={})

    # Verify renders the outcome inline rather than redirecting - the IP to
    # whitelist does not belong in a URL. That is dashboard.py's documented
    # choice, so 200-with-the-answer is the contract, not 303.
    assert response.status_code == 200
    assert "203.0.113.77" in response.text, (
        "the user cannot fix an IP whitelist error without being told the IP"
    )

    # And it must survive a page reload, parsed back out of the stored error.
    page = signed_in.get("/credentials")
    assert page.status_code == 200
    assert "203.0.113.77" in page.text, "the IP was lost on reload"

    with SessionLocal() as db:
        credential = db.query(ApiCredential).one()
        assert credential.verified_at is None, "a failing key must not look verified"
        assert credential.last_error


def test_verify_succeeds_against_a_healthy_key_without_placing_an_order(signed_in: TestClient):
    add_credential(current_user_id())
    with mock_exchange() as mock:
        response = signed_in.post("/credentials/verify", data={})
    assert response.status_code == 200
    assert orders_placed(mock) == [], "verification must never touch /v2/orders"
    with SessionLocal() as db:
        assert db.query(ApiCredential).one().verified_at is not None


def test_deleting_a_credential_removes_the_stored_secret(signed_in: TestClient):
    add_credential(current_user_id())
    assert signed_in.post("/credentials/delete", data={}).status_code == 303
    with SessionLocal() as db:
        assert db.query(ApiCredential).count() == 0


def test_changing_the_password_invalidates_the_existing_session(client: TestClient):
    register(client, "rotate@example.com")

    # Snapshot the cookie BEFORE the change - this stands in for the session on
    # the laptop the customer left at the office, or the one an attacker stole.
    other_device = TestClient(real_app, base_url="http://testserver", follow_redirects=False)
    other_device.cookies.set("algo_session", client.cookies["algo_session"])
    assert other_device.get("/dashboard").status_code == 200, "fixture precondition"

    new_password = "Another-Correct-Horse-12!"
    response = client.post(
        "/account/password",
        data={
            "current_password": PASSWORD,
            "new_password": new_password,
            "confirm_password": new_password,
        },
    )
    assert response.status_code == 303

    assert other_device.get("/dashboard").status_code == 303, (
        "a session minted before the password change still works; changing your "
        "password must sign out every other device"
    )
    # ...but the device that performed the change stays signed in.
    assert client.get("/dashboard").status_code == 200

    auth.reset_throttles()
    fresh = TestClient(real_app, base_url="http://testserver", follow_redirects=False)
    assert (
        fresh.post("/login", data={"email": "rotate@example.com", "password": new_password}).status_code
        == 303
    )
    assert (
        fresh.post("/login", data={"email": "rotate@example.com", "password": PASSWORD}).status_code
        == 401
    ), "the old password still works"


# ===========================================================================
# 7. the webhook, end to end, on the assembled app
# ===========================================================================
#
# This is the path a customer's money travels down. Every other test in this
# file is scaffolding for these.


def test_kill_switch_off_refuses_to_trade_but_still_records_the_signal(signed_in: TestClient):
    user_id = current_user_id()
    add_credential(user_id)
    with SessionLocal() as db:  # trading_enabled stays False, as registered
        token = db.query(WebhookToken).filter_by(user_id=user_id).one().token

    with mock_exchange() as mock:
        response = signed_in.post(f"/hook/{token}", json={"signal": "BUY"})

    assert orders_placed(mock) == [], "the kill switch did not stop the order"
    assert response.json()["status"] == SignalStatus.DISABLED
    with SessionLocal() as db:
        assert db.query(SignalLog).count() == 1, "a refused signal must still be logged"
        assert db.query(OrderLog).count() == 0


def test_an_armed_account_places_exactly_one_order(signed_in: TestClient):
    user_id = current_user_id()
    add_credential(user_id)
    token = arm_trading(user_id)

    with mock_exchange() as mock:
        response = signed_in.post(f"/hook/{token}", json={"signal": "BUY", "size": 1})

    assert response.status_code == 200
    assert response.json()["status"] == SignalStatus.EXECUTED
    assert len(orders_placed(mock)) == 1
    with SessionLocal() as db:
        assert db.query(OrderLog).count() == 1


def test_the_same_alert_twice_places_one_order(signed_in: TestClient):
    user_id = current_user_id()
    add_credential(user_id)
    token = arm_trading(user_id)
    payload = {"signal": "BUY", "size": 1, "idempotency_key": "tv-integration-0001"}

    with mock_exchange() as mock:
        first = signed_in.post(f"/hook/{token}", json=payload)
        second = signed_in.post(f"/hook/{token}", json=payload)

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(orders_placed(mock)) == 1, "TradingView's retry placed a second order"
    with SessionLocal() as db:
        assert db.query(OrderLog).count() == 1


def test_max_position_size_is_enforced_before_anything_reaches_the_exchange(
    signed_in: TestClient,
):
    user_id = current_user_id()
    add_credential(user_id)
    token = arm_trading(user_id, max_position_size=2)

    with mock_exchange() as mock:
        response = signed_in.post(f"/hook/{token}", json={"signal": "BUY", "size": 50})

    assert orders_placed(mock) == [], "an oversized order reached the exchange"
    assert response.json()["status"] in (SignalStatus.BLOCKED, SignalStatus.REJECTED)


def test_an_exchange_failure_is_never_reported_as_success(signed_in: TestClient):
    """TradingView only shows a problem in the alert log if the status is non-2xx."""
    user_id = current_user_id()
    add_credential(user_id)
    token = arm_trading(user_id)

    with mock_exchange(
        order_response={"success": False, "error": {"code": "insufficient_margin"}},
        order_status=400,
    ):
        response = signed_in.post(f"/hook/{token}", json={"signal": "BUY", "size": 1})

    assert response.status_code >= 400, (
        "a failed order returned 2xx; the user would never see it in TradingView"
    )
    assert response.json()["status"] != SignalStatus.EXECUTED


def test_a_rotated_webhook_token_stops_working(signed_in: TestClient):
    user_id = current_user_id()
    add_credential(user_id)
    old_token = arm_trading(user_id)

    assert signed_in.post("/webhook/rotate", data={}).status_code == 303

    with mock_exchange() as mock:
        response = signed_in.post(f"/hook/{old_token}", json={"signal": "BUY"})

    assert response.status_code == 404
    assert orders_placed(mock) == []


def test_one_users_token_cannot_trade_another_users_account(client: TestClient):
    register(client, "alice@example.com")
    alice_id = current_user_id()
    add_credential(alice_id)
    arm_trading(alice_id)
    client.post("/logout")

    # Bob signs up and gets his own token.
    register(client, "bob@example.com")
    with SessionLocal() as db:
        bob = db.query(User).filter_by(email="bob@example.com").one()
        db.add(
            ApiCredential(
                user_id=bob.id,
                label="Bob",
                base_url=TESTNET,
                api_key="bob-key",
                api_secret_encrypted=encrypt_secret("bob-secret"),
            )
        )
        db.commit()
        bob_id = bob.id
    bob_token = arm_trading(bob_id)

    with mock_exchange():
        assert signed_in_post(client, bob_token).json()["status"] == SignalStatus.EXECUTED

    with SessionLocal() as db:
        owners = {log.user_id for log in db.query(OrderLog).all()}
        assert owners == {bob_id}, f"an order was booked against the wrong account: {owners}"


def signed_in_post(client: TestClient, token: str):
    return client.post(f"/hook/{token}", json={"signal": "BUY", "size": 1})


def test_the_webhook_needs_no_session_cookie(client: TestClient):
    """TradingView's servers post without any cookie; the hook must still work."""
    register(client, "hookonly@example.com")
    user_id = current_user_id()
    add_credential(user_id)
    token = arm_trading(user_id)

    anonymous = TestClient(real_app, base_url="http://testserver", follow_redirects=False)
    with mock_exchange() as mock:
        response = anonymous.post(f"/hook/{token}", json={"signal": "BUY", "size": 1})

    assert response.status_code == 200
    assert len(orders_placed(mock)) == 1


# ===========================================================================
# 8. the existing single-user bot must be unaffected
# ===========================================================================


@pytest.mark.parametrize(
    "module",
    [
        "config",
        "logger",
        "delta_exchange_api",
        "order_manager",
        "signal_detector",
        "tradingview_monitor",
        "webhook_receiver",
        "trading_bot",
    ],
)
def test_root_bot_modules_still_import_alongside_the_webapp(module: str):
    """The webapp must not shadow, break or depend on the root bot's globals."""
    assert importlib.import_module(module) is not None


def test_the_webapp_never_reads_the_root_config_singletons():
    """Multi-tenant means there is no single global key pair.

    A ``from config import DELTA_API_KEY`` anywhere under webapp/ would make one
    customer's alerts trade another customer's account.
    """
    import pathlib
    import re

    offenders = []
    pattern = re.compile(r"^\s*(from\s+config\s+import|import\s+config)\b", re.M)
    for path in pathlib.Path(__file__).resolve().parents[1].rglob("*.py"):
        if "tests" in path.parts:
            continue
        if pattern.search(path.read_text(encoding="utf-8")):
            offenders.append(path.name)
    assert not offenders, f"webapp modules importing the root config singleton: {offenders}"
