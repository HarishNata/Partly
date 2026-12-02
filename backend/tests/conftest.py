import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(path: str) -> str:
    return (FIXTURES / path).read_text(encoding="utf-8", errors="replace")


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    """Test hosts (*.test) resolve to a public documentation-range address; other names and
    IP literals go through the real resolver, so the SSRF checks still see real answers."""
    from partly.scrapers import base

    real = base._resolve

    def resolve(host):
        return ["93.184.216.34"] if host.endswith(".test") else real(host)

    monkeypatch.setattr(base, "_resolve", resolve)


@pytest.fixture
def db(tmp_path, monkeypatch):
    from partly import db as dbmod
    from partly.config import settings

    url = f"sqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setattr(settings, "db_url", url)
    monkeypatch.setattr(settings, "ors_api_key", None)
    engine = dbmod.init_db(url)
    from sqlmodel import Session

    with Session(engine) as session:
        yield session
