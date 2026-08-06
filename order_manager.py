"""
Order and position management.

RESTART SAFETY
--------------
This process runs unattended on a VPS, so it WILL be restarted: deploys,
crashes, OOM kills, host reboots. Anything held only in `self.entry_order` is
gone after a restart - but the position on the exchange is very much still
open.

The old place_exit_order() short-circuited on `if not self.entry_order:` and
returned None, so a post-restart EXIT alert closed nothing while the webhook
still answered {"status": "ok"}. The user believed they were flat when they
were not.

Exit decisions are now driven by the exchange (GET /v2/positions/margined),
never by in-memory state, and an exit that closed nothing is reported as a
failure instead of a success. "Could not read the position" is kept strictly
distinct from "flat" - we never guess.
"""
import threading
from enum import Enum
from datetime import datetime
from logger import setup_logger

logger = setup_logger(__name__)

# Delta's /v2/positions requires a product_id/underlying_asset_symbol filter;
# /v2/positions/margined returns every open margined position in one call,
# which is what we need to reconstruct state after a restart.
POSITIONS_ENDPOINT = "/v2/positions/margined"


class OrderStatus(Enum):
    """Order status enumeration"""
    PENDING = "pending"
    ACTIVE = "active"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    CANCELLED = "cancelled"
    FAILED = "failed"


class ExitStatus:
    """
    Outcome of an exit attempt.

    Only CLOSED means an order actually went to the exchange. Every other value
    must surface to the caller as a failure - see webhook_receiver, which maps
    these onto HTTP status codes so TradingView records them in its alert log.
    """
    CLOSED = "closed"            # close order accepted by the exchange
    FLAT = "flat"                # exchange says there is nothing to close
    BUSY = "busy"                # another exit for this symbol is in flight
    UNKNOWN = "unknown"          # position query failed - state is unknown
    FAILED = "failed"            # exchange rejected the close order
    NO_PRODUCT = "no_product"    # symbol could not be resolved to a product id
    INVALID_SIZE = "invalid_size"


def _parse_signed_size(value):
    """
    Parse a position size. Returns a signed int, or None if unparsable.

    None means "unknown" and must never be collapsed into 0 - a size we cannot
    read is not the same thing as a flat account.
    """
    if value is None:
        return 0
    if isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


class OrderManager:
    """
    Manages trading orders and positions
    """

    def __init__(self, delta_api, product_symbol, position_size=1):
        """
        Initialize Order Manager

        Args:
            delta_api: DeltaExchangeAPI instance
            product_symbol: Trading symbol (e.g., BTCUSD)
            position_size: Default position size for entries
        """
        self.api = delta_api
        self.symbol = product_symbol
        self.position_size = position_size

        self.entry_order = None
        self.exit_order = None
        self.current_position = None
        self.trade_history = []

        # Last failure reasons, so callers can report *why* something failed
        # instead of just "null".
        self.last_entry_error = None
        self.last_exit_result = None

        # Two alerts can land at the same instant (TradingView retries, or a
        # duplicate alert). Serialise exits so we cannot close the same
        # position twice.
        self._exit_lock = threading.Lock()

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

    # ------------------------------------------------------------------
    # Product / position lookup
    # ------------------------------------------------------------------

    def _ensure_product_id(self):
        """
        Return the product id, re-resolving it if the lookup failed earlier.

        A container that restarts while the exchange is briefly unreachable
        would otherwise be permanently broken: product_id stays None and every
        order is refused for the lifetime of the process.

        Returns:
            Product id or None
        """
        if self.product_id:
            return self.product_id

        try:
            product = self.api.get_product_by_symbol(self.symbol)
        except Exception as e:
            logger.error(f"Error resolving product {self.symbol}: {str(e)}")
            return None

        if product and product.get('id'):
            self.product = product
            self.product_id = product.get('id')
            logger.info(f"Resolved {self.symbol} to product id {self.product_id}")
            return self.product_id

        logger.error(f"Product {self.symbol} could not be resolved")
        return None

    def _fetch_positions(self):
        """
        Fetch every open margined position from the exchange.

        Returns:
            List of position dicts, or None if the query failed. None means
            UNKNOWN, not flat.
        """
        try:
            # Reuse a dedicated helper if delta_exchange_api grows one; fall
            # back to the generic request path otherwise.
            getter = getattr(self.api, 'get_margined_positions', None)
            if callable(getter):
                response = getter()
            else:
                response = self.api._make_request("GET", POSITIONS_ENDPOINT, auth=True)
        except Exception as e:
            logger.error(f"Error fetching positions: {str(e)}")
            return None

        if not isinstance(response, dict):
            # _make_request returns None on any non-2xx / transport error.
            logger.error("Position query returned no usable payload")
            return None

        if response.get('success') is False:
            logger.error(f"Position query unsuccessful: {response.get('error')}")
            return None

        if 'result' not in response:
            logger.error("Position query payload had no 'result'")
            return None

        result = response['result']
        if result is None:
            return []
        if isinstance(result, dict):
            return [result]
        if isinstance(result, list):
            return result

        logger.error(f"Unexpected 'result' type in position query: {type(result).__name__}")
        return None

    def _position_matches(self, position, product_id):
        """Does this position row belong to the product we trade?"""
        if not isinstance(position, dict):
            return False

        raw_id = position.get('product_id')
        if raw_id is None:
            product = position.get('product')
            if isinstance(product, dict):
                raw_id = product.get('id')

        if raw_id is not None:
            try:
                return int(raw_id) == int(product_id)
            except (TypeError, ValueError):
                return False

        # Fall back to symbol matching when the payload omits the id.
        wanted = str(self.symbol).upper()
        for key in ('product_symbol', 'symbol'):
            value = position.get(key)
            if value and str(value).upper() == wanted:
                return True
        return False

    def get_live_position(self):
        """
        Ask the exchange what we actually hold. This is the only source of
        truth for exits - in-memory state does not survive a restart.

        Returns a dict:
            known        False when the query failed. UNKNOWN != flat.
            size         Signed size: >0 long, <0 short, 0 flat.
            side         "BUY" (long), "SELL" (short) or None when flat.
            entry_price  Exchange-reported entry price, if any.
            raw          The raw position row, or None.
            detail       Human-readable explanation.
        """
        product_id = self._ensure_product_id()
        if not product_id:
            return {
                'known': False, 'size': 0, 'side': None, 'entry_price': None,
                'raw': None,
                'detail': f"Product {self.symbol} is not resolved on this exchange host",
            }

        positions = self._fetch_positions()
        if positions is None:
            return {
                'known': False, 'size': 0, 'side': None, 'entry_price': None,
                'raw': None,
                'detail': "Could not read positions from the exchange",
            }

        for position in positions:
            if not self._position_matches(position, product_id):
                continue

            size = _parse_signed_size(position.get('size'))
            if size is None:
                logger.error(f"Unparsable position size: {position.get('size')!r}")
                return {
                    'known': False, 'size': 0, 'side': None, 'entry_price': None,
                    'raw': position,
                    'detail': f"Unparsable position size {position.get('size')!r}",
                }

            if size == 0:
                break

            self.current_position = position
            return {
                'known': True,
                'size': size,
                'side': "BUY" if size > 0 else "SELL",
                'entry_price': position.get('entry_price'),
                'raw': position,
                'detail': f"Open position of {size} on {self.symbol}",
            }

        self.current_position = None
        return {
            'known': True, 'size': 0, 'side': None, 'entry_price': None,
            'raw': None,
            'detail': f"No open position on {self.symbol}",
        }

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    def place_entry_order(self, signal_type, entry_price=None, order_type="LIMIT", size=None):
        """
        Place entry order based on signal

        Args:
            signal_type: BUY or SELL
            entry_price: Entry price (required for LIMIT orders)
            order_type: LIMIT or MARKET
            size: Optional size override; defaults to self.position_size

        Returns:
            Order response, or None on failure (see self.last_entry_error)
        """
        self.last_entry_error = None

        if not self._ensure_product_id():
            self.last_entry_error = f"Product {self.symbol} not available on this exchange host"
            logger.error("Product ID not available")
            return None

        try:
            side = str(signal_type).upper().strip()

            order_size = self.position_size if size is None else size
            try:
                order_size = int(float(order_size))
            except (TypeError, ValueError):
                self.last_entry_error = f"Invalid order size {size!r}"
                logger.error(self.last_entry_error)
                return None

            if order_size <= 0:
                self.last_entry_error = f"Order size must be positive, got {order_size}"
                logger.error(self.last_entry_error)
                return None

            # Check if we already have an active position
            if self.entry_order and self.entry_order.get('status') == OrderStatus.ACTIVE.value:
                self.last_entry_error = "An entry order is already active"
                logger.warning("Entry order already active")
                return None

            # Place order
            order_response = self.api.place_order(
                product_id=self.product_id,
                side=side,
                size=order_size,
                price=entry_price,
                order_type=order_type
            )

            if order_response and not (
                isinstance(order_response, dict) and order_response.get('success') is False
            ):
                self.entry_order = {
                    'response': order_response,
                    'signal_type': side,
                    'entry_price': entry_price,
                    'timestamp': datetime.now(),
                    'status': OrderStatus.PENDING.value,
                    'size': order_size
                }
                logger.info(f"Entry order placed: {side} {order_size} @ {entry_price}")
                return order_response

            self.last_entry_error = "Exchange rejected the entry order"
            logger.error("Failed to place entry order")
            return None

        except Exception as e:
            self.last_entry_error = f"Error placing entry order: {str(e)}"
            logger.error(self.last_entry_error)
            return None

    def _exit_result(self, status, detail, side=None, size=0, response=None):
        """Build the structured exit outcome and remember it."""
        result = {
            'ok': status == ExitStatus.CLOSED,
            'status': status,
            'detail': detail,
            'symbol': self.symbol,
            'product_id': self.product_id,
            'side': side,
            'size': size,
            'response': response,
        }
        self.last_exit_result = result
        return result

    def exit_position(self, exit_price=None, order_type="LIMIT", size=None):
        """
        Close the position that the EXCHANGE reports, not the one we remember.

        Works on a freshly constructed OrderManager (the restart case) because
        it never reads self.entry_order. Refuses to invent a close order when
        the account is flat, and refuses to guess when the position query
        failed.

        Args:
            exit_price: Exit price (required for LIMIT orders)
            order_type: LIMIT or MARKET
            size: Optional partial close size; clamped to the real position

        Returns:
            Result dict - see ExitStatus. result['ok'] is True only when a
            close order was actually accepted by the exchange.
        """
        # Non-blocking: if an exit is already running, the second alert is a
        # duplicate. Closing again would flip us into an opposite position.
        if not self._exit_lock.acquire(blocking=False):
            detail = f"An exit for {self.symbol} is already in flight; ignoring duplicate"
            logger.warning(detail)
            return self._exit_result(ExitStatus.BUSY, detail)

        try:
            if not self._ensure_product_id():
                detail = f"Product {self.symbol} not available on this exchange host"
                logger.error(detail)
                return self._exit_result(ExitStatus.NO_PRODUCT, detail)

            position = self.get_live_position()

            if not position['known']:
                detail = (
                    f"{position['detail']} - refusing to report success for an exit "
                    f"we could not verify"
                )
                logger.error(detail)
                return self._exit_result(ExitStatus.UNKNOWN, detail)

            live_size = position['size']
            if live_size == 0:
                # The exchange is flat. Anything we still remember is stale.
                self.entry_order = None
                detail = f"No open position on {self.symbol} - nothing to close"
                logger.warning(detail)
                return self._exit_result(ExitStatus.FLAT, detail)

            exit_side = "SELL" if live_size > 0 else "BUY"
            close_size = abs(live_size)

            if size is not None:
                try:
                    requested = abs(int(float(size)))
                except (TypeError, ValueError):
                    detail = f"Invalid exit size {size!r}"
                    logger.error(detail)
                    return self._exit_result(ExitStatus.INVALID_SIZE, detail)
                if requested == 0:
                    detail = "Exit size of 0 would close nothing"
                    logger.error(detail)
                    return self._exit_result(ExitStatus.INVALID_SIZE, detail)
                # Never send more than we hold - the overflow would open an
                # opposite position.
                close_size = min(requested, close_size)

            order_response = self.api.place_order(
                product_id=self.product_id,
                side=exit_side,
                size=close_size,
                price=exit_price,
                order_type=order_type
            )

            if not order_response or (
                isinstance(order_response, dict) and order_response.get('success') is False
            ):
                detail = (
                    f"Exchange rejected the close order ({exit_side} {close_size} "
                    f"{self.symbol}) - the position is STILL OPEN"
                )
                logger.error(detail)
                return self._exit_result(
                    ExitStatus.FAILED, detail, side=exit_side, size=close_size
                )

            self.exit_order = {
                'response': order_response,
                'exit_side': exit_side,
                'exit_price': exit_price,
                'timestamp': datetime.now(),
                'status': OrderStatus.PENDING.value,
                'size': close_size
            }
            if close_size >= abs(live_size):
                self.entry_order = None

            detail = f"Closing {close_size} {self.symbol} with a {exit_side} order"
            logger.info(f"Exit order placed: {exit_side} {close_size} @ {exit_price or 'market'}")
            return self._exit_result(
                ExitStatus.CLOSED, detail, side=exit_side,
                size=close_size, response=order_response
            )

        except Exception as e:
            detail = f"Error placing exit order: {str(e)}"
            logger.error(detail)
            return self._exit_result(ExitStatus.FAILED, detail)
        finally:
            self._exit_lock.release()

    def place_exit_order(self, exit_price=None, order_type="LIMIT", size=None):
        """
        Place exit order to close the live position.

        Kept for callers (trading_bot.py) that only need truthy/falsy. Use
        exit_position() when you need to know *why* an exit did nothing.

        Returns:
            Order response, or None if nothing was closed.
        """
        result = self.exit_position(exit_price=exit_price, order_type=order_type, size=size)
        if result['ok']:
            return result['response']

        logger.warning(f"Exit did not close anything ({result['status']}): {result['detail']}")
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
        Refresh current position information from the exchange.

        Returns:
            Raw position row, or None when flat/unknown
        """
        try:
            position = self.get_live_position()
            if position['known'] and position['size'] != 0:
                self.current_position = position['raw']
                logger.debug(f"Position updated: {position['raw']}")
                return position['raw']

            if position['known']:
                self.current_position = None

            return None

        except Exception as e:
            logger.error(f"Error updating position: {str(e)}")
            return None

    def has_open_position(self):
        """
        Convenience helper for startup reconciliation.

        Returns:
            True if the exchange reports an open position, False if flat,
            None if the position could not be read.
        """
        position = self.get_live_position()
        if not position['known']:
            return None
        return position['size'] != 0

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
