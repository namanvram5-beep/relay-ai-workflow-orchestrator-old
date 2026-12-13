"""SQLAlchemy engine/session setup. Works with SQLite (local) and PostgreSQL (Docker)."""

from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app import config


class Base(DeclarativeBase):
    pass


def make_engine(url: str):
    if url.startswith("sqlite"):
        eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(eng, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            # WAL lets the API process and the worker process read/write concurrently.
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        return eng
    return create_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=10)


engine = make_engine(config.DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db(eng=None):
    from app import models  # noqa: F401  (registers tables)

    eng = eng or engine
    Base.metadata.create_all(eng)
    _add_missing_columns(eng)


# Minimal forward-only migrations for databases created by an earlier version
# (create_all never alters existing tables). Idempotent; safe on every start.
_ADDED_COLUMNS = [("jobs", "lease_token", "VARCHAR(64)")]


def _add_missing_columns(eng):
    from sqlalchemy import inspect, text

    insp = inspect(eng)
    for table, column, ddl in _ADDED_COLUMNS:
        if column not in {c["name"] for c in insp.get_columns(table)}:
            try:
                with eng.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
            except Exception:  # another process added it concurrently
                if column not in {c["name"] for c in inspect(eng).get_columns(table)}:
                    raise


@contextmanager
def session_scope(factory=None):
    session = (factory or SessionLocal)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
