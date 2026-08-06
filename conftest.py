"""Pytest bootstrap for the repo.

The tests import top-level application modules directly (``from config import ...``,
``from order_manager import OrderManager``), but those modules live in the repo root
while the tests live in ``tests/``. Pytest only puts the *test* directory on
``sys.path``, so collection previously succeeded by accident: it worked only when
pytest happened to be invoked from the repo root.

Running the suite from any other directory - a CI runner, an IDE test runner, or
``docker compose run --rm webhook python -m pytest /app/tests`` - failed at import
time with ``ModuleNotFoundError: No module named 'signal_detector'``.

Pytest imports the rootdir conftest.py before collecting anything, so putting the
repo root on sys.path here makes the suite location-independent.
"""

import os
import sys

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))

if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
