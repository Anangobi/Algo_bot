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
    
    def _find_chromedriver_binary(self, path):
        """Resolve the actual chromedriver binary from the webdriver-manager install path."""
        if os.path.isdir(path):
            exact_binary = os.path.join(path, "chromedriver")
            if os.path.isfile(exact_binary):
                return exact_binary

            for root, _, files in os.walk(path):
                for name in files:
                    if name == "chromedriver":
                        candidate = os.path.join(root, name)
                        if os.path.isfile(candidate):
                            return candidate
            return None

        if os.path.isfile(path):
            if os.path.basename(path).lower() == "chromedriver":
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
            os.chmod(path, 0o755)
        return path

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
            
            if self.headless:
                options.add_argument("--headless")
            
            options.add_argument(f"--window-size={self.width},{self.height}")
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

            raw_driver_path = ChromeDriverManager().install()
            logger.debug(f"ChromeDriverManager returned path: {raw_driver_path}")
            driver_path = self._find_chromedriver_binary(raw_driver_path)
            if not driver_path:
                raise RuntimeError(f"Unable to resolve chromedriver binary from {raw_driver_path}")
            driver_path = self._ensure_executable(driver_path)
            logger.info(f"Using ChromeDriver binary: {driver_path}")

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
