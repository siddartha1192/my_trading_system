"""zerodha and kotak accounts"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_TABLE = "broker_accounts"


def _rules(logins: str) -> None:
    op.drop_constraint(op.f("ck_broker_accounts_kind"), _TABLE)
    op.create_check_constraint(
        op.f("ck_broker_accounts_kind"),
        _TABLE,
        "(kind = 'paper') OR (kind IN ('delta_testnet', 'delta_live') AND market = 'crypto')"
        f" OR (kind IN ({logins}) AND market = 'india')",
    )


def upgrade() -> None:
    _rules("'fyers_live', 'zerodha_live', 'kotak_live'")
    op.drop_constraint(op.f("ck_broker_accounts_keys"), _TABLE)
    op.create_check_constraint(
        op.f("ck_broker_accounts_keys"),
        _TABLE,
        "(kind IN ('delta_testnet', 'delta_live')) = (api_key_encrypted IS NOT NULL) AND"
        " (kind IN ('delta_testnet', 'delta_live')) = (api_secret_encrypted IS NOT NULL)",
    )
    op.drop_index("uq_broker_accounts_one_fyers", _TABLE)
    op.create_index(
        "uq_broker_accounts_one_login",
        _TABLE,
        ["kind"],
        unique=True,
        postgresql_where=sa.text("kind IN ('fyers_live', 'zerodha_live', 'kotak_live')"),
    )


def downgrade() -> None:
    op.execute("DELETE FROM broker_connections WHERE broker IN ('zerodha', 'kotak')")
    op.drop_index("uq_broker_accounts_one_login", _TABLE)
    op.create_index(
        "uq_broker_accounts_one_fyers",
        _TABLE,
        ["kind"],
        unique=True,
        postgresql_where=sa.text("kind = 'fyers_live'"),
    )
    op.drop_constraint(op.f("ck_broker_accounts_keys"), _TABLE)
    op.create_check_constraint(
        op.f("ck_broker_accounts_keys"),
        _TABLE,
        "(kind IN ('paper', 'fyers_live')) = (api_key_encrypted IS NULL) AND"
        " (kind IN ('paper', 'fyers_live')) = (api_secret_encrypted IS NULL)",
    )
    _rules("'fyers_live'")
