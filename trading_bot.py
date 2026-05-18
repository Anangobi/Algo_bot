import time
import os
from dotenv import load_dotenv
from logger import setup_logger
from tradingview_monitor import TradingViewMonitor
from signal_detector import SignalDetector
from delta_exchange_api import DeltaExchangeAPI
from order_manager import OrderManager
import config

logger = setup_logger(__name__)

class TradingBot:
    """
    Main trading bot that orchestrates all components
    """
    
    def __init__(self, tradingview_url, product_symbol, position_size=1):
        """
        Initialize Trading Bot
        
        Args:
            tradingview_url: URL of TradingView chart
            product_symbol: Product symbol to trade (e.g., BTCUSDT)
            position_size: Position size for orders
        """
        # Load environment variables
        load_dotenv()
        
        self.tradingview_url = tradingview_url
        self.product_symbol = product_symbol
        self.position_size = position_size
        
        # Get API credentials from environment or config
        self.api_key = os.getenv('DELTA_API_KEY') or config.DELTA_API_KEY
        self.api_secret = os.getenv('DELTA_API_SECRET') or config.DELTA_API_SECRET
        
        # Initialize components
        self.monitor = TradingViewMonitor(
            headless=config.HEADLESS,
            width=config.BROWSER_WINDOW_WIDTH,
            height=config.BROWSER_WINDOW_HEIGHT,
            use_existing_browser=config.USE_EXISTING_BROWSER,
            debugger_address=config.EXISTING_BROWSER_DEBUGGER_ADDRESS,
            user_data_dir=config.EXISTING_BROWSER_USER_DATA_DIR,
            profile_directory=config.EXISTING_BROWSER_PROFILE_DIRECTORY
        )
        
        self.signal_detector = SignalDetector(
            detection_method=config.SIGNAL_DETECTION_METHOD
        )
        
        self.api = DeltaExchangeAPI(self.api_key, self.api_secret)
        self.order_manager = OrderManager(self.api, product_symbol, position_size)
        
        # Bot state
        self.is_running = False
        self.is_position_open = False
        self.current_position_side = None  # BUY or SELL
        self.last_signal = None
        self.signal_cooldown = 0  # Prevent duplicate signals
        
        logger.info("Trading Bot initialized")
    
    def start(self):
        """
        Start the trading bot
        
        Returns:
            True if successful
        """
        try:
            logger.info("Starting Trading Bot...")
            
            # Initialize browser
            if not self.monitor.start(self.tradingview_url):
                logger.error("Failed to start TradingView monitor")
                return False
            
            # Test API connection
            if not self.api.test_connection():
                logger.error("Failed to connect to Delta Exchange API")
                self.monitor.close()
                return False
            
            logger.info("API connection successful")
            
            self.is_running = True
            return True
            
        except Exception as e:
            logger.error(f"Error starting bot: {str(e)}")
            return False
    
    def stop(self):
        """
        Stop the trading bot
        """
        try:
            logger.info("Stopping Trading Bot...")
            self.is_running = False
            
            # Cancel any pending orders
            if self.order_manager.entry_order:
                self.order_manager.cancel_entry_order()
            if self.order_manager.exit_order:
                self.order_manager.cancel_exit_order()
            
            # Close browser
            self.monitor.close()
            
            logger.info("Trading Bot stopped")
            
        except Exception as e:
            logger.error(f"Error stopping bot: {str(e)}")
    
    def run(self, duration=None):
        """
        Run the trading bot main loop
        
        Args:
            duration: Run duration in seconds (None = infinite)
        """
        if not self.is_running:
            if not self.start():
                return
        
        start_time = time.time()
        
        try:
            logger.info(f"Starting monitoring loop - checking every {config.SIGNAL_CHECK_INTERVAL} seconds")
            
            while self.is_running:
                # Check if duration exceeded
                if duration and (time.time() - start_time) > duration:
                    logger.info("Duration limit reached")
                    break
                
                # Check for signals
                self._check_and_process_signals()
                
                # Wait before next check
                time.sleep(config.SIGNAL_CHECK_INTERVAL)
                
        except KeyboardInterrupt:
            logger.info("Bot interrupted by user")
        except Exception as e:
            logger.error(f"Error in main loop: {str(e)}")
        finally:
            self.stop()
    
    def _check_and_process_signals(self):
        """
        Check for signals and process them
        """
        try:
            # Take screenshot
            screenshot_path = self.monitor.take_screenshot()
            if not screenshot_path:
                logger.warning("Failed to take screenshot")
                return
            
            # Detect signal
            signal = self.signal_detector.detect_signal(screenshot_path)
            
            if not signal:
                logger.debug("No signal detected")
                return
            
            logger.info(f"Signal detected: {signal.get('signal_type', 'UNKNOWN')} (confidence: {signal.get('confidence', 'N/A')})")
            
            # Check if signal is new
            if not self.signal_detector.is_new_signal(signal):
                logger.debug(f"Duplicate signal: {signal['signal_type']}")
                return
            
            # Process signal
            self._process_signal(signal)
            
        except Exception as e:
            logger.error(f"Error checking signals: {str(e)}")
    
    def _process_signal(self, signal):
        """
        Process detected signal and place orders
        
        Args:
            signal: Signal dictionary
        """
        try:
            signal_type = signal['signal_type']
            
            logger.info(f"Processing signal: {signal_type}")
            
            if signal_type == "BUY" and not self.is_position_open:
                self._handle_buy_signal(signal)

            elif signal_type == "SELL" and not self.is_position_open:
                self._handle_sell_signal(signal)

            elif signal_type == "EXIT" and self.is_position_open:
                self._handle_exit_signal(signal)

            elif signal_type in ["REV BUY", "REV SELL"] and self.is_position_open:
                self._handle_reverse_signal(signal)

            else:
                logger.warning(f"Invalid signal context: {signal_type}, position_open={self.is_position_open}, current_side={self.current_position_side}")
            
            self.last_signal = signal
            
        except Exception as e:
            logger.error(f"Error processing signal: {str(e)}")

    def _handle_reverse_signal(self, signal):
        """
        Handle reversal signals like REV BUY and REV SELL
        """
        try:
            signal_type = signal['signal_type']
            logger.info(f"{signal_type} detected - reversing position from {self.current_position_side}")

            if signal_type == "REV BUY" and self.current_position_side == "SELL":
                response = self.order_manager.place_entry_order(
                    signal_type="BUY",
                    entry_price=None,
                    order_type="MARKET"
                )

                if response:
                    self.current_position_side = "BUY"
                    logger.info("Reversal to BUY placed successfully")
                else:
                    logger.error("Failed to place reversal BUY order")

            elif signal_type == "REV SELL" and self.current_position_side == "BUY":
                response = self.order_manager.place_entry_order(
                    signal_type="SELL",
                    entry_price=None,
                    order_type="MARKET"
                )

                if response:
                    self.current_position_side = "SELL"
                    logger.info("Reversal to SELL placed successfully")
                else:
                    logger.error("Failed to place reversal SELL order")

            else:
                logger.warning(f"Reverse signal {signal_type} does not match current position {self.current_position_side}")

        except Exception as e:
            logger.error(f"Error handling reverse signal: {str(e)}")
    
    def _handle_buy_signal(self, signal):
        """
        Handle BUY signal
        
        Args:
            signal: Signal dictionary
        """
        try:
            logger.info("BUY signal detected - placing entry order")
            logger.info(f"Product ID: {self.order_manager.product_id}, Position open: {self.is_position_open}")
            
            # TODO: Customize entry price based on your strategy
            # For now, using MARKET order (price=None)
            entry_price = None  # Will be market price
            
            if not self.order_manager.product_id:
                logger.error("Cannot place order: Product ID not found. Check that BTCUSD.P or similar product exists on Delta Exchange.")
                return
            
            response = self.order_manager.place_entry_order(
                signal_type="BUY",
                entry_price=entry_price,
                order_type="MARKET"  # Change to LIMIT if you want to specify price
            )
            
            if response:
                self.is_position_open = True
                self.current_position_side = "BUY"
                logger.info("Entry order placed successfully")
            else:
                logger.error("Failed to place entry order - API returned None/False")
        
        except Exception as e:
            logger.error(f"Error handling BUY signal: {str(e)}")
    
    def _handle_sell_signal(self, signal):
        """
        Handle SELL signal
        
        Args:
            signal: Signal dictionary
        """
        try:
            logger.info("SELL signal detected - placing entry order")
            
            # TODO: Customize entry price based on your strategy
            exit_price = None  # Will be market price
            
            response = self.order_manager.place_entry_order(
                signal_type="SELL",
                entry_price=exit_price,
                order_type="MARKET"
            )
            
            if response:
                self.is_position_open = True
                self.current_position_side = "SELL"
                logger.info("Entry order placed successfully")
            else:
                logger.error("Failed to place entry order")
        
        except Exception as e:
            logger.error(f"Error handling SELL signal: {str(e)}")
    
    def _handle_exit_signal(self, signal):
        """
        Handle EXIT signal
        
        Args:
            signal: Signal dictionary
        """
        try:
            logger.info("EXIT signal detected - placing exit order")
            
            # TODO: Customize exit price based on your strategy
            exit_price = None  # Will be market price
            
            response = self.order_manager.place_exit_order(
                exit_price=exit_price,
                order_type="MARKET"
            )
            
            if response:
                logger.info("Exit order placed successfully")
                self.is_position_open = False
                self.current_position_side = None
                self.order_manager.reset_orders()
            else:
                logger.error("Failed to place exit order")
        
        except Exception as e:
            logger.error(f"Error handling EXIT signal: {str(e)}")


def main():
    """
    Main entry point
    """
    # Configuration - Update these with your settings
    TRADINGVIEW_URL = "https://www.tradingview.com/chart/kDW9Aady/"  # Update with your chart URL
    PRODUCT_SYMBOL = "BTCUSD.P"  # Update with your trading symbol
    POSITION_SIZE = 1  # Update with your position size
    RUN_DURATION = None  # None = infinite, or specify seconds
    
    # Create and run bot
    bot = TradingBot(
        tradingview_url=TRADINGVIEW_URL,
        product_symbol=PRODUCT_SYMBOL,
        position_size=POSITION_SIZE
    )
    
    # Run the bot
    bot.run(duration=RUN_DURATION)


if __name__ == "__main__":
    main()
