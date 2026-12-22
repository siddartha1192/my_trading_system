from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, text

from trading.core.config import get_settings
from trading.core.migrate import Problem, main, migrate

INI = Path(__file__).parent.parent / "alembic.ini"


@pytest.fixture(autouse=True)
def fresh_settings() -> Iterator[None]:
    """The settings and the engine are kept once they are read."""
    from trading.core.db import get_engine

    kept = get_engine()
    get_settings.cache_clear()
    get_engine.cache_clear()
    yield
    get_settings.cache_clear()
    get_engine.cache_clear()
    del kept


def test_an_up_to_date_database(engine: Engine) -> None:
    migrate(INI)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM alembic_version")) == 1


@pytest.mark.parametrize("password", ["an-older-one", "p@ss/w#rd", "a@b"])
def test_a_password_that_does_not_open_it(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, password: str
) -> None:
    url = engine.url
    address = f"{url.host}:{url.port}/{url.database}"
    monkeypatch.setenv(
        "TRADING_DATABASE_URL", f"postgresql+psycopg://{url.username}:{password}@{address}"
    )
    with pytest.raises(Problem, match="POSTGRES_PASSWORD") as problem:
        migrate(INI)
    assert password not in str(problem.value)
    assert ("DELETES" in str(problem.value)) == (password == "an-older-one")


def test_a_wrong_key(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("TRADING_MASTER_KEY", "something-I-typed")
    assert main() == 1
    shown = capsys.readouterr().err
    assert "TRADING_MASTER_KEY" in shown and "something-I-typed" not in shown


def test_a_database_from_a_newer_version(engine: Engine) -> None:
    with engine.begin() as connection:
        right = connection.scalar(text("SELECT version_num FROM alembic_version"))
        connection.execute(text("UPDATE alembic_version SET version_num = '9999'"))
    try:
        with pytest.raises(Problem, match="newer version"):
            migrate(INI)
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE alembic_version SET version_num = :right"), {"right": right}
            )
