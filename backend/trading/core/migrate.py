"""Brings the database up to date. It is the first thing that needs the settings and the
database, so it says in plain words what is wrong with them. It never repeats a secret."""

import logging
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.script.revision import ResolutionError
from alembic.util import CommandError
from pydantic import ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, OperationalError

from trading.core.config import get_settings

logger = logging.getLogger(__name__)

_WRONG_KEY = """TRADING_MASTER_KEY in the .env file is not valid.
It must be the unchanged key that deploy/init-env.sh wrote. If the system has never worked,
delete .env and run deploy/init-env.sh again (on Windows: deploy\\init-env.ps1).
Otherwise put the old .env file back."""

_WRONG_ADDRESS = """POSTGRES_PASSWORD in the .env file has characters that cannot be used here.
Use only letters and digits, as in the password that deploy/init-env.sh writes."""

_NOT_ACCEPTED = """The database does not accept POSTGRES_PASSWORD from the .env file.
The database keeps the password it was first started with. This happens when .env was made
again, or when the project was copied to a new folder.
  - To keep your data: put the old .env file back and start again.
  - If there is nothing to keep: "docker compose down --volumes" DELETES the whole database.
    Then start again."""

_NEWER_DATABASE = """The database was made by a newer version of this system than the one running.
Get the newest code and start it with: docker compose up -d --build"""


class Problem(Exception):
    """Something the user has to put right, in words for them."""


def migrate(alembic_ini: Path) -> None:
    try:
        url = make_url(get_settings().database_url.get_secret_value())
    except ValidationError as exc:
        if any(error["loc"] == ("master_key",) for error in exc.errors()):
            raise Problem(_WRONG_KEY) from None
        raise
    except (ArgumentError, ValueError):
        raise Problem(_WRONG_ADDRESS) from None
    if "@" in (url.host or "") or url.database is None:
        raise Problem(_WRONG_ADDRESS)
    config = Config(str(alembic_ini))
    try:
        command.upgrade(config, "head")
    except OperationalError as exc:
        reason = str(exc.orig)
        if "password authentication failed" in reason:
            raise Problem(_NOT_ACCEPTED) from None
        if "resolve host" in reason:
            raise Problem(f"{_WRONG_ADDRESS}\nThe database could not be found.") from None
        raise
    except CommandError as exc:
        if isinstance(exc.__cause__, ResolutionError):
            raise Problem(_NEWER_DATABASE) from None
        raise
    logger.info("the database is up to date: %s", ScriptDirectory.from_config(config).get_heads())


def main() -> int:
    try:
        migrate(Path("alembic.ini"))
    except Problem as exc:
        print(f"\nTHE DATABASE IS NOT READY\n\n{exc}\n", file=sys.stderr)
        return 1
    return 0
