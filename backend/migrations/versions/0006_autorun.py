"""autorun"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auto_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("strategy_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("definition", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("tag", sa.String(length=40), nullable=False),
        sa.Column("max_loss", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("slippage_pct", sa.Double(), nullable=False),
        sa.Column("is_on", sa.Boolean(), nullable=False),
        sa.Column("considered", sa.Date(), nullable=True),
        sa.Column("started_by", sa.String(length=320), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("stopped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("problem", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_auto_runs_account_id_broker_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["strategy_id"],
            ["strategies.id"],
            name=op.f("fk_auto_runs_strategy_id_strategies"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_auto_runs")),
    )
    op.create_index(
        "uq_auto_runs_one_on",
        "auto_runs",
        ["strategy_id", "account_id"],
        unique=True,
        postgresql_where=sa.text("is_on"),
    )
    op.create_table(
        "auto_days",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("state", sa.String(length=10), nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("trade_id", sa.BigInteger(), nullable=True),
        sa.Column("spot", sa.Double(), nullable=True),
        sa.Column("entered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("exited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stop", sa.Double(), nullable=True),
        sa.Column("target", sa.Double(), nullable=True),
        sa.Column("peak", sa.Double(), nullable=False),
        sa.Column("worst", sa.Double(), nullable=False),
        sa.Column("net", sa.Numeric(precision=24, scale=8), nullable=True),
        sa.Column("fees", sa.Numeric(precision=24, scale=8), nullable=True),
        sa.Column("comparison", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("compare_tries", sa.SmallInteger(), nullable=False),
        sa.Column("compare_after", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["auto_runs.id"],
            name=op.f("fk_auto_days_run_id_auto_runs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trade_id"], ["trades.id"], name=op.f("fk_auto_days_trade_id_trades")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_auto_days")),
        sa.UniqueConstraint("run_id", "day", name=op.f("uq_auto_days_run_id")),
    )
    op.create_index(
        "ix_auto_days_unfinished",
        "auto_days",
        ["run_id"],
        unique=False,
        postgresql_where=sa.text("state IN ('entering', 'open', 'leaving')"),
    )
    op.create_table(
        "auto_legs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("day_id", sa.BigInteger(), nullable=False),
        sa.Column("leg", sa.SmallInteger(), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("side", sa.String(length=4), nullable=False),
        sa.Column("kind", sa.String(length=2), nullable=False),
        sa.Column("strike", sa.Double(), nullable=False),
        sa.Column("expiry", sa.Date(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lots", sa.Integer(), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=24, scale=8), nullable=False),
        sa.Column("units", sa.Double(), nullable=False),
        sa.Column("state", sa.String(length=10), nullable=False),
        sa.Column("entry_group_id", sa.BigInteger(), nullable=False),
        sa.Column("exit_group_id", sa.BigInteger(), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reentries", sa.SmallInteger(), nullable=False),
        sa.Column("waits", sa.Boolean(), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("opened_price", sa.Double(), nullable=True),
        sa.Column("stop", sa.Double(), nullable=True),
        sa.Column("target", sa.Double(), nullable=True),
        sa.Column("best", sa.Double(), nullable=True),
        sa.Column("last", sa.Double(), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_price", sa.Double(), nullable=True),
        sa.Column("reason", sa.String(length=20), nullable=True),
        sa.Column("fees", sa.Double(), nullable=False),
        sa.ForeignKeyConstraint(
            ["day_id"],
            ["auto_days.id"],
            name=op.f("fk_auto_legs_day_id_auto_days"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["entry_group_id"],
            ["order_groups.id"],
            name=op.f("fk_auto_legs_entry_group_id_order_groups"),
        ),
        sa.ForeignKeyConstraint(
            ["exit_group_id"],
            ["order_groups.id"],
            name=op.f("fk_auto_legs_exit_group_id_order_groups"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_auto_legs_instrument_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_auto_legs")),
    )
    op.create_index(op.f("ix_auto_legs_day_id"), "auto_legs", ["day_id"], unique=False)
    op.add_column(
        "order_groups",
        sa.Column("closes_all", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("order_groups", "closes_all")
    op.drop_index(op.f("ix_auto_legs_day_id"), table_name="auto_legs")
    op.drop_table("auto_legs")
    op.drop_index(
        "ix_auto_days_unfinished",
        table_name="auto_days",
        postgresql_where=sa.text("state IN ('entering', 'open', 'leaving')"),
    )
    op.drop_table("auto_days")
    op.drop_index("uq_auto_runs_one_on", table_name="auto_runs", postgresql_where=sa.text("is_on"))
    op.drop_table("auto_runs")
