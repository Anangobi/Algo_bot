"""
Read-only Delta Exchange connectivity check. Places no orders.

Usage:
    venv\\Scripts\\python.exe check_delta_auth.py

Tells you exactly which of the three common failures you have:
  - wrong host for your key   -> invalid_api_key
  - IP not allowed            -> prints the IP to paste into the whitelist
  - working                   -> prints your balances
"""
import os
import sys

from dotenv import load_dotenv

load_dotenv()

from delta_exchange_api import DeltaExchangeAPI  # noqa: E402  (needs .env loaded first)
import config  # noqa: E402

HOSTS = {
    "https://cdn-ind.testnet.deltaex.org": "India testnet (paper trading)",
    "https://api.india.delta.exchange": "India LIVE (real money)",
    "https://testnet-api.delta.exchange": "Global testnet",
    "https://api.delta.exchange": "Global LIVE (real money)",
}


def main():
    key = os.getenv("DELTA_API_KEY", "")
    secret = os.getenv("DELTA_API_SECRET", "")
    host = config.DELTA_API_BASE_URL

    print(f"host   : {host}  ({HOSTS.get(host.rstrip('/'), 'unrecognized host')})")
    print(f"key    : {key[:6]}...{key[-4:] if len(key) > 10 else ''}  (len {len(key)})")
    print(f"secret : {'set, len %d' % len(secret) if secret else 'MISSING'}")
    print(f"signing: {config.SIGNING_MODE}")
    print()

    if not key or not secret:
        print("FAIL: DELTA_API_KEY / DELTA_API_SECRET are not set in .env")
        return 1

    api = DeltaExchangeAPI(key, secret)

    # Unauthenticated reachability first, so we can tell network problems
    # apart from credential problems.
    products = api.get_products()
    if not products:
        print("FAIL: cannot reach the exchange at all (network/DNS/host wrong).")
        return 1
    print(f"public API reachable: {len(products.get('result', []))} products listed")

    resp = api._make_request("GET", "/v2/wallet/balances")
    if resp and resp.get("success"):
        print("\nAUTH OK - credentials and IP are both accepted.")
        meta = resp.get("meta") or {}
        if meta:
            print(f"  net equity: {meta.get('net_equity')}")
        for bal in (resp.get("result") or [])[:5]:
            print(f"  {bal.get('asset_symbol')}: {bal.get('balance')}")
        return 0

    # _make_request logs the error body; re-issue once to read the code cleanly.
    import hmac, hashlib, time, requests

    ts = str(int(time.time()))
    path = "/v2/wallet/balances"
    sig = hmac.new(secret.encode(), f"GET{ts}{path}".encode(), hashlib.sha256).hexdigest()
    r = requests.get(
        host.rstrip("/") + path,
        headers={
            "api-key": key,
            "signature": sig,
            "timestamp": ts,
            "User-Agent": "algo-bot-python",
            "Content-Type": "application/json",
        },
        timeout=20,
    )
    try:
        err = r.json().get("error", {})
    except Exception:
        print(f"\nFAIL: HTTP {r.status_code}: {r.text[:200]}")
        return 1

    code = err.get("code") if isinstance(err, dict) else err
    ctx = err.get("context", {}) if isinstance(err, dict) else {}

    print()
    if code == "ip_not_whitelisted_for_api_key":
        ip = ctx.get("client_ip", "?")
        print("FAIL: your IP is not on this API key's whitelist.")
        print(f"\n    Add this IP:  {ip}\n")
        print("    Where: https://demo.delta.exchange/app -> Settings -> API Keys")
        print("           (use the LIVE site instead if this is a live key)")
        print("\n    Note: on mobile broadband this address changes when the")
        print("    connection resets. Re-run this script to get the new one.")
    elif code == "invalid_api_key":
        print("FAIL: this host does not recognise the key.")
        print("      The key belongs to a DIFFERENT Delta platform.")
        print("      Set DELTA_API_BASE_URL in .env to the one you signed up on:")
        for h, label in HOSTS.items():
            print(f"        {h:42s} {label}")
    elif code == "expired_signature":
        print("FAIL: signature timestamp rejected - check your system clock.")
        print(f"      {ctx}")
    else:
        print(f"FAIL: {code}  {ctx}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
