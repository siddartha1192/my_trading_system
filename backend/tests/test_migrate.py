from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, inspect, text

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


def layout(connection: Connection) -> dict[str, list[tuple[str, str, bool]]]:
    inspector = inspect(connection)
    return {
        table: sorted(
            (column["name"], str(column["type"]), column["nullable"])
            for column in inspector.get_columns(table)
        )
        for table in inspector.get_table_names()
    }


@pytest.fixture
def another(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    """An empty database beside the usual one, which `migrate` works on."""
    name = f"{engine.url.database}_upgrade"
    server = create_engine(engine.url, isolation_level="AUTOCOMMIT")
    with server.connect() as connection:
        connection.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        connection.execute(text(f"CREATE DATABASE {name}"))
    url = engine.url.set(database=name)
    monkeypatch.setenv("TRADING_DATABASE_URL", url.render_as_string(hide_password=False))
    old = create_engine(url)
    yield old
    old.dispose()
    with server.connect() as connection:
        connection.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
    server.dispose()


def test_migrations_know_every_table() -> None:
    """One that is left out would be dropped by the next migration that alembic writes."""
    backend = INI.parent
    loaded = (backend / "migrations" / "env.py").read_text()
    for file in (backend / "trading").glob("*/models.py"):
        assert f"import trading.{file.parent.name}.models" in loaded


@pytest.mark.parametrize("had", ["neither", "simulator", "waiting entries"])
def test_a_database_from_when_two_updates_were_number_0012(
    engine: Engine, another: Engine, had: str
) -> None:
    command.upgrade(Config(str(INI)), "0012" if had == "simulator" else "0011")
    if had == "waiting entries":
        with another.begin() as connection:
            connection.execute(text("ALTER TABLE lab_live ADD COLUMN waiting JSONB"))
            connection.execute(text("UPDATE alembic_version SET version_num = '0012'"))
    migrate(INI)
    with another.connect() as upgraded, engine.connect() as fresh:
        assert layout(upgraded) == layout(fresh)
        assert "waiting" in {column[0] for column in layout(upgraded)["lab_live"]}


@pytest.mark.parametrize("had", ["neither", "background downloads", "live quotes"])
def test_a_database_from_when_two_updates_were_number_0013(
    engine: Engine, another: Engine, had: str
) -> None:
    config = Config(str(INI))
    if had == "live quotes":
        # What that branch left behind: it went from 0012 to its own 0013.
        command.upgrade(config, "0014")
        with another.begin() as connection:
            connection.execute(text("ALTER TABLE lab_live DROP COLUMN waiting"))
            connection.execute(text("ALTER TABLE simulator_loads DROP COLUMN is_background"))
            connection.execute(
                text(
                    "INSERT INTO live_quotes (symbol, wanted_at, since, price)"
                    " VALUES ('NSE:SBIN-EQ', now(), now(), 800)"
                )
            )
            connection.execute(text("UPDATE alembic_version SET version_num = '0013'"))
    else:
        command.upgrade(config, "0013" if had == "background downloads" else "0012_waiting")
    migrate(INI)
    with another.connect() as upgraded, engine.connect() as fresh:
        assert layout(upgraded) == layout(fresh)
        kept = upgraded.scalar(text("SELECT count(*) FROM live_quotes"))
        assert kept == (1 if had == "live quotes" else 0)
