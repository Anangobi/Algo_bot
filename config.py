"""
Central configuration.

Every value below is read from the environment (via `.env` locally, via
`env_file:` / `environment:` in docker compose on the VPS) and falls back to a
safe default. Nothing here should ever need editing to deploy - see
`.env.example` for the full, documented list of variables.

Two rules this module follows:

1. Values are *sanitised*, not trusted verbatim. A `.env` file written by hand
   routinely contains stray spaces or quotes ("DELTA_API_BASE_URL= https://..."),
   and those characters end up inside the signed request or the HTTP host if
   they are not stripped. That exact typo lived on the DELTA_API_BASE_URL
   default here and produced a leading space in the API host.

2. Booleans are parsed, never coerced. `bool(os.getenv("HEADLESS"))` is True for
   the string "False", which silently turns headless off - so the parsing goes
   through `_env_bool` below.
"""
import logging
import os

from dotenv import load_dotenv

# Load .env so settings below can be overridden without editing this file.
# In a container there is usually no .env file at all; compose injects the same
# variables directly and load_dotenv() is a no-op.
load_dotenv()

_log = logging.getLogger(__name__)

# Strings that mean True / False in a .env file. Compared case-insensitively.
_TRUTHY = ("1", "true", "yes", "y", "on", "t")
_FALSY = ("0", "false", "no", "n", "off", "f")


def _clean(value):
    """
    Strip whitespace and one layer of surrounding quotes from a raw env value.

    `KEY = "value"` and `KEY= value` both appear in hand-written .env files;
    docker compose in particular does *not* strip quotes for you.
    """
    if value is None:
        return None
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        cleaned = cleaned[1:-1].strip()
    return cleaned


def _env_str(name, default=""):
    """Read a string setting. Blank/whitespace-only values fall back to default."""
    value = _clean(os.getenv(name))
    return value if value else default


def _env_bool(name, default=False):
    """
    Read a boolean setting.

    "true"/"True"/"1"/"yes"/"on" -> True, "false"/"0"/"no"/"off" -> False.
    Anything unrecognised keeps the default and warns, because a typo like
    HEADLESS=ture must not silently launch a windowed browser on a VPS that has
    no display.
    """
    raw = _clean(os.getenv(name))
    if not raw:
        return default

    lowered = raw.lower()
    if lowered in _TRUTHY:
        return True
    if lowered in _FALSY:
        return False

    _log.warning(
        "%s=%r is not a boolean; using default %s. "
        "Use one of: true/false, 1/0, yes/no, on/off.",
        name, raw, default,
    )
    return default


def _env_int(name, default):
    """Read an integer setting, tolerating "5.0" and falling back on garbage."""
    raw = _clean(os.getenv(name))
    if not raw:
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        _log.warning("%s=%r is not a number; using default %s.", name, raw, default)
        return default


def _env_url(name, default):
    """
    Read a URL setting and normalise it for string concatenation.

    Trailing slashes are removed so `base_url + "/v2/products"` can never
    produce a double slash, and surrounding whitespace is removed so it can
    never leak into the signed request or the Host header.
    """
    return _env_str(name, default).rstrip("/")


# ---------------------------------------------------------------------------
# Chart bot target
# ---------------------------------------------------------------------------
# The TradingView chart the headless "chartbot" role watches.
TRADINGVIEW_URL = _env_str("TRADINGVIEW_URL", "https://www.tradingview.com")

# Symbol the chart bot trades. The webhook role uses DEFAULT_SYMBOL instead
# (it is overridable per alert), but both default to the same product.
PRODUCT_SYMBOL = _env_str("PRODUCT_SYMBOL", "BTCUSD")


# ---------------------------------------------------------------------------
# Delta Exchange API
# ---------------------------------------------------------------------------
# IMPORTANT: Delta runs SEPARATE platforms with separate accounts and API keys.
# A key issued on one host returns {"error":{"code":"invalid_api_key"}} on another.
#   India testnet  : https://cdn-ind.testnet.deltaex.org   (paper trading)
#   India live     : https://api.india.delta.exchange
#   Global testnet : https://testnet-api.delta.exchange
#   Global live    : https://api.delta.exchange
# Defaults to TESTNET so a misconfiguration cannot spend real money. Going live
# is a one-line change to DELTA_API_BASE_URL in .env (plus live API keys).
DELTA_API_BASE_URL = _env_url("DELTA_API_BASE_URL", "https://cdn-ind.testnet.deltaex.org")
DELTA_API_KEY = _env_str("DELTA_API_KEY", "")
DELTA_API_SECRET = _env_str("DELTA_API_SECRET", "")

# Delta API signing mode - adjust if Delta requires a different message format.
# Options:
#  - "delta_v2" (default, correct): message = method + timestamp + path + query + body
#    Timestamp is in SECONDS; headers are api-key / signature / timestamp.
#  - "body_timestamp" (legacy): message = body + timestamp
#  - "path_body_timestamp" (legacy): message = endpoint + body + timestamp
#  - "method_path_body_timestamp" (legacy): message = method + endpoint + body + timestamp
# The legacy modes are kept only for experimentation - they are rejected by
# Delta with {"error": "unauthorized"}.
SIGNING_MODE = _env_str("SIGNING_MODE", "delta_v2")


# ---------------------------------------------------------------------------
# Trading parameters
# ---------------------------------------------------------------------------
# Contracts per order. The webhook role re-reads DEFAULT_POSITION_SIZE per
# request so a compose restart is not needed to change it.
DEFAULT_POSITION_SIZE = _env_int("DEFAULT_POSITION_SIZE", 1)

# Symbol used for webhook alerts that do not name one themselves.
DEFAULT_SYMBOL = _env_str("DEFAULT_SYMBOL", "BTCUSD")

ENTRY_ORDER_TYPE = _env_str("ENTRY_ORDER_TYPE", "LIMIT").upper()  # LIMIT or MARKET
EXIT_ORDER_TYPE = _env_str("EXIT_ORDER_TYPE", "LIMIT").upper()  # LIMIT or MARKET
ORDER_TIMEOUT = _env_int("ORDER_TIMEOUT", 300)  # seconds

# NOTE: WEBHOOK_SECRET and ALLOW_INSECURE_WEBHOOK are deliberately NOT exposed
# here. webhook_receiver.py reads them from os.environ on every request so that
# the running process always reflects the current environment, and so the
# secret is never captured into a module-level constant at import time.


# ---------------------------------------------------------------------------
# Signal detection
# ---------------------------------------------------------------------------
SIGNAL_CHECK_INTERVAL = _env_int("SIGNAL_CHECK_INTERVAL", 5)  # seconds between chart checks
SIGNAL_DETECTION_METHOD = _env_str(
    "SIGNAL_DETECTION_METHOD", "IMAGE_RECOGNITION"
)  # IMAGE_RECOGNITION or ALERT_PARSING


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
CHART_SCREENSHOT_PATH = _env_str("CHART_SCREENSHOT_PATH", "./screenshots")
SIGNAL_LOG_PATH = _env_str("SIGNAL_LOG_PATH", "./logs")


# ---------------------------------------------------------------------------
# Browser configuration (chartbot role only)
# ---------------------------------------------------------------------------
# Defaults to True: a VPS has no display, and a non-headless Chrome there fails
# to start at all. Override with HEADLESS=false for local development.
HEADLESS = _env_bool("HEADLESS", True)

# Attaching to an already-running Chrome only makes sense on a developer
# desktop; inside a container there is nothing to attach to.
USE_EXISTING_BROWSER = _env_bool("USE_EXISTING_BROWSER", False)
EXISTING_BROWSER_DEBUGGER_ADDRESS = _env_str(
    "EXISTING_BROWSER_DEBUGGER_ADDRESS", "127.0.0.1:9222"
)
# Empty by default. This used to hard-code /home/gobi/.config/google-chrome,
# a path from one particular developer machine that does not exist in the
# image and made Chrome fail to launch anywhere else. Empty means "let Chrome
# use a fresh temporary profile", which is what a container wants.
EXISTING_BROWSER_USER_DATA_DIR = _env_str("EXISTING_BROWSER_USER_DATA_DIR", "")
EXISTING_BROWSER_PROFILE_DIRECTORY = _env_str("EXISTING_BROWSER_PROFILE_DIRECTORY", "Default")

BROWSER_TIMEOUT = _env_int("BROWSER_TIMEOUT", 30)  # seconds
BROWSER_WINDOW_WIDTH = _env_int("BROWSER_WINDOW_WIDTH", 1920)
BROWSER_WINDOW_HEIGHT = _env_int("BROWSER_WINDOW_HEIGHT", 1080)

# Explicit browser/driver binaries. The image sets these to the system Chromium
# and its version-matched chromedriver so nothing is downloaded at run time.
# Empty locally, where tradingview_monitor.py falls back to webdriver-manager.
CHROME_BIN = _env_str("CHROME_BIN", "")
CHROMEDRIVER_PATH = _env_str("CHROMEDRIVER_PATH", "")


# ---------------------------------------------------------------------------
# Logging (consumed by logger.setup_logger)
# ---------------------------------------------------------------------------
LOG_LEVEL = _env_str("LOG_LEVEL", "INFO").upper()

# Containers log to stdout so `docker compose logs` works and the Docker daemon
# handles rotation. Set LOG_TO_FILE=true only if you also bind-mount ./logs.
LOG_TO_FILE = _env_bool("LOG_TO_FILE", False)

# A single, rotating file - not one file per process start.
LOG_FILE = _env_str("LOG_FILE", "./logs/trading_bot.log")
LOG_MAX_BYTES = _env_int("LOG_MAX_BYTES", 5 * 1024 * 1024)  # 5 MB per file
LOG_BACKUP_COUNT = _env_int("LOG_BACKUP_COUNT", 3)  # keep 3 rotations (~20 MB total)
