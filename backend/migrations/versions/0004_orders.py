"""orders"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "broker_accounts",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("market", sa.String(length=10), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("capital", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("peak_equity", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("api_key_encrypted", sa.LargeBinary(), nullable=True),
        sa.Column("api_secret_encrypted", sa.LargeBinary(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("worker_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("matched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("broker_funds", sa.Numeric(precision=24, scale=8), nullable=True),
        sa.CheckConstraint(
            "(kind = 'paper') = (api_key_encrypted IS NULL) AND"
            " (kind = 'paper') = (api_secret_encrypted IS NULL)",
            name=op.f("ck_broker_accounts_keys"),
        ),
        sa.CheckConstraint(
            "kind IN ('paper', 'delta_testnet')", name=op.f("ck_broker_accounts_no_real_money")
        ),
        sa.CheckConstraint("capital > 0", name=op.f("ck_broker_accounts_capital")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_broker_accounts")),
        sa.UniqueConstraint("name", name=op.f("uq_broker_accounts_name")),
    )
    op.create_table(
        "account_problems",
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=20), nullable=False),
        sa.Column("message", sa.String(), nullable=False),
        sa.Column("accept_broker", sa.Boolean(), nullable=False),
        sa.Column(
            "since", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_account_problems_account_id_broker_accounts"),
        ),
        sa.PrimaryKeyConstraint("account_id", "code", name=op.f("pk_account_problems")),
    )
    op.create_table(
        "halts",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("level", sa.SmallInteger(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("strategy", sa.String(length=40), nullable=True),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("rule", sa.String(length=20), nullable=True),
        sa.Column("set_by", sa.String(length=320), nullable=False),
        sa.Column(
            "set_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cleared_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cleared_by", sa.String(length=320), nullable=True),
        sa.CheckConstraint("level BETWEEN 1 AND 3", name=op.f("ck_halts_level")),
        sa.ForeignKeyConstraint(
            ["account_id"], ["broker_accounts.id"], name=op.f("fk_halts_account_id_broker_accounts")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_halts")),
    )
    op.create_index(
        "ix_halts_active",
        "halts",
        ["id"],
        unique=False,
        postgresql_where=sa.text("cleared_at IS NULL"),
    )
    op.create_table(
        "paper_orders",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("reference", sa.String(length=20), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("side", sa.String(length=4), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("limit_price", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("rests", sa.Boolean(), nullable=False),
        sa.Column("state", sa.String(length=10), nullable=False),
        sa.Column("filled", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("value", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("fee", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_paper_orders_account_id_broker_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_paper_orders_instrument_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paper_orders")),
        sa.UniqueConstraint("reference", name=op.f("uq_paper_orders_reference")),
    )
    op.create_index(
        op.f("ix_paper_orders_account_id"), "paper_orders", ["account_id"], unique=False
    )
    op.create_table(
        "risk_limits",
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("risk_per_trade_pct", sa.Numeric(precision=6, scale=3), nullable=False),
        sa.Column("strategy_day_loss_pct", sa.Numeric(precision=6, scale=3), nullable=False),
        sa.Column("day_loss_pct", sa.Numeric(precision=6, scale=3), nullable=False),
        sa.Column("drawdown_halve_pct", sa.Numeric(precision=6, scale=3), nullable=False),
        sa.Column("drawdown_stop_pct", sa.Numeric(precision=6, scale=3), nullable=False),
        sa.Column("margin_used_pct", sa.Numeric(precision=6, scale=3), nullable=False),
        sa.Column("max_slippage_pct", sa.Numeric(precision=6, scale=3), nullable=False),
        sa.Column("max_entries_per_minute", sa.SmallInteger(), nullable=False),
        sa.Column("allow_naked_options", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_risk_limits_account_id_broker_accounts"),
        ),
        sa.PrimaryKeyConstraint("account_id", name=op.f("pk_risk_limits")),
    )
    op.create_table(
        "risk_snapshots",
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("strategy", sa.String(length=40), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("pnl", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("realised", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("unrealised", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("fees", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("day_pnl", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("margin", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("drawdown_pct", sa.Numeric(precision=6, scale=3), nullable=False),
        sa.Column("is_stale", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_risk_snapshots_account_id_broker_accounts"),
        ),
        sa.PrimaryKeyConstraint("account_id", "strategy", "at", name=op.f("pk_risk_snapshots")),
    )
    op.create_table(
        "trades",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("strategy", sa.String(length=40), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("stop_loss", sa.Numeric(precision=24, scale=8), nullable=True),
        sa.Column("margin", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("risk", sa.Numeric(precision=24, scale=8), nullable=True),
        sa.Column(
            "opened_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_trades_account_id_broker_accounts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trades")),
    )
    op.create_index("ix_trades_closed", "trades", ["account_id", "closed_at"], unique=False)
    op.create_index(
        "ix_trades_open",
        "trades",
        ["account_id"],
        unique=False,
        postgresql_where=sa.text("closed_at IS NULL"),
    )
    op.create_table(
        "order_groups",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("trade_id", sa.BigInteger(), nullable=False),
        sa.Column("dedupe_key", sa.String(length=120), nullable=False),
        sa.Column("request_hash", sa.LargeBinary(), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("created_by", sa.String(length=320), nullable=False),
        sa.Column("purpose", sa.String(length=10), nullable=False),
        sa.Column("state", sa.String(length=10), nullable=False),
        sa.Column("price_type", sa.String(length=10), nullable=False),
        sa.Column("on_incomplete", sa.String(length=10), nullable=False),
        sa.Column("max_slippage_pct", sa.Numeric(precision=6, scale=3), nullable=False),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("checks", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("warned_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "purpose = 'exit' OR expires_at IS NOT NULL",
            name=op.f("ck_order_groups_entries_expire"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_order_groups_account_id_broker_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["trade_id"], ["trades.id"], name=op.f("fk_order_groups_trade_id_trades")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_order_groups")),
        sa.UniqueConstraint("dedupe_key", name=op.f("uq_order_groups_dedupe_key")),
    )
    op.create_index(
        "ix_order_groups_queue",
        "order_groups",
        ["account_id", "id"],
        unique=False,
        postgresql_where=sa.text("state IN ('queued', 'working')"),
    )
    op.create_index(op.f("ix_order_groups_trade_id"), "order_groups", ["trade_id"], unique=False)
    op.create_index(
        "uq_order_groups_one_exit",
        "order_groups",
        ["trade_id"],
        unique=True,
        postgresql_where=sa.text("purpose = 'exit' AND state IN ('queued', 'working')"),
    )
    op.create_table(
        "positions",
        sa.Column("trade_id", sa.BigInteger(), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("average_price", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("multiplier", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("realised", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("fees", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("mark", sa.Numeric(precision=24, scale=8), nullable=True),
        sa.Column("mark_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_positions_account_id_broker_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_positions_instrument_id_instruments"),
        ),
        sa.ForeignKeyConstraint(
            ["trade_id"], ["trades.id"], name=op.f("fk_positions_trade_id_trades")
        ),
        sa.PrimaryKeyConstraint("trade_id", "instrument_id", name=op.f("pk_positions")),
    )
    op.create_index(
        "ix_positions_open",
        "positions",
        ["account_id"],
        unique=False,
        postgresql_where=sa.text("quantity <> 0"),
    )
    op.create_table(
        "order_legs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("group_id", sa.BigInteger(), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("side", sa.String(length=4), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("filled", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("limit_price", sa.Numeric(precision=24, scale=8), nullable=True),
        sa.Column("arrival_price", sa.Numeric(precision=24, scale=8), nullable=True),
        sa.Column("tries", sa.SmallInteger(), nullable=False),
        sa.Column("next_try_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure", sa.String(), nullable=True),
        sa.CheckConstraint("side IN ('buy', 'sell')", name=op.f("ck_order_legs_side")),
        sa.CheckConstraint(
            "quantity >= 0 AND filled BETWEEN 0 AND quantity", name=op.f("ck_order_legs_quantities")
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["order_groups.id"], name=op.f("fk_order_legs_group_id_order_groups")
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_order_legs_instrument_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_order_legs")),
        sa.UniqueConstraint("group_id", "instrument_id", name=op.f("uq_order_legs_group_id")),
    )
    op.create_table(
        "orders",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("leg_id", sa.BigInteger(), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("reference", sa.String(length=20), nullable=False),
        sa.Column("broker_order_id", sa.String(length=64), nullable=True),
        sa.Column("side", sa.String(length=4), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("limit_price", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("rests", sa.Boolean(), nullable=False),
        sa.Column("reduce_only", sa.Boolean(), nullable=False),
        sa.Column("state", sa.String(length=10), nullable=False),
        sa.Column("filled", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("average_price", sa.Numeric(precision=24, scale=8), nullable=True),
        sa.Column("fee", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "quantity > 0 AND filled BETWEEN 0 AND quantity", name=op.f("ck_orders_quantities")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_orders_account_id_broker_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"], ["instruments.id"], name=op.f("fk_orders_instrument_id_instruments")
        ),
        sa.ForeignKeyConstraint(
            ["leg_id"], ["order_legs.id"], name=op.f("fk_orders_leg_id_order_legs")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_orders")),
        sa.UniqueConstraint("reference", name=op.f("uq_orders_reference")),
    )
    op.create_index(
        "ix_orders_active",
        "orders",
        ["account_id"],
        unique=False,
        postgresql_where=sa.text("state IN ('submitting', 'unknown', 'open', 'partial')"),
    )
    op.create_index(op.f("ix_orders_leg_id"), "orders", ["leg_id"], unique=False)
    op.create_index(
        "uq_orders_one_active",
        "orders",
        ["leg_id"],
        unique=True,
        postgresql_where=sa.text("state IN ('submitting', 'unknown', 'open', 'partial')"),
    )
    op.create_table(
        "fills",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("trade_id", sa.BigInteger(), nullable=False),
        sa.Column("order_id", sa.BigInteger(), nullable=True),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("fill_key", sa.String(length=80), nullable=False),
        sa.Column("source", sa.String(length=12), nullable=False),
        sa.Column("side", sa.String(length=4), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("price", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("fee", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id"], ["broker_accounts.id"], name=op.f("fk_fills_account_id_broker_accounts")
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"], ["instruments.id"], name=op.f("fk_fills_instrument_id_instruments")
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], name=op.f("fk_fills_order_id_orders")),
        sa.ForeignKeyConstraint(["trade_id"], ["trades.id"], name=op.f("fk_fills_trade_id_trades")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fills")),
        sa.UniqueConstraint("trade_id", "fill_key", name=op.f("uq_fills_trade_id")),
    )
    op.create_index(op.f("ix_fills_order_id"), "fills", ["order_id"], unique=False)
    op.create_table(
        "order_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("group_id", sa.BigInteger(), nullable=False),
        sa.Column("order_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("what", sa.String(length=20), nullable=False),
        sa.Column("detail", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["group_id"], ["order_groups.id"], name=op.f("fk_order_events_group_id_order_groups")
        ),
        sa.ForeignKeyConstraint(
            ["order_id"], ["orders.id"], name=op.f("fk_order_events_order_id_orders")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_order_events")),
    )
    op.create_index(op.f("ix_order_events_group_id"), "order_events", ["group_id"], unique=False)
    op.add_column("telegram_link", sa.Column("last_update_id", sa.BigInteger(), nullable=True))
    op.execute("""
        CREATE FUNCTION reject_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; END $$""")
    op.execute("""
        CREATE TRIGGER order_events_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON order_events
        FOR EACH STATEMENT EXECUTE FUNCTION reject_change()""")


def downgrade() -> None:
    op.drop_column("telegram_link", "last_update_id")
    op.drop_index(op.f("ix_order_events_group_id"), table_name="order_events")
    op.drop_table("order_events")
    op.drop_index(op.f("ix_fills_order_id"), table_name="fills")
    op.drop_table("fills")
    op.drop_index(
        "uq_orders_one_active",
        table_name="orders",
        postgresql_where=sa.text("state IN ('submitting', 'unknown', 'open', 'partial')"),
    )
    op.drop_index(op.f("ix_orders_leg_id"), table_name="orders")
    op.drop_index(
        "ix_orders_active",
        table_name="orders",
        postgresql_where=sa.text("state IN ('submitting', 'unknown', 'open', 'partial')"),
    )
    op.drop_table("orders")
    op.drop_table("order_legs")
    op.drop_index(
        "ix_positions_open", table_name="positions", postgresql_where=sa.text("quantity <> 0")
    )
    op.drop_table("positions")
    op.drop_index(
        "uq_order_groups_one_exit",
        table_name="order_groups",
        postgresql_where=sa.text("purpose = 'exit' AND state IN ('queued', 'working')"),
    )
    op.drop_index(op.f("ix_order_groups_trade_id"), table_name="order_groups")
    op.drop_index(
        "ix_order_groups_queue",
        table_name="order_groups",
        postgresql_where=sa.text("state IN ('queued', 'working')"),
    )
    op.drop_table("order_groups")
    op.drop_index(
        "ix_trades_open", table_name="trades", postgresql_where=sa.text("closed_at IS NULL")
    )
    op.drop_index("ix_trades_closed", table_name="trades")
    op.drop_table("trades")
    op.drop_table("risk_snapshots")
    op.drop_table("risk_limits")
    op.drop_index(op.f("ix_paper_orders_account_id"), table_name="paper_orders")
    op.drop_table("paper_orders")
    op.drop_index(
        "ix_halts_active", table_name="halts", postgresql_where=sa.text("cleared_at IS NULL")
    )
    op.drop_table("halts")
    op.drop_table("account_problems")
    op.drop_table("broker_accounts")
    op.execute("DROP FUNCTION reject_change")
