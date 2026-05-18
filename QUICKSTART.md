# Quick Start Guide

Get your trading bot up and running in 10 minutes!

## Prerequisites

- Python 3.8+
- Chrome browser installed
- Delta Exchange account
- API credentials from Delta Exchange

## 5-Minute Setup

### 1. Install Dependencies

```bash
cd /home/gobi/Desktop/trading
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure API Credentials

```bash
# Copy the example file
cp .env.example .env

# Edit .env with your credentials
# DELTA_API_KEY=your_key_here
# DELTA_API_SECRET=your_secret_here
```

**Get your credentials:**
1. Visit https://www.delta.exchange
2. Login → Settings → API
3. Create new API key
4. Copy Key and Secret to `.env`

### 3. Configure Your Trading Pair

Edit `trading_bot.py`:

```python
def main():
    TRADINGVIEW_URL = "https://www.tradingview.com/chart/BTCUSDT"  # ← Change this
    PRODUCT_SYMBOL = "BTCUSDT"  # ← And this
    POSITION_SIZE = 1  # ← Adjust position size
```

### 4. Customize Signal Detection

Before running, you need to teach the bot how to recognize your signals.

See [CUSTOMIZATION.md](CUSTOMIZATION.md) for detailed instructions on:
- Color detection
- Text detection
- Pattern recognition
- Custom alert integration

### 5. Run the Bot

```bash
python trading_bot.py
```

The bot will:
1. Open Chrome with your TradingView chart
2. Start monitoring for signals
3. Log all activity to `./logs/`

Stop the bot: Press `Ctrl+C` in the terminal

## Folder Structure After Setup

```
trading/
├── venv/                    # Virtual environment
├── screenshots/             # Chart screenshots
├── logs/                    # Trading logs
├── .env                     # Your API credentials (private!)
├── .env.example             # Template (safe to share)
├── config.py
├── logger.py
├── tradingview_monitor.py
├── signal_detector.py
├── delta_exchange_api.py
├── order_manager.py
├── trading_bot.py           # Main bot
├── CUSTOMIZATION.md         # Customization guide
├── README.md
└── requirements.txt
```

## First Run Checklist

- [ ] API credentials set in `.env`
- [ ] TradingView URL configured in `trading_bot.py`
- [ ] Signal detection customized for your strategy
- [ ] Screenshots captured of your signals
- [ ] Tested signal detection on screenshots
- [ ] Position size set appropriately
- [ ] Logged in to TradingView in browser (bot will open it)

## Common Commands

```bash
# Activate virtual environment
source venv/bin/activate

# Run the bot
python trading_bot.py

# Monitor logs
tail -f logs/trading_bot_*.log

# Run signal detection test
python signal_detector.py

# Deactivate virtual environment
deactivate
```

## Testing Before Live Trading

### Step 1: Test Signal Detection

Manually test your signal detection:

```python
# test_signals.py
from signal_detector import SignalDetector
import os

detector = SignalDetector()

# Test on sample screenshots
test_files = ['buy_signal.png', 'sell_signal.png', 'exit_signal.png']

for test_file in test_files:
    if os.path.exists(f"./screenshots/{test_file}"):
        signal = detector.detect_signal(f"./screenshots/{test_file}")
        print(f"{test_file}: {signal}")
```

Run:
```bash
python test_signals.py
```

### Step 2: Test API Connection

```python
# test_api.py
import os
from dotenv import load_dotenv
from delta_exchange_api import DeltaExchangeAPI

load_dotenv()

api = DeltaExchangeAPI(
    os.getenv('DELTA_API_KEY'),
    os.getenv('DELTA_API_SECRET')
)

# Test connection
if api.test_connection():
    print("✓ API connection successful!")
    
    # Get products
    products = api.get_products()
    print(f"✓ Found {len(products['result'])} products")
    
    # Get balances
    balances = api.get_balances()
    print(f"✓ Account balance retrieved")
else:
    print("✗ API connection failed")
```

Run:
```bash
python test_api.py
```

### Step 3: Test with Small Position

When you're confident:
1. Set `POSITION_SIZE = 0.1` (very small)
2. Run the bot for 1-2 hours
3. Monitor logs for activity
4. Check orders in Delta Exchange
5. Verify trades executed correctly

## Customization Examples

### Example 1: Color-Based Arrow Detection

If your strategy uses colored arrows:

```python
# Edit signal_detector.py
def _detect_custom_signals(self, image):
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    
    # Green arrow = BUY
    green_mask = cv2.inRange(hsv, 
        np.array([35, 100, 100]),
        np.array([85, 255, 255])
    )
    
    if cv2.countNonZero(green_mask) > 100:
        return {'signal_type': 'BUY', 'confidence': 0.9}
    
    # Red arrow = SELL
    red_mask = cv2.inRange(hsv,
        np.array([0, 100, 100]),
        np.array([10, 255, 255])
    )
    
    if cv2.countNonZero(red_mask) > 100:
        return {'signal_type': 'SELL', 'confidence': 0.9}
    
    return None
```

### Example 2: Text Alert Detection

If you use TradingView alerts with text:

```python
# Install tesseract first
pip install pytesseract

# Edit signal_detector.py
def _detect_custom_signals(self, image):
    from PIL import Image
    import pytesseract
    
    pil_img = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    text = pytesseract.image_to_string(pil_img)
    
    if "BUY_NOW" in text:
        return {'signal_type': 'BUY', 'confidence': 1.0}
    elif "SELL_NOW" in text:
        return {'signal_type': 'SELL', 'confidence': 1.0}
    elif "CLOSE_POSITION" in text:
        return {'signal_type': 'EXIT', 'confidence': 1.0}
    
    return None
```

### Example 3: Price Level Detection

If your strategy is based on price levels:

```python
def _detect_custom_signals(self, image):
    # Define your price levels
    BUY_LEVEL = 50000
    SELL_LEVEL = 52000
    
    # Extract price from chart (you'll need to implement this)
    current_price = extract_price_from_chart(image)
    
    if current_price <= BUY_LEVEL:
        return {'signal_type': 'BUY', 'confidence': 0.8}
    elif current_price >= SELL_LEVEL:
        return {'signal_type': 'SELL', 'confidence': 0.8}
    
    return None
```

## Troubleshooting

### Problem: No signals detected

**Solution:**
1. Check `screenshots/` folder - are charts being captured?
2. Open a screenshot and look at it
3. Manually verify if your signal is visible
4. Adjust color ranges or detection method
5. See CUSTOMIZATION.md for detailed help

### Problem: Signals detected but no orders placed

**Solution:**
1. Check logs: `tail -f logs/trading_bot_*.log`
2. Verify API credentials in `.env`
3. Check Delta Exchange account balance
4. Verify product symbol is correct
5. Run `test_api.py` to diagnose

### Problem: Wrong orders placed

**Solution:**
1. Verify signal detection is correct
2. Add `print()` statements to debug
3. Check order values in logs
4. Review order_manager.py logic
5. Consider adding confirmation checks

### Problem: Browser won't start

**Solution:**
1. Ensure Chrome is installed
2. Check TradingView URL is valid
3. Try with `HEADLESS = False` in config
4. Test URL manually in browser first

## Performance Tips

1. **Reduce screenshot frequency** if CPU is high:
   ```python
   SIGNAL_CHECK_INTERVAL = 10  # Check every 10 seconds instead of 5
   ```

2. **Use market orders** for faster execution:
   ```python
   order_manager.place_entry_order(order_type="MARKET")
   ```

3. **Add signal confirmation**:
   ```python
   # Only act on signals that appear twice
   if signal['confidence'] > 0.9:
       self._process_signal(signal)
   ```

4. **Optimize color detection** with smaller ROI:
   ```python
   # Only check chart area, not entire screen
   chart_region = image[100:1000, 100:1800]
   ```

## Next Steps

1. **Customize signal detection** for your strategy
2. **Test with small positions** before scaling
3. **Monitor performance** - track wins/losses
4. **Iterate strategy** - adjust signals as needed
5. **Add risk management** - stop loss, take profit

## Support Resources

- **Logs**: Check `./logs/` for detailed error messages
- **CUSTOMIZATION.md**: Detailed guide on customizing signals
- **README.md**: Complete feature reference
- **Python Docs**: https://docs.python.org/3/
- **OpenCV**: https://docs.opencv.org/

## Safety First ⚠️

- Always test thoroughly before live trading
- Start with very small position sizes
- Monitor the bot regularly
- Have a plan to manually stop trading
- Keep your API credentials secure
- Use API key restrictions where available

Happy trading! 🚀
