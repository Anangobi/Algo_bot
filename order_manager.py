from enum import Enum
from datetime import datetime
from logger import setup_logger

logger = setup_logger(__name__)

class OrderStatus(Enum):
    """Order status enumeration"""
    PENDING = "pending"
    ACTIVE = "active"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    CANCELLED = "cancelled"
    FAILED = "failed"


class OrderManager:
    """
    Manages trading orders and positions
    """
    
    def __init__(self, delta_api, product_symbol, position_size=1):
        """
        Initialize Order Manager
        
        Args:
            delta_api: DeltaExchangeAPI instance
            product_symbol: Trading symbol (e.g., BTCUSDT)
            position_size: Default position size
        """
        self.api = delta_api
        self.symbol = product_symbol
        self.position_size = position_size
        
        self.entry_order = None
        self.exit_order = None
        self.current_position = None
        self.trade_history = []
        
        # Get product info
        self.product = self.api.get_product_by_symbol(product_symbol)
        if self.product:
            self.product_id = self.product.get('id')
            logger.info(f"Initialized OrderManager for {product_symbol} (ID: {self.product_id})")
        else:
            logger.warning(f"Product {product_symbol} not found")
            self.product_id = None
            products = self.api.get_products()
            if products and 'result' in products:
                base_symbol = product_symbol.upper().split('.')[0]
                similar = [
                    p.get('symbol') for p in products['result']
                    if p.get('symbol') and (
                        p.get('symbol').upper().startswith(base_symbol)
                        or p.get('symbol').upper().endswith(base_symbol)
                        or p.get('symbol').upper().replace('.', '') == base_symbol
                    )
                ]
                if similar:
                    logger.warning(f"Similar product symbols: {similar[:10]}")
    
    def place_entry_order(self, signal_type, entry_price=None, order_type="LIMIT"):
        """
        Place entry order based on signal
        
        Args:
            signal_type: BUY or SELL
            entry_price: Entry price (required for LIMIT orders)
            order_type: LIMIT or MARKET
            
        Returns:
            Order response or None
        """
        if not self.product_id:
            logger.error("Product ID not available")
            return None
        
        try:
            side = signal_type.upper()
            
            # Check if we already have an active position
            if self.entry_order and self.entry_order.get('status') == OrderStatus.ACTIVE.value:
                logger.warning("Entry order already active")
                return None
            
            # Place order
            order_response = self.api.place_order(
                product_id=self.product_id,
                side=side,
                size=self.position_size,
                price=entry_price,
                order_type=order_type
            )
            
            if order_response:
                self.entry_order = {
                    'response': order_response,
                    'signal_type': side,
                    'entry_price': entry_price,
                    'timestamp': datetime.now(),
                    'status': OrderStatus.PENDING.value,
                    'size': self.position_size
                }
                logger.info(f"Entry order placed: {side} {self.position_size} @ {entry_price}")
                return order_response
            else:
                logger.error("Failed to place entry order")
                return None
                
        except Exception as e:
            logger.error(f"Error placing entry order: {str(e)}")
            return None
    
    def place_exit_order(self, exit_price=None, order_type="LIMIT"):
        """
        Place exit order to close position
        
        Args:
            exit_price: Exit price (required for LIMIT orders)
            order_type: LIMIT or MARKET
            
        Returns:
            Order response or None
        """
        if not self.product_id:
            logger.error("Product ID not available")
            return None
        
        if not self.entry_order:
            logger.warning("No entry order to close")
            return None
        
        try:
            # Determine exit side (opposite of entry)
            entry_side = self.entry_order['signal_type']
            exit_side = "SELL" if entry_side == "BUY" else "BUY"
            
            # Place order
            order_response = self.api.place_order(
                product_id=self.product_id,
                side=exit_side,
                size=self.position_size,
                price=exit_price,
                order_type=order_type
            )
            
            if order_response:
                self.exit_order = {
                    'response': order_response,
                    'exit_side': exit_side,
                    'exit_price': exit_price,
                    'timestamp': datetime.now(),
                    'status': OrderStatus.PENDING.value,
                    'size': self.position_size
                }
                logger.info(f"Exit order placed: {exit_side} {self.position_size} @ {exit_price}")
                return order_response
            else:
                logger.error("Failed to place exit order")
                return None
                
        except Exception as e:
            logger.error(f"Error placing exit order: {str(e)}")
            return None
    
    def check_entry_order_status(self):
        """
        Check status of entry order
        
        Returns:
            Order status or None
        """
        if not self.entry_order:
            return None
        
        try:
            order_id = self.entry_order['response'].get('result', {}).get('id')
            if not order_id:
                logger.warning("Entry order ID not found")
                return None
            
            order = self.api.get_order(order_id)
            if order:
                status = order.get('result', {}).get('status')
                self.entry_order['status'] = status
                logger.debug(f"Entry order status: {status}")
                return status
            
            return None
            
        except Exception as e:
            logger.error(f"Error checking entry order status: {str(e)}")
            return None
    
    def check_exit_order_status(self):
        """
        Check status of exit order
        
        Returns:
            Order status or None
        """
        if not self.exit_order:
            return None
        
        try:
            order_id = self.exit_order['response'].get('result', {}).get('id')
            if not order_id:
                logger.warning("Exit order ID not found")
                return None
            
            order = self.api.get_order(order_id)
            if order:
                status = order.get('result', {}).get('status')
                self.exit_order['status'] = status
                logger.debug(f"Exit order status: {status}")
                return status
            
            return None
            
        except Exception as e:
            logger.error(f"Error checking exit order status: {str(e)}")
            return None
    
    def cancel_entry_order(self):
        """
        Cancel active entry order
        
        Returns:
            True if successful
        """
        if not self.entry_order:
            logger.warning("No entry order to cancel")
            return False
        
        try:
            order_id = self.entry_order['response'].get('result', {}).get('id')
            if not order_id:
                logger.warning("Entry order ID not found")
                return False
            
            response = self.api.cancel_order(order_id)
            if response:
                logger.info(f"Entry order cancelled: {order_id}")
                self.entry_order = None
                return True
            
            return False
            
        except Exception as e:
            logger.error(f"Error cancelling entry order: {str(e)}")
            return False
    
    def cancel_exit_order(self):
        """
        Cancel active exit order
        
        Returns:
            True if successful
        """
        if not self.exit_order:
            logger.warning("No exit order to cancel")
            return False
        
        try:
            order_id = self.exit_order['response'].get('result', {}).get('id')
            if not order_id:
                logger.warning("Exit order ID not found")
                return False
            
            response = self.api.cancel_order(order_id)
            if response:
                logger.info(f"Exit order cancelled: {order_id}")
                self.exit_order = None
                return True
            
            return False
            
        except Exception as e:
            logger.error(f"Error cancelling exit order: {str(e)}")
            return False
    
    def update_position_info(self):
        """
        Update current position information
        
        Returns:
            Current position or None
        """
        try:
            position = self.api.get_position_by_symbol(self.symbol)
            if position:
                self.current_position = position
                logger.debug(f"Position updated: {position}")
                return position
            
            return None
            
        except Exception as e:
            logger.error(f"Error updating position: {str(e)}")
            return None
    
    def record_trade(self, entry_price, exit_price, profit_loss, notes=""):
        """
        Record completed trade in history
        
        Args:
            entry_price: Entry price
            exit_price: Exit price
            profit_loss: Profit/loss amount
            notes: Additional notes
        """
        trade = {
            'timestamp': datetime.now(),
            'symbol': self.symbol,
            'entry_price': entry_price,
            'exit_price': exit_price,
            'profit_loss': profit_loss,
            'notes': notes
        }
        self.trade_history.append(trade)
        logger.info(f"Trade recorded: P&L = {profit_loss}")
    
    def get_trade_history(self):
        """
        Get trade history
        
        Returns:
            List of trades
        """
        return self.trade_history
    
    def reset_orders(self):
        """
        Reset order tracking
        """
        self.entry_order = None
        self.exit_order = None
        logger.info("Orders reset")
