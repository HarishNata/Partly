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
