"""strategy lab"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "signals",
        sa.Column("source", sa.String(12), server_default="tradingview", nullable=False),
    )
    op.create_table(
        "ai_settings",
        sa.Column("id", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("key_encrypted", sa.LargeBinary(), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("model_name", sa.String(length=100), nullable=False),
        sa.Column("saved_by", sa.String(length=320), nullable=False),
        sa.Column(
            "saved_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_ai_settings_one_row")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_settings")),
    )
    op.create_table(
        "lab_candles",
        sa.Column("source", sa.String(length=10), nullable=False),
        sa.Column("symbol", sa.String(length=60), nullable=False),
        sa.Column("minutes", sa.SmallInteger(), nullable=False),
        sa.Column("first_day", sa.Date(), nullable=False),
        sa.Column("last_day", sa.Date(), nullable=False),
        sa.Column("rows", sa.LargeBinary(), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "source", "symbol", "minutes", "first_day", name=op.f("pk_lab_candles")
        ),
    )
    op.create_table(
        "lab_strategies",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("created_by", sa.String(length=320), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lab_strategies")),
    )
    op.create_table(
        "lab_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("strategy_id", sa.BigInteger(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("origin", sa.String(length=10), nullable=False),
        sa.Column("code", sa.String(), nullable=False),
        sa.Column("inputs", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("notes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["strategy_id"],
            ["lab_strategies.id"],
            name=op.f("fk_lab_versions_strategy_id_lab_strategies"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lab_versions")),
        sa.UniqueConstraint("strategy_id", "number", name=op.f("uq_lab_versions_strategy_id")),
    )
    op.create_table(
        "lab_live",
        sa.Column("signal_id", sa.BigInteger(), nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("settings", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("since", sa.Date(), nullable=False),
        sa.Column("last_bar", sa.DateTime(timezone=True), nullable=True),
        sa.Column("wants", sa.SmallInteger(), nullable=True),
        sa.Column(
            "held", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True
        ),
        sa.Column("problem", sa.String(), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["signal_id"], ["signals.id"], name=op.f("fk_lab_live_signal_id_signals")
        ),
        sa.ForeignKeyConstraint(
            ["version_id"], ["lab_versions.id"], name=op.f("fk_lab_live_version_id_lab_versions")
        ),
        sa.PrimaryKeyConstraint("signal_id", name=op.f("pk_lab_live")),
    )
    op.create_table(
        "lab_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("strategy_id", sa.BigInteger(), nullable=False),
        sa.Column("role", sa.String(length=4), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=True),
        sa.Column("state", sa.String(length=10), nullable=False),
        sa.Column("doing", sa.String(length=200), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=True),
        sa.Column("option_strategy_id", sa.BigInteger(), nullable=True),
        sa.Column("tokens_in", sa.Integer(), nullable=False),
        sa.Column("tokens_out", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["option_strategy_id"],
            ["strategies.id"],
            name=op.f("fk_lab_messages_option_strategy_id_strategies"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["strategy_id"],
            ["lab_strategies.id"],
            name=op.f("fk_lab_messages_strategy_id_lab_strategies"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["lab_versions.id"],
            name=op.f("fk_lab_messages_version_id_lab_versions"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lab_messages")),
    )
    op.create_index("ix_lab_messages_state", "lab_messages", ["state", "id"], unique=False)
    op.create_index("ix_lab_messages_strategy", "lab_messages", ["strategy_id", "id"], unique=False)
    op.create_table(
        "lab_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("settings", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("progress", sa.SmallInteger(), nullable=False),
        sa.Column("doing", sa.String(length=200), nullable=True),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('test', 'search')", name=op.f("ck_lab_runs_kind")),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["lab_versions.id"],
            name=op.f("fk_lab_runs_version_id_lab_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lab_runs")),
    )
    op.create_index("ix_lab_runs_status", "lab_runs", ["status", "id"], unique=False)
    op.create_index("ix_lab_runs_version", "lab_runs", ["version_id", "id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_lab_runs_version", table_name="lab_runs")
    op.drop_index("ix_lab_runs_status", table_name="lab_runs")
    op.drop_table("lab_runs")
    op.drop_index("ix_lab_messages_strategy", table_name="lab_messages")
    op.drop_index("ix_lab_messages_state", table_name="lab_messages")
    op.drop_table("lab_messages")
    op.drop_table("lab_live")
    op.drop_table("lab_versions")
    op.drop_table("lab_strategies")
    op.drop_table("lab_candles")
    op.drop_table("ai_settings")
    op.drop_column("signals", "source")
