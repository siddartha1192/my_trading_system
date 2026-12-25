"""Stop orders that wait at the broker"""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

_MONEY = sa.Numeric(24, 8)
_PERCENT = sa.Numeric(6, 3)
_ACTIVE = "state IN ('queued', 'working')"


def upgrade() -> None:
    op.add_column("risk_limits", sa.Column("stop_order_pct", _PERCENT, nullable=True))
    op.add_column("trades", sa.Column("stop_order_pct", _PERCENT, nullable=True))
    op.add_column("trades", sa.Column("stop_order_price", _MONEY, nullable=True))
    op.add_column(
        "trades",
        sa.Column("stop_order_on", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_trades_one_kind_of_stop_order"),
        "trades",
        "stop_order_pct IS NULL OR stop_order_price IS NULL",
    )
    op.add_column("positions", sa.Column("stop_price", _MONEY, nullable=True))
    op.add_column("orders", sa.Column("trigger_price", _MONEY, nullable=True))
    op.add_column("paper_orders", sa.Column("trigger_price", _MONEY, nullable=True))
    op.drop_constraint(op.f("ck_order_groups_entries_expire"), "order_groups", type_="check")
    op.create_check_constraint(
        op.f("ck_order_groups_entries_expire"),
        "order_groups",
        "purpose <> 'entry' OR expires_at IS NOT NULL",
    )
    op.create_index(
        "uq_order_groups_one_stop",
        "order_groups",
        ["trade_id"],
        unique=True,
        postgresql_where=sa.text(f"purpose = 'stop' AND {_ACTIVE}"),
    )


def downgrade() -> None:
    # The older version cannot follow a stop order, so none may be left waiting at a broker.
    waiting = op.get_bind().scalar(
        sa.text(
            "SELECT count(*) FROM order_groups"
            " WHERE purpose = 'stop' AND state IN ('queued', 'working')"
        )
    )
    if waiting:
        raise RuntimeError("Switch off the stop orders of all open trades first")
    op.drop_index("uq_order_groups_one_stop", table_name="order_groups")
    op.drop_constraint(op.f("ck_order_groups_entries_expire"), "order_groups", type_="check")
    op.create_check_constraint(
        op.f("ck_order_groups_entries_expire"),
        "order_groups",
        "purpose IN ('exit', 'stop') OR expires_at IS NOT NULL",
    )
    op.drop_column("paper_orders", "trigger_price")
    op.drop_column("orders", "trigger_price")
    op.drop_column("positions", "stop_price")
    op.drop_constraint(op.f("ck_trades_one_kind_of_stop_order"), "trades", type_="check")
    op.drop_column("trades", "stop_order_on")
    op.drop_column("trades", "stop_order_price")
    op.drop_column("trades", "stop_order_pct")
    op.drop_column("risk_limits", "stop_order_pct")
