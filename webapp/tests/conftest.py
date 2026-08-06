"""Shared pytest wiring for the webapp suite.

Deliberately minimal. The two suites written before this file
(``test_execution.py`` and ``test_trading_ui.py``) each build their own app and
call :func:`webapp.db.configure_engine` inside their own fixtures, and that
independence is a feature - it means a broken fixture here cannot take the whole
webapp suite down with it. Nothing in this module is autouse except the one
guard below, which only ever *prevents* a side effect.

Test discovery itself needs no help: the repo-root ``conftest.py`` puts the
checkout on ``sys.path`` and ``webapp/tests/__init__.py`` makes the modules
import as ``webapp.tests.*``. Verified by running the suite from an unrelated
working directory.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Where an accidental default-configured run would drop its database.
#: ``webapp.settings`` defaults ``DATABASE_URL`` to ``sqlite:///./algo_saas.db``,
#: which is relative to the *current working directory*, so a test that forgets
#: to call ``configure_engine`` writes a real file into the developer's checkout
#: and then quietly shares state with the next test run.
STRAY_DB_NAMES = ("algo_saas.db", "algo_saas.db-wal", "algo_saas.db-shm")


@pytest.fixture(scope="session", autouse=True)
def _no_stray_database() -> None:
    """Fail the session if a test materialised the default on-disk database.

    This is a tripwire, not a cleanup: silently deleting the file would hide the
    bug. Tests must use an in-memory or tmp_path database.
    """
    before = {name for name in STRAY_DB_NAMES if (REPO_ROOT / name).exists()}

    yield

    created = {
        name
        for name in STRAY_DB_NAMES
        if (REPO_ROOT / name).exists() and name not in before
    }
    if created:
        pytest.fail(
            "A test wrote the default on-disk database into the repo root: "
            + ", ".join(sorted(created))
            + ". Call webapp.db.configure_engine('sqlite://', create_all=True) "
            "or set DATABASE_URL before importing webapp.db."
        )


@pytest.fixture
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Drop every WEBAPP_*/DATABASE_URL override the developer's shell may hold.

    ``webapp.settings`` reads the process environment at import, and a developer
    who exported ``WEBAPP_ENV=production`` in their shell would otherwise get a
    different result from CI for reasons the failure message never explains.
    """
    for key in list(os.environ):
        if key.startswith("WEBAPP_") or key in ("DATABASE_URL", "CREDENTIAL_ENCRYPTION_KEY"):
            monkeypatch.delenv(key, raising=False)
    return monkeypatch
