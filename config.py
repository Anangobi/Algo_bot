# Trading Bot Configuration
TRADINGVIEW_URL = "https://www.tradingview.com"

# Delta Exchange API Configuration
DELTA_API_BASE_URL = "https://api.delta.exchange"
DELTA_API_KEY = ""  # Set via environment variable or .env file
DELTA_API_SECRET = ""  # Set via environment variable or .env file

# Trading Parameters
DEFAULT_POSITION_SIZE = 1  # Number of contracts
ENTRY_ORDER_TYPE = "LIMIT"  # LIMIT or MARKET
EXIT_ORDER_TYPE = "LIMIT"  # LIMIT or MARKET
ORDER_TIMEOUT = 300  # seconds

# Signal Detection
SIGNAL_CHECK_INTERVAL = 5  # Check for signals every 5 seconds
SIGNAL_DETECTION_METHOD = "IMAGE_RECOGNITION"  # IMAGE_RECOGNITION or ALERT_PARSING

# Chart Parameters
CHART_SCREENSHOT_PATH = "./screenshots"
SIGNAL_LOG_PATH = "./logs"

# Browser Configuration
HEADLESS = False  # Set to True to run browser in headless mode
EXISTING_BROWSER_DEBUGGER_ADDRESS = "127.0.0.1:9222"  # Remote debugging address for existing Chrome
USE_EXISTING_BROWSER = False
EXISTING_BROWSER_USER_DATA_DIR = "/home/gobi/.config/google-chrome"
EXISTING_BROWSER_PROFILE_DIRECTORY = "Default"
BROWSER_TIMEOUT = 30  # seconds
BROWSER_WINDOW_WIDTH = 1920
BROWSER_WINDOW_HEIGHT = 1080

# Logging
LOG_LEVEL = "INFO"
LOG_FILE = "./logs/trading_bot.log"
