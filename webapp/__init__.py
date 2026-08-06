"""Multi-tenant SaaS front end for the Delta Exchange execution bot.

This package is EXECUTION INFRASTRUCTURE ONLY. It relays a signal that the
customer's own TradingView strategy produced to the customer's own Delta
Exchange account, using the customer's own API keys. It never decides what to
trade, never recommends a trade, and never custodies funds.

Module map (every module here is imported by name, keep these stable):

    settings.py   env-driven Settings singleton
    db.py         SQLAlchemy engine / SessionLocal / Base / get_db()
    models.py     ORM models
    crypto.py     Fernet encryption for stored API secrets
    security.py   password hashing, tokens, constant-time compare
    deps.py       FastAPI dependencies (current user, require_user, ...)
    auth.py       APIRouter: register / login / logout
    dashboard.py  APIRouter: home / account / credentials / settings / ...
    executor.py   per-user signal -> order execution
    hooks.py      APIRouter: POST /hook/{token}
    main.py       app assembly

Nothing is imported eagerly here on purpose: importing `webapp` must stay free
of side effects so that tooling, Alembic-style scripts and tests can pull in a
single submodule without booting the whole application.
"""

__all__ = ["__version__"]

__version__ = "1.0.0"
