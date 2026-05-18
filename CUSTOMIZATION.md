# Signal Detection Customization Guide

This guide helps you customize the signal detection to match your personal trading strategy.

## Understanding Your Strategy

Before implementing, clearly define:

1. **What creates a BUY signal?**
   - Specific indicator crossover?
   - Price pattern?
   - Color arrow on chart?
   - Alert text?

2. **What creates a SELL signal?**
   - Reverse of BUY?
   - Different indicator?
   - Different pattern?

3. **What creates an EXIT signal?**
   - Stop loss level?
   - Take profit target?
   - Opposite of entry indicator?
   - Specific RSI level?

## Signal Detection Methods

### Method 1: Color Detection (Current Implementation)

Best for: Colored arrows, indicators, or overlays

**File**: `signal_detector.py`

```python
def _detect_custom_signals(self, image):
    # 1. Convert image to HSV color space
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    
    # 2. Define color ranges for your signals
    buy_color = cv2.inRange(hsv, lower_bound, upper_bound)
    
    # 3. Find colored pixels/shapes
    contours, _ = cv2.findContours(buy_color, ...)
    
    # 4. If found, return signal
    return {'signal_type': 'BUY', ...}
```

To calibrate colors:

```python
import cv2
import numpy as np

# Load a chart screenshot
img = cv2.imread('chart_screenshot.png')
hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)

# Find pixel color where your signal is
# Edit the image in Paint to get exact pixel location
# Then use OpenCV to find HSV values at that location

# Print HSV values
print(f"HSV: {hsv[y, x]}")
```

### Method 2: OCR Text Detection

Best for: Alert boxes, text-based signals

Install tesseract:
```bash
# Ubuntu/Debian
sudo apt-get install tesseract-ocr

# macOS
brew install tesseract
```

Install Python package:
```bash
pip install pytesseract
```

Implementation:
```python
import pytesseract
from PIL import Image

def _detect_text_signals(self, image_path):
    img = Image.open(image_path)
    text = pytesseract.image_to_string(img)
    
    if "BUY" in text:
        return {'signal_type': 'BUY'}
    elif "SELL" in text:
        return {'signal_type': 'SELL'}
    elif "EXIT" in text:
        return {'signal_type': 'EXIT'}
    
    return None
```

### Method 3: Indicator Pattern Detection

Best for: Moving averages, RSI, Bollinger Bands

```python
def _detect_pattern_signals(self, image):
    # 1. Extract chart area
    # 2. Analyze price lines
    # 3. Detect crossovers or patterns
    
    # Example: Detect if price crosses moving average
    chart_pixels = extract_chart_area(image)
    ma_pixels = extract_moving_average(chart_pixels)
    price_pixels = extract_price_line(chart_pixels)
    
    if price_crosses_above(price_pixels, ma_pixels):
        return {'signal_type': 'BUY'}
```

### Method 4: Image Template Matching

Best for: Specific icons or shapes

```python
import cv2

def _detect_arrow_signals(self, image):
    # Load template images of your arrows
    buy_arrow = cv2.imread('buy_arrow.png', 0)
    sell_arrow = cv2.imread('sell_arrow.png', 0)
    
    # Convert to grayscale
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    
    # Match templates
    res_buy = cv2.matchTemplate(gray, buy_arrow, cv2.TM_CCOEFF)
    min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(res_buy)
    
    if max_val > threshold:
        return {'signal_type': 'BUY', 'position': max_loc}
```

## Step-by-Step Implementation

### Step 1: Capture Reference Screenshots

```python
from tradingview_monitor import TradingViewMonitor

monitor = TradingViewMonitor()
monitor.start("https://www.tradingview.com/chart/BTCUSDT")

# Trigger your signals manually
input("Position chart to show BUY signal, then press Enter")
monitor.take_screenshot("buy_signal.png")

input("Position chart to show SELL signal, then press Enter")
monitor.take_screenshot("sell_signal.png")

input("Position chart to show EXIT signal, then press Enter")
monitor.take_screenshot("exit_signal.png")

monitor.close()
```

### Step 2: Analyze Signal Characteristics

```python
import cv2
import numpy as np
from PIL import Image
import pytesseract

# Load your signal screenshots
buy_img = cv2.imread('buy_signal.png')

# Method 1: Color Analysis
hsv = cv2.cvtColor(buy_img, cv2.COLOR_BGR2HSV)
print("HSV values in signal area:", hsv[100:200, 100:200])

# Method 2: Text Analysis
pil_img = Image.open('buy_signal.png')
text = pytesseract.image_to_string(pil_img)
print("Text in signal:", text)

# Method 3: Shape Analysis
gray = cv2.cvtColor(buy_img, cv2.COLOR_BGR2GRAY)
contours, _ = cv2.findContours(gray, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
for contour in contours:
    area = cv2.contourArea(contour)
    print(f"Shape area: {area}")
```

### Step 3: Implement Detection

Edit `signal_detector.py`:

```python
def _detect_custom_signals(self, image):
    """Your custom signal detection logic"""
    
    # Example using multiple methods
    
    # Method 1: Try text detection
    text_signal = self._detect_by_text(image)
    if text_signal:
        return text_signal
    
    # Method 2: Try color detection
    color_signal = self._detect_by_color(image)
    if color_signal:
        return color_signal
    
    # Method 3: Try shape detection
    shape_signal = self._detect_by_shape(image)
    if shape_signal:
        return shape_signal
    
    return None

def _detect_by_text(self, image):
    """Detect signals based on text"""
    pil_img = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    text = pytesseract.image_to_string(pil_img)
    
    if "BUY" in text.upper():
        return {'signal_type': 'BUY'}
    # ... add more conditions
    
    return None

def _detect_by_color(self, image):
    """Detect signals based on color"""
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    
    # Your custom color ranges
    buy_mask = cv2.inRange(hsv, 
        np.array([35, 100, 100]),   # Lower HSV
        np.array([85, 255, 255])    # Upper HSV
    )
    
    if cv2.countNonZero(buy_mask) > 100:  # Threshold
        return {'signal_type': 'BUY'}
    
    return None
```

### Step 4: Test and Refine

```python
from signal_detector import SignalDetector

detector = SignalDetector()

# Test on your screenshots
signal = detector.detect_signal('buy_signal.png')
print(f"Detected: {signal}")

# Refine color ranges if needed
detector.set_custom_colors(
    'BUY',
    np.array([35, 100, 100]),   # Lower HSV
    np.array([85, 255, 255])    # Upper HSV
)

# Test again
signal = detector.detect_signal('buy_signal.png')
print(f"Detected: {signal}")
```

## Common Signal Types

### Indicator-Based Signals

```python
def _detect_moving_average_cross(self, image):
    """Detect when price crosses moving average"""
    # Extract price line and MA line
    # Check if they intersect
    # Return signal based on crossover direction
    pass

def _detect_rsi_signal(self, image):
    """Detect RSI oversold/overbought"""
    # Extract RSI values from indicator panel
    # Check if RSI < 30 (oversold = buy) or RSI > 70 (overbought = sell)
    pass
```

### Price Action Signals

```python
def _detect_breakout(self, image):
    """Detect price breakout from support/resistance"""
    # Find price lines
    # Detect if price breaks above/below key levels
    pass

def _detect_reversal_pattern(self, image):
    """Detect reversal patterns"""
    # Identify head and shoulders, double top/bottom, etc.
    pass
```

### Alert Box Signals

```python
def _detect_alert_box(self, image):
    """Detect alert notifications"""
    # Look for alert box in specific area
    # Extract and parse alert text
    # Map alert message to signal type
    
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    
    # Look in upper right corner for alerts
    alert_region = gray[0:200, -300:]
    
    # If alert box detected, extract text
    if cv2.countNonZero(alert_region) > threshold:
        text = pytesseract.image_to_string(alert_region)
        # Parse text for BUY/SELL/EXIT
```

## Fine-Tuning

### Adjusting Sensitivity

```python
# Increase sensitivity (more false positives, fewer missed signals)
area_threshold = 50  # Lower = more sensitive

# Decrease sensitivity (fewer false positives, more missed signals)
area_threshold = 500  # Higher = less sensitive
```

### Confidence Scoring

```python
def _detect_custom_signals(self, image):
    # Return confidence score (0.0 - 1.0)
    return {
        'signal_type': 'BUY',
        'confidence': 0.95,  # 95% confidence
        'position': {'x': 100, 'y': 200}
    }
```

Only act on high-confidence signals:

```python
if signal and signal.get('confidence', 0) > 0.8:
    self._process_signal(signal)
```

## Debugging Tips

```python
import cv2

# Save detection results for analysis
image = cv2.imread('chart.png')
hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
mask = cv2.inRange(hsv, lower, upper)

cv2.imwrite('mask_result.png', mask)

# Check contours found
contours, _ = cv2.findContours(mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
print(f"Found {len(contours)} contours")

# Draw contours for visualization
output = image.copy()
cv2.drawContours(output, contours, -1, (0, 255, 0), 2)
cv2.imwrite('contours_detected.png', output)
```

## Strategy-Specific Examples

### Bollinger Bands Strategy

```python
def _detect_bollinger_band_signal(self, image):
    """
    BUY when price touches lower band
    SELL when price touches upper band
    EXIT when price crosses middle band
    """
    # Extract BB indicator from chart
    # Find upper, middle, lower lines
    # Check price position relative to bands
    pass
```

### Moving Average Crossover Strategy

```python
def _detect_ma_crossover(self, image):
    """
    BUY when fast MA crosses above slow MA
    SELL when fast MA crosses below slow MA
    EXIT when price reverses
    """
    # Extract fast MA (e.g., 10-period)
    # Extract slow MA (e.g., 50-period)
    # Detect crossover points
    pass
```

### Custom Alert Integration

If you use TradingView alerts, modify the approach:

```python
def _detect_alert_signals(self, image):
    """Detect TradingView alert notifications"""
    # Alerts appear in browser notifications
    # Can also use Chrome DevTools for better integration
    pil_img = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    text = pytesseract.image_to_string(pil_img)
    
    if "BUY_SIGNAL" in text:
        return {'signal_type': 'BUY'}
    # ... more conditions
```

## Testing Your Strategy

```python
# test_strategy.py
from signal_detector import SignalDetector
import os

detector = SignalDetector()

# Test on all screenshots
test_dir = './screenshots'
for filename in os.listdir(test_dir):
    if filename.endswith('.png'):
        signal = detector.detect_signal(os.path.join(test_dir, filename))
        print(f"{filename}: {signal}")
```

Run tests:
```bash
python test_strategy.py
```

## Additional Resources

- OpenCV Documentation: https://docs.opencv.org/
- Tesseract OCR: https://github.com/UB-Mannheim/tesseract/wiki
- NumPy Guide: https://numpy.org/doc/

Start simple and gradually add complexity as you test and refine your detection logic!
