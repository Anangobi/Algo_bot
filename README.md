# TradingView to Delta Exchange Trading Bot

A Python-based automated trading bot that monitors TradingView charts for buy/sell/exit signals and automatically places orders on Delta Exchange.

## Features

- **TradingView Chart Monitoring**: Automated browser automation to monitor your TradingView charts
- **Signal Detection**: Detects BUY, SELL, and EXIT signals from your custom strategy
- **Delta Exchange Integration**: Automatically places orders using Delta Exchange API
- **Order Management**: Tracks entry and exit orders with status monitoring
- **Comprehensive Logging**: Detailed logs for monitoring and debugging

## Project Structure

```
trading/
├── config.py                    # Configuration settings
├── logger.py                    # Logging setup
├── tradingview_monitor.py       # TradingView chart monitoring
├── signal_detector.py           # Signal detection logic
├── delta_exchange_api.py        # Delta Exchange API wrapper
├── order_manager.py             # Order management
├── trading_bot.py               # Main bot orchestrator
├── requirements.txt             # Python dependencies
├── .env.example                 # Environment variables template
└── README.md                    # This file
```

## Installation

> **Run each command on its own line.** Pasting the whole block as a single line
> into PowerShell produces errors such as
> `The term 'and' is not recognized as the name of a cmdlet`.

### Windows (PowerShell)

```powershell
cd C:\Users\ELCOT\Desktop\Algo_bot
py -3 -m venv venv
venv\Scripts\Activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Then open `.env` and set `DELTA_API_KEY`, `DELTA_API_SECRET`
(and `WEBHOOK_SECRET` if you want webhook authentication):

```powershell
notepad .env
```

If activation is blocked with *"running scripts is disabled on this system"*, run
this once, then re-run `venv\Scripts\Activate`:

```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
```

### Linux / macOS

```bash
cd ~/Desktop/Algo_bot
python3 -m venv venv
source venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
```

Then edit `.env` with your Delta Exchange API credentials.

Get your API credentials from Delta Exchange:
1. Go to https://www.delta.exchange
2. Login to your account
3. Navigate to API Settings
4. Generate API Key and API Secret
5. Update `.env` file with your credentials

## Configuration

### config.py

Edit `config.py` to customize:

```python
# TradingView URL
TRADINGVIEW_URL = "https://www.tradingview.com/chart/BTCUSDT"

# Delta Exchange Settings
DEFAULT_POSITION_SIZE = 1
ENTRY_ORDER_TYPE = "LIMIT"  # or "MARKET"
EXIT_ORDER_TYPE = "LIMIT"   # or "MARKET"

# Signal Detection
SIGNAL_CHECK_INTERVAL = 5  # seconds

# Browser Settings
HEADLESS = False  # Set True to run browser in background
BROWSER_WINDOW_WIDTH = 1920
BROWSER_WINDOW_HEIGHT = 1080
```

## Usage

### Basic Usage

Edit `trading_bot.py` main() function with your settings:

```python
TRADINGVIEW_URL = "https://www.tradingview.com/chart/YOURSYMBOL"
PRODUCT_SYMBOL = "BTCUSDT"
POSITION_SIZE = 1
```

Then run:

```bash
python trading_bot.py
```

### Custom Signal Detection

The bot currently uses basic color detection. To customize for your strategy:

1. **Edit `signal_detector.py`**:
   - Modify `_detect_custom_signals()` method
   - Add your own signal detection logic

2. **Common signal detection methods**:
   - Color detection (arrows, indicators)
   - Text OCR (for alert boxes)
   - Shape detection (patterns)
   - Price action (moving averages, support/resistance)

Example:
```python
def _detect_custom_signals(self, image):
    # Your custom detection logic here
    # Return: {'signal_type': 'BUY'/'SELL'/'EXIT', 'position': {...}, 'confidence': 0-1}
    pass
```

## Workflow

1. **Start the Bot**:
   - Bot opens Chrome with your TradingView chart
   - Initializes Delta Exchange API connection
   - Starts monitoring loop

2. **Signal Detection**:
   - Takes screenshots of chart every N seconds
   - Analyzes for BUY, SELL, or EXIT signals
   - Prevents duplicate signals

3. **Entry Order**:
   - When BUY/SELL signal detected
   - Places limit or market order
   - Tracks order status

4. **Exit Order**:
   - When EXIT signal detected
   - Closes the position with exit order
   - Records trade in history

5. **Monitoring**:
   - Logs all activities
   - Maintains trade history
   - Updates position information

## Key Components

### TradingViewMonitor (`tradingview_monitor.py`)
- Opens and controls browser
- Takes screenshots
- Manages chart interaction

### SignalDetector (`signal_detector.py`)
- Analyzes chart screenshots
- Detects signals (BUY/SELL/EXIT)
- Maintains signal history
- Customizable color ranges

### DeltaExchangeAPI (`delta_exchange_api.py`)
- API authentication
- Place/cancel orders
- Check order status
- Get positions and balances

### OrderManager (`order_manager.py`)
- Manages entry/exit orders
- Tracks position status
- Records trade history
- Handles order cancellations

### TradingBot (`trading_bot.py`)
- Main orchestrator
- Coordinates all components
- Implements trading logic
- Handles signal processing

## Advanced Features

### Custom Entry/Exit Prices

Edit signal handlers in `trading_bot.py`:

```python
def _handle_buy_signal(self, signal):
    # Get current price from chart or API
    current_price = self.get_current_price()
    entry_price = current_price * 1.001  # 0.1% above market
    
    response = self.order_manager.place_entry_order(
        signal_type="BUY",
        entry_price=entry_price,
        order_type="LIMIT"
    )
```

### Custom Order Types

Support for different order types:

```python
# Market Order (immediate execution)
order_manager.place_entry_order(order_type="MARKET")

# Limit Order (specific price)
order_manager.place_entry_order(
    entry_price=50000,
    order_type="LIMIT"
)
```

### Trade History

Access completed trades:

```python
trades = order_manager.get_trade_history()
for trade in trades:
    print(f"Entry: {trade['entry_price']}, Exit: {trade['exit_price']}")
    print(f"P&L: {trade['profit_loss']}")
```

## Logging

Logs are saved to `./logs/` directory with timestamps.

Monitor logs in real-time:

```bash
tail -f logs/trading_bot_*.log
```

## Important Notes

⚠️ **Risk Warning**:
- Test thoroughly on testnet before using with real funds
- Start with small position sizes
- Monitor the bot regularly
- Have a plan for manual intervention if needed

⚠️ **Signal Detection**:
- The color detection is basic - customize it for your strategy
- False signals can occur - add confirmation logic
- Test signal detection before running live

⚠️ **API Credentials**:
- Keep `.env` file private (add to `.gitignore`)
- Don't share API credentials
- Use API key restrictions where possible

## Troubleshooting

### Browser Won't Start
- Ensure Chrome is installed
- Check `HEADLESS` setting
- Verify TradingView URL is correct

### API Connection Fails
- Check API credentials in `.env`
- Verify API key has correct permissions
- Check internet connection

### Signals Not Detected
- Customize signal detection for your strategy
- Adjust color ranges in `signal_detector.py`
- Check screenshot quality
- Verify chart visibility in browser

### Orders Not Placing
- Check Delta Exchange balance
- Verify product symbol is correct
- Check order size limits
- Review logs for error details

## Next Steps

1. **Customize Signal Detection**: Modify `signal_detector.py` for your strategy
2. **Test with Testnet**: Use Delta Exchange testnet before live trading
3. **Optimize Entry/Exit**: Add price logic and confirmation signals
4. **Add Risk Management**: Implement stop-loss and take-profit levels
5. **Monitor Performance**: Track trades and adjust strategy

## Support

For issues:
1. Check logs in `./logs/` directory
2. Verify configuration in `config.py`
3. Test API connection
4. Review signal detection screenshots

## License

Use at your own risk. Test thoroughly before using with real funds.

## Running Tests

Unit tests are included to validate core logic (signature generation and simple signal checks). Install test dependencies and run:

```bash
pip install -r requirements.txt
pytest -q
```

If you add or modify tests, include any test data under `tests/` and keep network calls mocked.

## Webhook Receiver

You can run a small webhook receiver to accept TradingView alerts and forward them to the `OrderManager`.

Start the server:

```bash
uvicorn webhook_receiver:app --host 0.0.0.0 --port 8000
```

TradingView alert payload (example JSON):

```json
{
   "signal": "BUY",
   "symbol": "BTCUSD.P",
   "order_type": "MARKET"
}
```

If you set `WEBHOOK_SECRET` in `.env`, include it in the alert headers as `X-WEBHOOK-SECRET`.

Automated run & test (PowerShell)

You can use the helper script `run_and_test.ps1` to create a venv, start the webhook server, wait for startup, send a test webhook, and print the result.

```powershell
.\run_and_test.ps1
```

If the script fails to start the server, check `webhook_server.log` in the project root for details.
