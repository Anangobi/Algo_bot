#!/usr/bin/env python3
"""
Test script to validate bot setup and dependencies
Run before starting the main bot
"""

import sys
import os
from pathlib import Path

def print_header(text):
    """Print section header"""
    print(f"\n{'='*60}")
    print(f"  {text}")
    print(f"{'='*60}")

def check_python_version():
    """Check Python version"""
    print_header("1. Checking Python Version")
    version = sys.version_info
    print(f"Python {version.major}.{version.minor}.{version.micro}")
    
    if version.major < 3 or (version.major == 3 and version.minor < 8):
        print("✗ Python 3.8+ required")
        return False
    else:
        print("✓ Python version OK")
        return True

def check_imports():
    """Check required imports"""
    print_header("2. Checking Required Packages")
    
    packages = {
        'selenium': 'Selenium (browser automation)',
        'requests': 'Requests (API calls)',
        'cv2': 'OpenCV (image processing)',
        'numpy': 'NumPy (numerical computing)',
        'PIL': 'Pillow (image handling)',
        'dotenv': 'Python-dotenv (environment variables)',
        'pyautogui': 'PyAutoGUI (automation)',
        'yaml': 'PyYAML (configuration)',
    }
    
    all_ok = True
    for package, description in packages.items():
        try:
            __import__(package)
            print(f"✓ {description}")
        except (ImportError, Exception) as e:
            # PyAutoGUI may fail with display issues in headless environments
            if "DisplayConnectionError" in str(type(e).__name__):
                print(f"⚠ {description} - Display issue (OK in headless mode)")
            else:
                print(f"✗ {description} - NOT INSTALLED")
                all_ok = False
    
    if not all_ok:
        print("\n⚠ Run: pip install -r requirements.txt")
    
    return all_ok

def check_files():
    """Check required project files"""
    print_header("3. Checking Project Files")
    
    required_files = [
        'config.py',
        'logger.py',
        'tradingview_monitor.py',
        'signal_detector.py',
        'delta_exchange_api.py',
        'order_manager.py',
        'trading_bot.py',
        'requirements.txt',
        '.env.example'
    ]
    
    all_ok = True
    for filename in required_files:
        filepath = Path(filename)
        if filepath.exists():
            print(f"✓ {filename}")
        else:
            print(f"✗ {filename} - NOT FOUND")
            all_ok = False
    
    return all_ok

def check_env_file():
    """Check .env file"""
    print_header("4. Checking Environment Configuration")
    
    env_file = Path('.env')
    env_example = Path('.env.example')
    
    if not env_example.exists():
        print("✗ .env.example not found")
        return False
    
    if not env_file.exists():
        print("⚠ .env file not found")
        print("  Created from .env.example? Run: cp .env.example .env")
        return False
    
    print("✓ .env file exists")
    
    # Check for API credentials
    with open(env_file, 'r') as f:
        content = f.read()
        
    if 'your_api_key_here' in content or 'DELTA_API_KEY=your_api_key_here' in content:
        print("⚠ API KEY not configured")
        print("  Update .env with your Delta Exchange API key")
        return False
    
    if 'your_api_secret_here' in content or 'DELTA_API_SECRET=your_api_secret_here' in content:
        print("⚠ API SECRET not configured")
        print("  Update .env with your Delta Exchange API secret")
        return False
    
    if 'DELTA_API_KEY' in content and 'DELTA_API_SECRET' in content:
        print("✓ API credentials appear to be configured")
        return True
    
    return False

def check_browser():
    """Check if Chrome is installed"""
    print_header("5. Checking Browser")
    
    try:
        from webdriver_manager.chrome import ChromeDriverManager
        ChromeDriverManager().install()
        print("✓ Chrome driver available")
        return True
    except Exception as e:
        print(f"✗ Chrome driver issue: {str(e)}")
        print("  Install Chrome browser or check webdriver-manager")
        return False

def check_api_connection():
    """Test API connection"""
    print_header("6. Testing Delta Exchange API Connection")
    
    try:
        import os
        from dotenv import load_dotenv
        from delta_exchange_api import DeltaExchangeAPI
        
        load_dotenv()
        
        api_key = os.getenv('DELTA_API_KEY')
        api_secret = os.getenv('DELTA_API_SECRET')
        
        if not api_key or not api_secret:
            print("✗ API credentials not found in .env")
            return False
        
        api = DeltaExchangeAPI(api_key, api_secret)
        
        if api.test_connection():
            print("✓ API connection successful")
            
            # Try to get products
            products = api.get_products()
            if products and 'result' in products:
                print(f"✓ Retrieved {len(products['result'])} available products")
            
            return True
        else:
            print("✗ API connection failed")
            print("  Check API credentials in .env")
            return False
            
    except Exception as e:
        print(f"✗ API connection error: {str(e)}")
        return False

def check_directories():
    """Check or create required directories"""
    print_header("7. Checking Directories")
    
    dirs = ['logs', 'screenshots']
    
    for dirname in dirs:
        dirpath = Path(dirname)
        if dirpath.exists():
            print(f"✓ {dirname}/ directory exists")
        else:
            try:
                dirpath.mkdir(exist_ok=True)
                print(f"✓ {dirname}/ directory created")
            except Exception as e:
                print(f"✗ Failed to create {dirname}/: {str(e)}")
                return False
    
    return True

def print_summary(results):
    """Print test summary"""
    print_header("Test Summary")
    
    total = len(results)
    passed = sum(results.values())
    failed = total - passed
    
    print(f"\nTotal Tests: {total}")
    print(f"Passed: {passed}")
    print(f"Failed: {failed}")
    
    if failed == 0:
        print("\n✓ All checks passed! Ready to start bot.")
        return True
    else:
        print(f"\n✗ {failed} check(s) failed. See above for details.")
        return False

def main():
    """Run all checks"""
    print("\n")
    print("╔" + "="*58 + "╗")
    print("║" + " "*15 + "Trading Bot Setup Validation" + " "*15 + "║")
    print("╚" + "="*58 + "╝")
    
    results = {
        'Python Version': check_python_version(),
        'Required Packages': check_imports(),
        'Project Files': check_files(),
        'Directories': check_directories(),
        'Environment Config': check_env_file(),
        'Browser': check_browser(),
        'API Connection': check_api_connection(),
    }
    
    success = print_summary(results)
    
    print("\n" + "="*60)
    if success:
        print("\nNext Steps:")
        print("1. Customize signal detection in signal_detector.py")
        print("2. Configure trading pair in trading_bot.py")
        print("3. Run: python trading_bot.py")
        print("\nFor detailed customization help:")
        print("  - See CUSTOMIZATION.md for signal detection guide")
        print("  - See QUICKSTART.md for quick examples")
    else:
        print("\nPlease fix the failed checks above and try again.")
    
    print("="*60 + "\n")
    
    return 0 if success else 1

if __name__ == "__main__":
    sys.exit(main())
