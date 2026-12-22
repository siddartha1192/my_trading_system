"""signals and live accounts"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

_NOW = sa.text("now()")


def _moment(name: str, *, nullable: bool = False, **more: object) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, **more)


def upgrade() -> None:
    op.drop_constraint(op.f("ck_broker_accounts_no_real_money"), "broker_accounts")
    op.create_check_constraint(
        op.f("ck_broker_accounts_kind"),
        "broker_accounts",
        "(kind = 'paper') OR (kind IN ('delta_testnet', 'delta_live') AND market = 'crypto')"
        " OR (kind = 'fyers_live' AND market = 'india')",
    )
    op.drop_constraint(op.f("ck_broker_accounts_keys"), "broker_accounts")
    op.create_check_constraint(
        op.f("ck_broker_accounts_keys"),
        "broker_accounts",
        "(kind IN ('paper', 'fyers_live')) = (api_key_encrypted IS NULL) AND"
        " (kind IN ('paper', 'fyers_live')) = (api_secret_encrypted IS NULL)",
    )
    op.create_index(
        "uq_broker_accounts_one_fyers",
        "broker_accounts",
        ["kind"],
        unique=True,
        postgresql_where=sa.text("kind = 'fyers_live'"),
    )
    op.add_column("risk_limits", sa.Column("max_lots", sa.Integer(), nullable=True))
    op.add_column("contract_specs", sa.Column("max_order", sa.Numeric(20, 8), nullable=True))

    op.create_table(
        "signals",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("name", sa.String(60), nullable=False),
        sa.Column("tag", sa.String(40), nullable=False),
        sa.Column("market", sa.String(10), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("token_encrypted", sa.LargeBinary(), nullable=False),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("on_long", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("on_short", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("stop_pct", sa.Numeric(7, 3), nullable=True),
        sa.Column("entries_from", sa.Time(), nullable=False),
        sa.Column("entries_until", sa.Time(), nullable=False),
        sa.Column("close_at", sa.Time(), nullable=True),
        sa.Column("max_age_seconds", sa.SmallInteger(), nullable=False),
        sa.Column("max_trades_per_day", sa.SmallInteger(), nullable=False),
        sa.Column("any_sender", sa.Boolean(), nullable=False),
        sa.Column("is_on", sa.Boolean(), nullable=False),
        sa.Column("chart", sa.String(5), nullable=True),
        _moment("last_sent", nullable=True),
        sa.Column("created_by", sa.String(320), nullable=False),
        _moment("created_at", server_default=_NOW),
        _moment("removed_at", nullable=True),
        sa.CheckConstraint("mode IN ('position', 'orders')", name=op.f("ck_signals_mode")),
        sa.CheckConstraint(
            "(mode = 'orders') = (on_long IS NULL AND on_short IS NULL)",
            name=op.f("ck_signals_has_a_side"),
        ),
        sa.CheckConstraint("entries_from < entries_until", name=op.f("ck_signals_hours")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_signals")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_signals_token_hash")),
    )
    op.create_table(
        "webhook_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("signal_id", sa.BigInteger(), nullable=False),
        _moment("received_at"),
        sa.Column("sender", sa.String(320), nullable=False),
        sa.Column("source", sa.String(12), nullable=False),
        sa.Column("body", sa.String(), nullable=False),
        sa.Column("digest", sa.LargeBinary(), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("meaning", sa.String(), nullable=True),
        sa.Column("outcome", sa.String(), nullable=True),
        _moment("handled_at", nullable=True),
        sa.ForeignKeyConstraint(
            ["signal_id"], ["signals.id"], name=op.f("fk_webhook_events_signal_id_signals")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_webhook_events")),
    )
    op.create_index(
        "ix_webhook_events_new",
        "webhook_events",
        ["id"],
        postgresql_where=sa.text("state = 'new'"),
    )
    op.create_index("ix_webhook_events_signal", "webhook_events", ["signal_id", "id"])
    op.create_index("ix_webhook_events_digest", "webhook_events", ["signal_id", "digest"])
    op.create_table(
        "signal_accounts",
        sa.Column("signal_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("size_by", sa.String(10), nullable=False),
        sa.Column("size", sa.Numeric(20, 8), nullable=False),
        sa.Column("next", sa.String(5), nullable=True),
        sa.Column("next_event_id", sa.BigInteger(), nullable=True),
        sa.CheckConstraint(
            "size_by IN ('lots', 'capital', 'risk')", name=op.f("ck_signal_accounts_size_by")
        ),
        sa.CheckConstraint("size > 0", name=op.f("ck_signal_accounts_size")),
        sa.CheckConstraint(
            "(next IS NULL) = (next_event_id IS NULL)", name=op.f("ck_signal_accounts_next")
        ),
        sa.ForeignKeyConstraint(
            ["signal_id"], ["signals.id"], name=op.f("fk_signal_accounts_signal_id_signals")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_signal_accounts_account_id_broker_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["next_event_id"],
            ["webhook_events.id"],
            name=op.f("fk_signal_accounts_next_event_id_webhook_events"),
        ),
        sa.PrimaryKeyConstraint("signal_id", "account_id", name=op.f("pk_signal_accounts")),
    )

    op.add_column("auto_runs", sa.Column("signal_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f("fk_auto_runs_signal_id_signals"), "auto_runs", "signals", ["signal_id"], ["id"]
    )
    op.drop_index("uq_auto_runs_one_on", "auto_runs")
    op.create_index(
        "uq_auto_runs_one_on",
        "auto_runs",
        ["strategy_id", "account_id"],
        unique=True,
        postgresql_where=sa.text("is_on AND signal_id IS NULL"),
    )

    op.create_table(
        "signal_trades",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("signal_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("side", sa.String(6), nullable=False),
        sa.Column("trade_id", sa.BigInteger(), nullable=True),
        sa.Column("run_id", sa.BigInteger(), nullable=True),
        _moment("started_at"),
        _moment("ended_at", nullable=True),
        sa.Column("closing", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["signal_id"], ["signals.id"], name=op.f("fk_signal_trades_signal_id_signals")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_signal_trades_account_id_broker_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["trade_id"], ["trades.id"], name=op.f("fk_signal_trades_trade_id_trades")
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["auto_runs.id"],
            name=op.f("fk_signal_trades_run_id_auto_runs"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_signal_trades")),
    )
    op.create_index(
        "uq_signal_trades_one_open",
        "signal_trades",
        ["signal_id", "account_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL AND side <> 'orders'"),
    )
    op.create_index(
        "ix_signal_trades_open",
        "signal_trades",
        ["id"],
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_table(
        "signal_results",
        sa.Column("event_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("detail", sa.String(), nullable=False),
        sa.Column("signal_trade_id", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["webhook_events.id"],
            name=op.f("fk_signal_results_event_id_webhook_events"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_signal_results_account_id_broker_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["signal_trade_id"],
            ["signal_trades.id"],
            name=op.f("fk_signal_results_signal_trade_id_signal_trades"),
        ),
        sa.PrimaryKeyConstraint("event_id", "account_id", name=op.f("pk_signal_results")),
    )


def downgrade() -> None:
    """Fails while live accounts exist, so that none is left without its rules."""
    op.drop_table("signal_results")
    op.drop_table("signal_trades")
    op.drop_table("signal_accounts")
    op.drop_table("webhook_events")
    op.execute("DELETE FROM auto_runs WHERE signal_id IS NOT NULL")
    op.drop_index("uq_auto_runs_one_on", "auto_runs")
    op.create_index(
        "uq_auto_runs_one_on",
        "auto_runs",
        ["strategy_id", "account_id"],
        unique=True,
        postgresql_where=sa.text("is_on"),
    )
    op.drop_column("auto_runs", "signal_id")
    op.drop_table("signals")
    op.drop_column("contract_specs", "max_order")
    op.drop_column("risk_limits", "max_lots")
    op.drop_index("uq_broker_accounts_one_fyers", "broker_accounts")
    op.drop_constraint(op.f("ck_broker_accounts_keys"), "broker_accounts")
    op.create_check_constraint(
        op.f("ck_broker_accounts_keys"),
        "broker_accounts",
        "(kind = 'paper') = (api_key_encrypted IS NULL) AND"
        " (kind = 'paper') = (api_secret_encrypted IS NULL)",
    )
    op.drop_constraint(op.f("ck_broker_accounts_kind"), "broker_accounts")
    op.create_check_constraint(
        op.f("ck_broker_accounts_no_real_money"),
        "broker_accounts",
        "kind IN ('paper', 'delta_testnet')",
    )
