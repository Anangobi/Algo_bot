# Example Strategy Configurations

This file shows different ways to configure and run the trading bot for different strategies.

## Example 1: Simple Color Arrow Strategy

If your strategy shows colored arrows on the chart:

**File: `signal_detector.py`**

```python
def _detect_custom_signals(self, image):
    """Detect colored arrow signals on chart"""
    import cv2
    import numpy as np
    
    # Convert to HSV color space
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    
    # Define color ranges for your arrows
    # BUY: Green arrow
    buy_lower = np.array([35, 100, 100])    # HSV lower bound
    buy_upper = np.array([85, 255, 255])    # HSV upper bound
    buy_mask = cv2.inRange(hsv, buy_lower, buy_upper)
    
    # SELL: Red arrow
    sell_lower = np.array([0, 100, 100])
    sell_upper = np.array([10, 255, 255])
    sell_mask = cv2.inRange(hsv, sell_lower, sell_upper)
    
    # EXIT: Yellow arrow
    exit_lower = np.array([20, 100, 100])
    exit_upper = np.array([30, 255, 255])
    exit_mask = cv2.inRange(hsv, exit_lower, exit_upper)
    
    # Check which signal is present
    if cv2.countNonZero(buy_mask) > 100:
        return {'signal_type': 'BUY', 'confidence': 0.9}
    elif cv2.countNonZero(sell_mask) > 100:
        return {'signal_type': 'SELL', 'confidence': 0.9}
    elif cv2.countNonZero(exit_mask) > 100:
        return {'signal_type': 'EXIT', 'confidence': 0.9}
    
    return None
```

**File: `trading_bot.py`**

```python
def main():
    # Configure for your chart
    TRADINGVIEW_URL = "https://www.tradingview.com/chart/BTCUSDT"
    PRODUCT_SYMBOL = "BTCUSDT"
    POSITION_SIZE = 0.5  # Start small
    
    bot = TradingBot(TRADINGVIEW_URL, PRODUCT_SYMBOL, POSITION_SIZE)
    bot.run(duration=3600)  # Run for 1 hour
```

---

## Example 2: TradingView Alert Text Strategy

If you use TradingView alert notifications with text:

**Install dependency:**
```bash
pip install pytesseract
```

**File: `signal_detector.py`**

```python
def _detect_custom_signals(self, image):
    """Detect signals from TradingView alert text"""
    import pytesseract
    from PIL import Image
    import cv2
    
    # Convert to PIL Image
    pil_img = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    
    # Extract text from image
    text = pytesseract.image_to_string(pil_img)
    text = text.upper()
    
    # Look for specific alert text
    if "BUY_SIGNAL" in text or "GO_LONG" in text:
        return {'signal_type': 'BUY', 'confidence': 0.95}
    elif "SELL_SIGNAL" in text or "GO_SHORT" in text:
        return {'signal_type': 'SELL', 'confidence': 0.95}
    elif "EXIT_POSITION" in text or "CLOSE_TRADE" in text:
        return {'signal_type': 'EXIT', 'confidence': 0.95}
    
    return None
```

---

## Example 3: Moving Average Crossover Strategy

For strategies based on moving average crossovers:

**File: `signal_detector.py`**

```python
def _detect_custom_signals(self, image):
    """Detect moving average crossover signals"""
    import cv2
    import numpy as np
    
    # This is a simplified example
    # In reality, you'd need to extract and analyze the MA lines
    
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    
    # Find the indicator panel (bottom part of chart)
    indicator_region = gray[800:1000, 100:1900]
    
    # Simple threshold to detect crossover
    # When MAs cross, there's a change in pixel pattern
    change = cv2.Canny(indicator_region, 100, 200)
    
    # Count edges (crossover = high edge count)
    edge_count = cv2.countNonZero(change)
    
    if edge_count > 1000:  # Crossover detected
        # Determine direction (simplified)
        # In practice, track previous state to know if crossing up/down
        return {'signal_type': 'BUY', 'confidence': 0.7}
    
    return None
```

---

## Example 4: Multi-Method Confirmation Strategy

Use multiple methods together for better accuracy:

**File: `signal_detector.py`**

```python
def _detect_custom_signals(self, image):
    """Detect signals using multiple methods"""
    
    # Method 1: Check for colored arrows
    arrow_signal = self._detect_arrow_signal(image)
    if arrow_signal and arrow_signal.get('confidence', 0) > 0.8:
        return arrow_signal
    
    # Method 2: Check for text alerts
    text_signal = self._detect_text_signal(image)
    if text_signal and text_signal.get('confidence', 0) > 0.8:
        return text_signal
    
    # Method 3: Check for pattern
    pattern_signal = self._detect_pattern_signal(image)
    if pattern_signal and pattern_signal.get('confidence', 0) > 0.8:
        return pattern_signal
    
    return None

def _detect_arrow_signal(self, image):
    """Detect colored arrow signals"""
    # ... arrow detection code ...
    pass

def _detect_text_signal(self, image):
    """Detect text-based signals"""
    # ... text detection code ...
    pass

def _detect_pattern_signal(self, image):
    """Detect pattern-based signals"""
    # ... pattern detection code ...
    pass
```

---

## Example 5: Price Level Strategy

For strategies that rely on specific price levels:

**File: `signal_detector.py` with price extraction**

```python
def _detect_custom_signals(self, image):
    """Detect signals based on price levels"""
    import cv2
    import numpy as np
    
    # Extract current price from chart
    # Look at the top-right corner where price is displayed
    price_region = image[50:150, 1700:1900]
    
    current_price = self._extract_price_from_image(price_region)
    
    if current_price is None:
        return None
    
    # Define your trading levels
    BUY_LEVEL = 50000
    SELL_LEVEL = 52000
    EXIT_LEVEL = 51000
    
    if current_price <= BUY_LEVEL:
        return {'signal_type': 'BUY', 'confidence': 0.85}
    elif current_price >= SELL_LEVEL:
        return {'signal_type': 'SELL', 'confidence': 0.85}
    elif current_price == EXIT_LEVEL:
        return {'signal_type': 'EXIT', 'confidence': 0.85}
    
    return None

def _extract_price_from_image(self, image_region):
    """Extract numeric price from image region"""
    import pytesseract
    from PIL import Image
    import cv2
    
    # Preprocess image for better OCR
    gray = cv2.cvtColor(image_region, cv2.COLOR_BGR2GRAY)
    _, thresh = cv2.threshold(gray, 127, 255, cv2.THRESH_BINARY)
    
    # Extract text
    pil_img = Image.fromarray(thresh)
    text = pytesseract.image_to_string(pil_img)
    
    # Parse price from text
    try:
        price = float(text.strip())
        return price
    except:
        return None
```

---

## Example 6: RSI-Based Strategy

For RSI-based buy/sell signals:

**File: `signal_detector.py`**

```python
def _detect_custom_signals(self, image):
    """Detect signals based on RSI indicator"""
    import cv2
    import numpy as np
    
    # Extract RSI indicator area (usually bottom of chart)
    rsi_region = image[850:950, 100:1900]
    
    gray = cv2.cvtColor(rsi_region, cv2.COLOR_BGR2GRAY)
    
    # Find RSI line position
    # RSI indicator has values 0-100
    # Area above 70 = oversold
    # Area below 30 = overbought
    
    # Analyze pixel distribution in RSI region
    # Top area = high RSI values
    # Bottom area = low RSI values
    
    top_region = gray[0:30, :]
    bottom_region = gray[50:80, :]
    
    top_intensity = np.mean(top_region)
    bottom_intensity = np.mean(bottom_region)
    
    if bottom_intensity > 150:  # RSI < 30 (oversold, BUY)
        return {'signal_type': 'BUY', 'confidence': 0.8}
    elif top_intensity > 150:   # RSI > 70 (overbought, SELL)
        return {'signal_type': 'SELL', 'confidence': 0.8}
    
    return None
```

---

## Example 7: Custom Webhook Alert Strategy

Integrate with TradingView webhooks:

**File: `alert_receiver.py` (New)**

```python
from flask import Flask, request
import json

app = Flask(__name__)

signals = []

@app.route('/webhook', methods=['POST'])
def receive_alert():
    """Receive alert from TradingView"""
    data = request.json
    
    # Process alert
    if data.get('action') == 'BUY':
        signals.append({'signal_type': 'BUY', 'timestamp': time.time()})
    elif data.get('action') == 'SELL':
        signals.append({'signal_type': 'SELL', 'timestamp': time.time()})
    elif data.get('action') == 'EXIT':
        signals.append({'signal_type': 'EXIT', 'timestamp': time.time()})
    
    return {'status': 'received'}

def get_latest_signal():
    """Get latest signal from webhook"""
    if signals:
        return signals.pop(0)
    return None
```

**In `signal_detector.py`:**

```python
from alert_receiver import get_latest_signal

def _detect_custom_signals(self, image):
    """Get signal from webhook"""
    signal = get_latest_signal()
    return signal
```

---

## Configuration Examples

### Aggressive Trading (Small Position, High Frequency)

```python
# config.py
SIGNAL_CHECK_INTERVAL = 3  # Check every 3 seconds
DEFAULT_POSITION_SIZE = 0.1  # Small position
ENTRY_ORDER_TYPE = "MARKET"  # Instant execution
EXIT_ORDER_TYPE = "MARKET"
```

### Conservative Trading (Large Position, Low Frequency)

```python
# config.py
SIGNAL_CHECK_INTERVAL = 30  # Check every 30 seconds
DEFAULT_POSITION_SIZE = 1  # Larger position
ENTRY_ORDER_TYPE = "LIMIT"  # Price control
EXIT_ORDER_TYPE = "LIMIT"
```

### Scalping Strategy (Very Small, Very Frequent)

```python
# config.py
SIGNAL_CHECK_INTERVAL = 1  # Check every 1 second
DEFAULT_POSITION_SIZE = 0.01  # Tiny position
ENTRY_ORDER_TYPE = "MARKET"  # Instant
EXIT_ORDER_TYPE = "MARKET"
ORDER_TIMEOUT = 60  # 1 minute timeout
```

### Swing Trading (Larger Position, Low Frequency)

```python
# config.py
SIGNAL_CHECK_INTERVAL = 60  # Check every 1 minute
DEFAULT_POSITION_SIZE = 5  # Larger position
ENTRY_ORDER_TYPE = "LIMIT"  # Price discipline
EXIT_ORDER_TYPE = "LIMIT"
ORDER_TIMEOUT = 3600  # 1 hour timeout
```

---

## Testing Your Custom Strategy

```python
# test_strategy.py
from signal_detector import SignalDetector
import os

detector = SignalDetector()

# Test on sample screenshots
test_images = [
    'screenshots/buy_signal.png',
    'screenshots/sell_signal.png',
    'screenshots/exit_signal.png'
]

for img_path in test_images:
    if os.path.exists(img_path):
        signal = detector.detect_signal(img_path)
        print(f"{img_path}: {signal}")
```

Run: `python test_strategy.py`

---

## Tips for Strategy Implementation

1. **Start Simple**: Begin with one signal detection method
2. **Test First**: Verify on screenshots before running live
3. **Add Confidence**: Include confidence scores in signals
4. **Add Filtering**: Prevent false signals with additional checks
5. **Log Everything**: Track what the detector sees
6. **Iterate**: Refine based on actual results

Choose the example that closest matches your trading strategy and customize from there!
