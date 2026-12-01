from __future__ import annotations

import math
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import event, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session, SQLModel, create_engine

from .config import settings

_engine = None


def get_engine(url: str | None = None):
    global _engine
    if url is not None or _engine is None:
        url = url or settings.db_url
        if url.startswith("sqlite:///"):
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"check_same_thread": False} if url.startswith("sqlite") else {})
        if url.startswith("sqlite"):
            @event.listens_for(engine, "connect")
            def _pragmas(conn, _):  # pragma: no cover - trivial
                cur = conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()
        _engine = engine
    return _engine


def init_db(url: str | None = None):
    from . import models  # noqa: F401  (register tables)

    engine = get_engine(url)
    SQLModel.metadata.create_all(engine)
    _add_missing_columns(engine)
    return engine


class SchemaUpgradeError(RuntimeError):
    pass


def _column_ddl(table, col, dialect) -> str:
    """ADD COLUMN for `col`, or SchemaUpgradeError if it can't be added safely this way."""
    ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(dialect)}'
    default = col.default.arg if col.default is not None and col.default.is_scalar else None
    if default is None:
        if not col.nullable:
            raise SchemaUpgradeError(
                f"{table.name}.{col.name} is NOT NULL with no plain default; existing rows would "
                "need a value. Give the field a numeric/bool default, make it Optional, or migrate by hand.")
        return ddl
    # Only literals that are unambiguous in SQL: no quoting rules, no dialect formats.
    if isinstance(default, bool):
        literal = "1" if default else "0"
    elif isinstance(default, int) or (isinstance(default, float) and math.isfinite(default)):
        literal = repr(default)
    else:
        raise SchemaUpgradeError(
            f"{table.name}.{col.name}: default {default!r} ({type(default).__name__}) can't be "
            "added automatically; use a numeric/bool default or migrate by hand.")
    return f"{ddl} NOT NULL DEFAULT {literal}"


def _add_missing_columns(engine):
    """Additive-only schema upgrade: create_all() makes new tables but never alters existing
    ones, so add any model column an older database lacks. Supports nullable columns and
    NOT NULL columns with a numeric/bool default; anything else raises SchemaUpgradeError
    (use a real migration tool). Safe when several processes start at once."""
    for table in SQLModel.metadata.sorted_tables:
        insp = inspect(engine)
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            ddl = _column_ddl(table, col, engine.dialect)
            try:
                with engine.begin() as conn:
                    conn.execute(text(ddl))
            except DBAPIError:
                # Another process (API server, scheduler) may have added it first; that's fine.
                if col.name not in {c["name"] for c in inspect(engine).get_columns(table.name)}:
                    raise


@contextmanager
def session_scope():
    with Session(get_engine()) as session:
        yield session
