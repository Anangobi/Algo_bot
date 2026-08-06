"""SQLAlchemy 2.x engine, session factory, declarative Base and ``get_db()``.

Works against both backends the deployment story cares about:

* **SQLite** (default, dev and small single-VPS installs). Needs
  ``check_same_thread=False`` because FastAPI hands connections to a threadpool,
  ``PRAGMA foreign_keys=ON`` because SQLite ignores ``ON DELETE CASCADE``
  otherwise, and WAL journaling so a webhook write does not block a dashboard
  read.
* **PostgreSQL** (``postgresql+psycopg://...``), with pre-ping so a recycled
  connection does not surface as a 500 on the first request after an idle
  period.

Usage in a router::

    from fastapi import Depends
    from sqlalchemy.orm import Session
    from webapp.db import get_db

    @router.get("/x")
    def handler(db: Session = Depends(get_db)):
        ...

Usage outside a request (executor, CLI, background work)::

    from webapp.db import session_scope

    with session_scope() as db:
        ...   # commits on clean exit, rolls back on exception
"""

from __future__ import annotations

import logging
from collections.abc import Generator, Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

from .settings import settings

logger = logging.getLogger(__name__)

__all__ = [
    "Base",
    "SessionLocal",
    "engine",
    "get_db",
    "session_scope",
    "init_db",
    "configure_engine",
    "build_engine",
]


class Base(DeclarativeBase):
    """Declarative base for every model in :mod:`webapp.models`."""


def _is_memory_sqlite(url: str) -> bool:
    return url.startswith("sqlite") and (":memory:" in url or url in ("sqlite://", "sqlite:///"))


def build_engine(database_url: str, *, echo: bool = False) -> Engine:
    """Create an :class:`~sqlalchemy.engine.Engine` tuned for ``database_url``."""
    kwargs: dict = {"echo": echo, "future": True}

    if database_url.startswith("sqlite"):
        # FastAPI runs sync endpoints in a threadpool, so the connection is not
        # guaranteed to be reused on the thread that created it.
        kwargs["connect_args"] = {"check_same_thread": False}
        if _is_memory_sqlite(database_url):
            # Every session must see the SAME in-memory database, otherwise
            # tests create tables in one connection and query another.
            kwargs["poolclass"] = StaticPool
    else:
        # Postgres and friends: survive idle-timeout disconnects.
        kwargs["pool_pre_ping"] = True
        kwargs["pool_recycle"] = 1800

    eng = create_engine(database_url, **kwargs)

    if database_url.startswith("sqlite"):

        @event.listens_for(eng, "connect")
        def _sqlite_pragmas(dbapi_connection, connection_record):  # pragma: no cover
            cursor = dbapi_connection.cursor()
            try:
                # Without this SQLite silently ignores ON DELETE CASCADE.
                cursor.execute("PRAGMA foreign_keys=ON")
                if not _is_memory_sqlite(database_url):
                    # Concurrent webhook writes + dashboard reads.
                    cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                # Wait instead of instantly raising "database is locked".
                cursor.execute("PRAGMA busy_timeout=5000")
            finally:
                cursor.close()

    return eng


#: Process-wide engine.
engine: Engine = build_engine(settings.database_url)

#: Session factory.
#:
#: ``expire_on_commit=False`` matters here: templates and log lines routinely
#: read attributes off an object *after* the request handler committed, and the
#: default would fire a lazy refresh against a closed session.
SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
    class_=Session,
)


def configure_engine(
    database_url: str, *, echo: bool = False, create_all: bool = False
) -> Engine:
    """Point the global ``engine``/``SessionLocal`` at a different database.

    Intended for tests::

        configure_engine("sqlite://", create_all=True)   # fresh in-memory DB

    Pass ``create_all=True`` unless you have a reason not to. Rebinding a module
    global does not update anyone who already did ``from webapp.db import
    engine``, so a caller that captured the old object and then calls
    ``Base.metadata.create_all(engine)`` builds the tables in the *previous*
    database and every query afterwards fails with "no such table". Letting this
    function do the create_all keeps that impossible.
    """
    global engine
    engine.dispose()
    engine = build_engine(database_url, echo=echo)
    SessionLocal.configure(bind=engine)
    if create_all:
        init_db()
    return engine


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a request-scoped :class:`Session`.

    Does not commit for you - handlers commit explicitly so a partially applied
    write is never persisted by accident. Rolls back if the handler raised.
    """
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional session for code that is not inside a request."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def init_db() -> None:
    """Create every table that does not exist yet.

    Imported lazily so ``webapp.db`` stays importable from ``webapp.models``
    (models imports Base from here; this would otherwise be a cycle).
    """
    from . import models  # noqa: F401  - registers the mappers on Base.metadata

    Base.metadata.create_all(bind=engine)
    logger.info(
        "Database ready at %s (%d tables)",
        engine.url.render_as_string(hide_password=True),
        len(Base.metadata.tables),
    )
