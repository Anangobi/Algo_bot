import requests
import hmac
import hashlib
import json
import time
from urllib.parse import urlencode
from datetime import datetime
from logger import setup_logger
import config

logger = setup_logger(__name__)

class DeltaExchangeAPI:
    """
    Delta Exchange API wrapper for placing and managing orders
    """
    
    def __init__(self, api_key, api_secret, base_url=None, signing_mode=None):
        """
        Initialize Delta Exchange API client

        Args:
            api_key: Your Delta Exchange API key
            api_secret: Your Delta Exchange API secret
            base_url: Base URL for Delta Exchange API. Defaults to
                      config.DELTA_API_BASE_URL (which reads DELTA_API_BASE_URL
                      from .env). API keys are host-specific - pointing at the
                      wrong host yields {"error":{"code":"invalid_api_key"}}.
        """
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = (base_url or getattr(
            config, 'DELTA_API_BASE_URL', 'https://cdn-ind.testnet.deltaex.org'
        )).rstrip('/')
        logger.info(f"Delta API host: {self.base_url}")
        self.session = requests.Session()
        self.session.headers.update({
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        })
        # Determine signing mode
        self.signing_mode = signing_mode or getattr(config, 'SIGNING_MODE', 'body_timestamp')
    
    def _generate_signature(self, method, endpoint, request_body, timestamp, query_string=""):
        """
        Generate HMAC SHA256 signature for request

        Args:
            method: HTTP method (GET, POST, ...)
            endpoint: API path, e.g. "/v2/orders"
            request_body: Request body as string ("" for GET)
            timestamp: Unix timestamp in SECONDS (Delta rejects milliseconds
                       with "expired_signature")
            query_string: Query string including the leading "?", or ""

        Returns:
            Signature string
        """
        body = request_body or ""
        mode = self.signing_mode

        if mode == "delta_v2":
            # Delta Exchange v2: method + timestamp + path + query + body
            message = f"{method.upper()}{timestamp}{endpoint}{query_string}{body}"
        elif mode == "body_timestamp":
            message = f"{body}{timestamp}"
        elif mode == "path_body_timestamp":
            message = f"{endpoint}{body}{timestamp}"
        elif mode == "method_path_body_timestamp":
            message = f"{method.upper()}{endpoint}{body}{timestamp}"
        else:
            message = f"{method.upper()}{timestamp}{endpoint}{query_string}{body}"

        signature = hmac.new(
            self.api_secret.encode(),
            message.encode(),
            hashlib.sha256
        ).hexdigest()
        return signature
    
    def _make_request(self, method, endpoint, data=None, auth=True):
        """
        Make authenticated request to Delta Exchange API
        
        Args:
            method: HTTP method (GET, POST, etc.)
            endpoint: API endpoint
            data: Request data
            auth: Whether to include authentication
            
        Returns:
            Response JSON or None
        """
        url = f"{self.base_url}{endpoint}"
        # Delta expects SECONDS. Milliseconds are rejected as "expired_signature".
        timestamp = str(int(time.time()))

        headers = {}
        query_string = ""
        request_body = ""

        if method == "GET" and data:
            query_string = "?" + urlencode(data)
        elif method == "POST" and data:
            # Sign exactly the bytes we send, so serialization can't drift.
            request_body = json.dumps(data, separators=(',', ':'))

        if auth:
            signature = self._generate_signature(
                method, endpoint, request_body, timestamp, query_string
            )

            headers = {
                'api-key': self.api_key,
                'signature': signature,
                'timestamp': timestamp,
                # Delta rejects requests without a User-Agent.
                'User-Agent': 'algo-bot-python',
                'Content-Type': 'application/json',
            }

        try:
            if method == "GET":
                response = self.session.get(url + query_string, headers=headers)
            elif method == "POST":
                response = self.session.post(url, headers=headers, data=request_body)
            else:
                logger.error(f"Unsupported method: {method}")
                return None
            
            # Accept 2xx as success
            if 200 <= response.status_code < 300:
                logger.debug(f"{method} {endpoint} - Success {response.status_code}")
                try:
                    return response.json()
                except Exception:
                    return response.text
            else:
                logger.error(f"{method} {endpoint} - Error {response.status_code}: {response.text}")
                return None
                
        except Exception as e:
            logger.error(f"Request failed: {str(e)}")
            return None
    
    def get_products(self):
        """
        Get list of all available products
        
        Returns:
            List of products
        """
        return self._make_request("GET", "/v2/products", auth=False)
    
    def get_product_by_symbol(self, symbol):
        """
        Get product details by symbol
        
        Args:
            symbol: Product symbol (e.g., BTCUSDT, ETHUSDT)
            
        Returns:
            Product details
        """
        try:
            if not symbol:
                return None

            normalized_symbol = symbol.upper().strip()
            products = self.get_products()
            if not products or 'result' not in products:
                return None

            exact_matches = [product for product in products['result'] if product.get('symbol') == normalized_symbol]
            if exact_matches:
                return exact_matches[0]

            # Try fallback matches for symbols with suffixes or different formatting
            simple_symbol = normalized_symbol.split('.')[0]
            fallback_matches = [
                product for product in products['result']
                if product.get('symbol') == simple_symbol
                or product.get('symbol', '').replace('.', '') == normalized_symbol.replace('.', '')
                or product.get('symbol', '').startswith(simple_symbol)
                or product.get('symbol', '').endswith(simple_symbol)
            ]

            if len(fallback_matches) == 1:
                logger.warning(f"Using fallback product symbol {fallback_matches[0].get('symbol')} for requested {symbol}")
                return fallback_matches[0]

            if fallback_matches:
                candidates = [product.get('symbol') for product in fallback_matches]
                logger.warning(f"Multiple product candidates found for {symbol}: {candidates}")

            return None
        except Exception as e:
            logger.error(f"Error getting product: {str(e)}")
            return None
    
    def get_account(self):
        """
        Get account information
        
        Returns:
            Account details
        """
        return self._make_request("GET", "/v2/account", auth=True)
    
    def get_balances(self):
        """
        Get account balances
        
        Returns:
            List of balances
        """
        return self._make_request("GET", "/v2/balances", auth=True)
    
    def get_orders(self, product_id=None):
        """
        Get active orders
        
        Args:
            product_id: Optional product ID to filter orders
            
        Returns:
            List of orders
        """
        data = {}
        if product_id:
            data['product_id'] = product_id
        
        return self._make_request("GET", "/v2/orders", data=data, auth=True)
    
    def place_order(self, product_id, side, size, price=None, order_type="LIMIT"):
        """
        Place an order
        
        Args:
            product_id: Product ID
            side: BUY or SELL
            size: Order size
            price: Order price (required for LIMIT orders)
            order_type: LIMIT or MARKET
            
        Returns:
            Order response
        """
        # Delta's wire format is lowercase and uses its own enum names. Sending
        # "BUY"/"MARKET" gets rejected with:
        #   bad_schema: Allowed values are buy,sell / limit_order,market_order
        # Callers keep using the BUY/SELL + LIMIT/MARKET vocabulary; we translate.
        side_map = {"BUY": "buy", "SELL": "sell"}
        type_map = {
            "LIMIT": "limit_order",
            "MARKET": "market_order",
            # tolerate callers that already pass Delta's own names
            "LIMIT_ORDER": "limit_order",
            "MARKET_ORDER": "market_order",
        }

        wire_side = side_map.get(str(side).upper().strip())
        if not wire_side:
            logger.error(f"Invalid side {side!r} - expected BUY or SELL")
            return None

        wire_type = type_map.get(str(order_type).upper().strip())
        if not wire_type:
            logger.error(f"Invalid order_type {order_type!r} - expected LIMIT or MARKET")
            return None

        data = {
            "product_id": int(product_id),
            "side": wire_side,
            "size": int(size),
            "order_type": wire_type,
        }

        if wire_type == "limit_order":
            if price is None:
                logger.error("Price is required for LIMIT orders")
                return None
            # Delta expects limit_price as a string, not a float named "price".
            data["limit_price"] = str(price)

        logger.info(f"Placing {wire_side} {wire_type} for {size} units at {price or 'market'}")
        return self._make_request("POST", "/v2/orders", data=data, auth=True)
    
    def place_buy_order(self, product_id, size, price=None, order_type="LIMIT"):
        """
        Place a buy order
        
        Args:
            product_id: Product ID
            size: Order size
            price: Order price
            order_type: LIMIT or MARKET
            
        Returns:
            Order response
        """
        return self.place_order(product_id, "BUY", size, price, order_type)
    
    def place_sell_order(self, product_id, size, price=None, order_type="LIMIT"):
        """
        Place a sell order
        
        Args:
            product_id: Product ID
            size: Order size
            price: Order price
            order_type: LIMIT or MARKET
            
        Returns:
            Order response
        """
        return self.place_order(product_id, "SELL", size, price, order_type)
    
    def cancel_order(self, order_id):
        """
        Cancel an order
        
        Args:
            order_id: Order ID to cancel
            
        Returns:
            Cancel response
        """
        data = {"id": order_id}
        logger.info(f"Cancelling order {order_id}")
        return self._make_request("POST", f"/v2/orders/{order_id}/cancel", data=data, auth=True)
    
    def get_order(self, order_id):
        """
        Get order details
        
        Args:
            order_id: Order ID
            
        Returns:
            Order details
        """
        return self._make_request("GET", f"/v2/orders/{order_id}", auth=True)
    
    def get_positions(self):
        """
        Get open positions
        
        Returns:
            List of positions
        """
        return self._make_request("GET", "/v2/positions", auth=True)
    
    def get_position_by_symbol(self, symbol):
        """
        Get position for a specific symbol
        
        Args:
            symbol: Product symbol
            
        Returns:
            Position details or None
        """
        try:
            positions = self.get_positions()
            if positions and 'result' in positions:
                for position in positions['result']:
                    if position.get('symbol') == symbol:
                        return position
            return None
        except Exception as e:
            logger.error(f"Error getting position: {str(e)}")
            return None
    
    def close_position(self, product_id, size, price=None, order_type="LIMIT"):
        """
        Close a position
        
        Args:
            product_id: Product ID
            size: Size to close
            price: Close price
            order_type: LIMIT or MARKET
            
        Returns:
            Order response
        """
        # Determine the opposite side based on current position
        try:
            position = self.get_positions()
            if position and 'result' in position:
                for pos in position['result']:
                    if pos.get('product_id') == product_id:
                        side = "SELL" if pos.get('size', 0) > 0 else "BUY"
                        return self.place_order(product_id, side, size, price, order_type)
            
            logger.warning(f"No position found for product {product_id}")
            return None
            
        except Exception as e:
            logger.error(f"Error closing position: {str(e)}")
            return None
    
    def test_connection(self):
        """
        Test API connection
        
        Returns:
            True if connection successful
        """
        try:
            response = self.get_products()
            return response is not None
        except Exception as e:
            logger.error(f"Connection test failed: {str(e)}")
            return False
