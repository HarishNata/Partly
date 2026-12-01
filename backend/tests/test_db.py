import sqlite3

from sqlmodel import Session, select


def test_init_db_adds_missing_columns_to_an_old_database(tmp_path):
    """A database created before CrawlRun.redirects existed gets the column on startup."""
    from partly import db as dbmod
    from partly.models import CrawlRun

    path = tmp_path / "old.db"
    engine = dbmod.init_db(f"sqlite:///{path}")
    engine.dispose()
    con = sqlite3.connect(path)  # simulate the old schema: drop the newer column
    con.execute("ALTER TABLE crawlrun DROP COLUMN redirects")
    con.execute("INSERT INTO crawlrun (source, started_at, status, seen, created, updated, price_changes, "
                "deactivated, errors) VALUES ('krg', '2026-11-30 00:00:00', 'ok', 1, 1, 0, 0, 0, '[]')")
    con.commit()
    con.close()

    engine = dbmod.init_db(f"sqlite:///{path}")
    with Session(engine) as session:
        old_run = session.exec(select(CrawlRun)).one()
        assert old_run.redirects == 0  # existing rows get the default
    dbmod.init_db(f"sqlite:///{path}")  # idempotent


def _table_with(col):
    import sqlalchemy as sa

    md = sa.MetaData()
    return sa.Table("t", md, sa.Column("id", sa.Integer, primary_key=True), col)


def test_upgrade_refuses_unsafe_defaults():
    import pytest
    import sqlalchemy as sa

    from partly.db import SchemaUpgradeError, _column_ddl

    d = sa.create_engine("sqlite://").dialect
    t = _table_with(sa.Column("ok", sa.Integer, nullable=False, default=0))
    assert _column_ddl(t, t.c.ok, d).endswith("NOT NULL DEFAULT 0")
    t = _table_with(sa.Column("flag", sa.Boolean, nullable=False, default=True))
    assert _column_ddl(t, t.c.flag, d).endswith("NOT NULL DEFAULT 1")
    t = _table_with(sa.Column("ratio", sa.Float, nullable=False, default=0.5))
    assert _column_ddl(t, t.c.ratio, d).endswith("NOT NULL DEFAULT 0.5")
    t = _table_with(sa.Column("opt", sa.String, nullable=True))
    assert "NOT NULL" not in _column_ddl(t, t.c.opt, d)
    for col in (sa.Column("s", sa.String, nullable=False, default="it's"),  # quoting hazard
                sa.Column("req", sa.String, nullable=False),                # required, no default
                sa.Column("inf", sa.Float, nullable=False, default=float("inf")),  # not valid SQL
                sa.Column("nan", sa.Float, nullable=False, default=float("nan"))):
        t = _table_with(col)
        with pytest.raises(SchemaUpgradeError):
            _column_ddl(t, col, d)


def test_upgrade_tolerates_another_process_adding_the_column_first(tmp_path):
    """Between our check and our ALTER, another process adds the same column."""
    import sqlalchemy as sa

    from partly import db as dbmod

    path = tmp_path / "race.db"
    engine = dbmod.init_db(f"sqlite:///{path}")
    engine.dispose()
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE crawlrun DROP COLUMN redirects")
    con.commit()
    con.close()

    engine = sa.create_engine(f"sqlite:///{path}")

    @sa.event.listens_for(engine, "before_cursor_execute")
    def other_process_wins(conn, cursor, statement, *a):
        if statement.startswith('ALTER TABLE "crawlrun" ADD COLUMN "redirects"'):
            other = sqlite3.connect(path)
            other.execute("ALTER TABLE crawlrun ADD COLUMN redirects INTEGER NOT NULL DEFAULT 0")
            other.commit()
            other.close()

    dbmod._add_missing_columns(engine)  # our ALTER fails as a duplicate; must not raise
    cols = [r[1] for r in sqlite3.connect(path).execute("pragma table_info(crawlrun)")]
    assert cols.count("redirects") == 1
