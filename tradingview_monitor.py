import glob
import os
import time
import io
import shutil
import tempfile
import urllib.request
from urllib.error import URLError
from PIL import Image
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from webdriver_manager.chrome import ChromeDriverManager
from logger import setup_logger

logger = setup_logger(__name__)

class TradingViewMonitor:
    """
    Monitors TradingView charts for trading signals
    """
    
    def __init__(self, headless=False, width=1920, height=1080, use_existing_browser=False, debugger_address="127.0.0.1:9222", user_data_dir="", profile_directory="Default"):
        """
        Initialize TradingView Monitor
        
        Args:
            headless: Run browser in headless mode
            width: Browser window width
            height: Browser window height
            use_existing_browser: Attach to an already-open Chrome session
            debugger_address: Remote debugging address for existing Chrome
            user_data_dir: Existing Chrome user profile directory to reuse when launching browser
            profile_directory: Profile folder name inside the user data directory
        """
        self.headless = headless
        self.width = width
        self.height = height
        self.use_existing_browser = use_existing_browser
        self.debugger_address = debugger_address
        self.user_data_dir = user_data_dir
        self.profile_directory = profile_directory
        self.driver = None
        self.screenshot_dir = "./screenshots"
        
        # Create screenshots directory
        if not os.path.exists(self.screenshot_dir):
            os.makedirs(self.screenshot_dir)
    
    # The binary is "chromedriver" on POSIX and "chromedriver.exe" on Windows.
    # Matching only the bare name meant this returned None on Windows and the
    # bot could never start.
    _DRIVER_NAMES = ("chromedriver", "chromedriver.exe")

    # Container images (see Dockerfile) ship Chromium and a version-matched
    # chromedriver system-wide and advertise them through these variables.
    # When they are set we must NOT fall back to webdriver-manager: a hardened
    # VPS may block the driver download, and ~/.wdm is not writable for the
    # non-root container user. When they are absent everything below behaves
    # exactly as before, so local Windows/macOS development is unaffected.
    CHROME_BINARY_ENV_VAR = "CHROME_BIN"
    CHROMEDRIVER_ENV_VAR = "CHROMEDRIVER_PATH"

    def _resolve_env_binary(self, env_var):
        """
        Resolve an executable advertised by an environment variable.

        Args:
            env_var: Name of the environment variable to read

        Returns:
            Absolute path to the executable, or None when the variable is unset,
            empty, or does not point at anything real (in which case the caller
            falls back to its normal discovery path).
        """
        raw_value = os.environ.get(env_var) or ""
        # Tolerate values quoted in a .env file or padded with whitespace.
        value = raw_value.strip().strip('"').strip("'").strip()
        if not value:
            return None

        if os.path.isfile(value):
            return os.path.abspath(value)

        # Also accept a bare command name such as "chromium" and look it up on PATH.
        resolved = shutil.which(value)
        if resolved:
            return os.path.abspath(resolved)

        logger.warning(
            f"{env_var} is set to '{raw_value}' but no such executable was found. "
            "Ignoring it and falling back to automatic discovery."
        )
        return None

    def _resolve_chrome_binary(self):
        """Return the Chrome/Chromium binary from CHROME_BIN, or None."""
        return self._resolve_env_binary(self.CHROME_BINARY_ENV_VAR)

    def _resolve_chromedriver_path(self):
        """Return the chromedriver binary from CHROMEDRIVER_PATH, or None."""
        return self._resolve_env_binary(self.CHROMEDRIVER_ENV_VAR)

    def _is_driver_name(self, name):
        # webdriver-manager sometimes hands back THIRD_PARTY_NOTICES.chromedriver,
        # which must not be treated as the executable.
        return name.lower() in self._DRIVER_NAMES

    def _find_chromedriver_binary(self, path):
        """Resolve the actual chromedriver binary from the webdriver-manager install path."""
        if os.path.isdir(path):
            for driver_name in self._DRIVER_NAMES:
                exact_binary = os.path.join(path, driver_name)
                if os.path.isfile(exact_binary):
                    return exact_binary

            for root, _, files in os.walk(path):
                for name in files:
                    if self._is_driver_name(name):
                        candidate = os.path.join(root, name)
                        if os.path.isfile(candidate):
                            return candidate
            return None

        if os.path.isfile(path):
            if self._is_driver_name(os.path.basename(path)):
                return path

            # Search the containing directory for the binary when a non-driver file path is returned
            parent_dir = os.path.dirname(path)
            if parent_dir and os.path.isdir(parent_dir):
                return self._find_chromedriver_binary(parent_dir)

            # Fallback: search upward one level if available
            grandparent = os.path.dirname(parent_dir)
            if grandparent and os.path.isdir(grandparent):
                return self._find_chromedriver_binary(grandparent)

        return None

    def _ensure_executable(self, path):
        """Ensure the chromedriver binary is executable."""
        if not os.access(path, os.X_OK):
            try:
                os.chmod(path, 0o755)
            except OSError as e:
                # A system-wide driver (e.g. /usr/bin/chromedriver in the
                # container) is not owned by the app user. Nothing to fix here -
                # let the launch itself report the real problem.
                logger.warning(f"Could not mark {path} executable: {str(e)}")
        return path

    def _is_user_data_dir_usable(self):
        """
        Check whether the configured Chrome user-data directory can actually be used.

        Chrome creates the directory itself when the parent exists, so a missing
        directory is fine - an unwritable or absent parent is not. This matters in
        a container, where a host profile path such as /home/<user>/.config/... does
        not exist and passing it to Chrome makes the launch fail outright.
        """
        if not self.user_data_dir:
            return False

        if os.path.isdir(self.user_data_dir):
            return os.access(self.user_data_dir, os.W_OK)

        parent_dir = os.path.dirname(os.path.abspath(self.user_data_dir))
        return os.path.isdir(parent_dir) and os.access(parent_dir, os.W_OK)

    def _is_debugger_address_reachable(self):
        """Check if the remote debugging endpoint is reachable."""
        if not self.debugger_address:
            return False

        url = self.debugger_address
        if not url.startswith("http://") and not url.startswith("https://"):
            url = f"http://{url}"

        if url.endswith("/"):
            url = url[:-1]

        version_url = f"{url}/json/version"
        try:
            with urllib.request.urlopen(version_url, timeout=5) as response:
                return response.status == 200
        except URLError:
            return False
        except Exception:
            return False

    def _is_profile_in_use(self):
        """Detect if the Chrome user-data directory is already in use by another Chrome process."""
        if not self.user_data_dir:
            return False

        lock_files = [
            os.path.join(self.user_data_dir, "SingletonLock"),
            os.path.join(self.user_data_dir, "SingletonSocket"),
            os.path.join(self.user_data_dir, "SingletonCookie"),
            os.path.join(self.user_data_dir, "lock")
        ]

        for lock_file in lock_files:
            if os.path.exists(lock_file):
                return True

        return False

    def _copy_profile_to_temp(self):
        """Copy the existing Chrome profile to a temporary user-data directory."""
        if not self.user_data_dir or not os.path.isdir(self.user_data_dir):
            return None

        temp_dir = tempfile.mkdtemp(prefix="chrome-profile-copy-")
        logger.warning(
            f"Existing Chrome profile is in use. Copying profile from {self.user_data_dir} to temporary directory {temp_dir}"
        )
        try:
            shutil.copytree(self.user_data_dir, temp_dir, dirs_exist_ok=True, symlinks=True)
            return temp_dir
        except Exception as e:
            logger.error(f"Failed to copy Chrome profile: {str(e)}")
            shutil.rmtree(temp_dir, ignore_errors=True)
            return None

    def start(self, tradingview_url):
        """
        Start the browser and navigate to TradingView

        Args:
            tradingview_url: URL of TradingView page
        """
        try:
            options = webdriver.ChromeOptions()

            # Point Selenium at the browser the image installed (Chromium lives at
            # /usr/bin/chromium on Debian, which Selenium would not find on its own).
            chrome_binary = self._resolve_chrome_binary()
            if chrome_binary:
                options.binary_location = chrome_binary
                logger.info(f"Using Chrome binary from {self.CHROME_BINARY_ENV_VAR}: {chrome_binary}")

            if self.headless:
                options.add_argument("--headless")
                # Required for real headless operation under Docker: there is no
                # GPU and no X server, and software rasterisation only wastes CPU.
                options.add_argument("--disable-gpu")
                options.add_argument("--disable-software-rasterizer")
                options.add_argument("--disable-extensions")

            options.add_argument(f"--window-size={self.width},{self.height}")
            # --no-sandbox is unavoidable in a container without extra kernel
            # capabilities; --disable-dev-shm-usage stops Chrome from crashing on
            # Docker's default 64 MB /dev/shm.
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--disable-blink-features=AutomationControlled")

            should_launch = not self.use_existing_browser
            if self.use_existing_browser:
                if self._is_debugger_address_reachable():
                    options.debugger_address = self.debugger_address
                    logger.info(f"Attaching to existing Chrome at {self.debugger_address}")
                elif self.user_data_dir:
                    should_launch = True
                    logger.warning(
                        f"Chrome remote debugging address {self.debugger_address} is not reachable. "
                        "Falling back to launching Chrome with the existing profile directory."
                    )
                else:
                    raise RuntimeError(
                        f"Chrome remote debugging address {self.debugger_address} is not reachable. "
                        "Start Chrome with --remote-debugging-port=9222 and ensure the address matches."
                    )

            if should_launch:
                temp_profile_dir = None

                if self.user_data_dir and not self._is_user_data_dir_usable():
                    logger.warning(
                        f"Chrome user-data-dir '{self.user_data_dir}' does not exist or is not writable "
                        "(expected inside a container, where host profile paths are absent). "
                        "Launching Chrome with a fresh profile instead."
                    )
                    self.user_data_dir = ""

                if self.user_data_dir and self._is_profile_in_use():
                    temp_profile_dir = self._copy_profile_to_temp()
                    if temp_profile_dir:
                        self.user_data_dir = temp_profile_dir
                    else:
                        raise RuntimeError(
                            f"Chrome profile at {self.user_data_dir} appears to be in use by another Chrome instance, "
                            "and the profile copy fallback failed. Close Chrome before running the bot, or set USE_EXISTING_BROWSER=True and start Chrome with --remote-debugging-port=9222."
                        )

                options.add_experimental_option("excludeSwitches", ["enable-automation"])
                options.add_experimental_option('useAutomationExtension', False)

                if self.user_data_dir:
                    options.add_argument(f"--user-data-dir={self.user_data_dir}")
                if self.profile_directory:
                    options.add_argument(f"--profile-directory={self.profile_directory}")

            # Prefer a chromedriver that is already installed on the system. Only
            # fall back to webdriver-manager (which downloads one) when nothing
            # was advertised via CHROMEDRIVER_PATH.
            driver_path = self._resolve_chromedriver_path()
            if driver_path:
                logger.info(f"Using ChromeDriver from {self.CHROMEDRIVER_ENV_VAR}: {driver_path}")
            else:
                raw_driver_path = ChromeDriverManager().install()
                logger.debug(f"ChromeDriverManager returned path: {raw_driver_path}")
                driver_path = self._find_chromedriver_binary(raw_driver_path)
                if not driver_path:
                    raise RuntimeError(f"Unable to resolve chromedriver binary from {raw_driver_path}")
                logger.info(f"Using ChromeDriver binary: {driver_path}")

            driver_path = self._ensure_executable(driver_path)

            if self.use_existing_browser and not should_launch:
                if not self._is_debugger_address_reachable():
                    raise RuntimeError(
                        f"Chrome remote debugging address {self.debugger_address} is not reachable. "
                        "Start Chrome with --remote-debugging-port=9222 and ensure the address matches."
                    )
                options.debugger_address = self.debugger_address
                logger.info(f"Attaching to existing Chrome at {self.debugger_address}")

            service = Service(driver_path)
            self.driver = webdriver.Chrome(service=service, options=options)

            if self.use_existing_browser and not should_launch:
                logger.info("Attached to existing Chrome session")
                current_url = self.driver.current_url
                logger.info(f"Current page URL: {current_url}")
                if current_url and tradingview_url not in current_url:
                    logger.warning("Attached browser does not appear to be on the target TradingView URL")
            else:
                logger.info(f"Opening TradingView: {tradingview_url}")
                self.driver.get(tradingview_url)
            
            # Wait for page to load
            time.sleep(5)
            
            logger.info("TradingView page loaded successfully")
            return True
            
        except Exception as e:
            logger.error(f"Failed to start TradingView monitor: {str(e)}")
            return False
    
    def take_screenshot(self, filename=None):
        """
        Take screenshot of the current chart
        
        Args:
            filename: Optional custom filename
            
        Returns:
            Path to screenshot file
        """
        if not self.driver:
            logger.warning("Driver not initialized")
            return None
        
        try:
            if filename is None:
                import datetime
                filename = f"chart_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            
            filepath = os.path.join(self.screenshot_dir, filename)
            self.driver.save_screenshot(filepath)
            logger.debug(f"Screenshot saved: {filepath}")
            return filepath
            
        except Exception as e:
            logger.error(f"Failed to take screenshot: {str(e)}")
            return None
    
    def get_chart_element(self, timeout=10):
        """
        Get the chart element from the page
        
        Args:
            timeout: Wait timeout in seconds
            
        Returns:
            WebElement of the chart
        """
        try:
            # Wait for the chart container to load
            chart_element = WebDriverWait(self.driver, timeout).until(
                EC.presence_of_element_located((By.CLASS_NAME, "chart-container"))
            )
            logger.debug("Chart element found")
            return chart_element
            
        except Exception as e:
            logger.warning(f"Could not find chart element: {str(e)}")
            return None
    
    def refresh_page(self):
        """
        Refresh the TradingView page
        """
        try:
            self.driver.refresh()
            time.sleep(3)
            logger.info("Page refreshed")
        except Exception as e:
            logger.error(f"Failed to refresh page: {str(e)}")
    
    def close(self):
        """
        Close the browser
        """
        if self.driver:
            try:
                self.driver.quit()
                logger.info("Browser closed")
            except Exception as e:
                logger.error(f"Error closing browser: {str(e)}")
    
    def wait(self, seconds=10):
        """
        Wait for specified seconds
        
        Args:
            seconds: Number of seconds to wait
        """
        time.sleep(seconds)
    
    def get_page_title(self):
        """
        Get the page title
        
        Returns:
            Page title
        """
        return self.driver.title if self.driver else None
