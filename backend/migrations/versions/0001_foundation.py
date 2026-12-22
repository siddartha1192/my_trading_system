"""foundation"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("actor", sa.String(length=320), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("detail", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
    )
    op.create_index(op.f("ix_audit_log_at"), "audit_log", ["at"], unique=False)
    op.execute("""
        CREATE FUNCTION reject_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'audit_log is append-only'; END $$""")
    op.execute("""
        CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_log
        FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_change()""")
    op.create_table(
        "instrument_syncs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("market", sa.String(length=10), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("stats", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instrument_syncs")),
    )
    op.create_index(
        "ix_instrument_syncs_latest", "instrument_syncs", ["market", "started_at"], unique=False
    )
    op.create_table(
        "instruments",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("key", sa.String(length=80), nullable=False),
        sa.Column("market", sa.String(length=10), nullable=False),
        sa.Column("exchange", sa.String(length=10), nullable=False),
        sa.Column("kind", sa.String(length=5), nullable=False),
        sa.Column("underlying", sa.String(length=40), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("expiry", sa.Date(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("strike", sa.Numeric(precision=20, scale=8), nullable=True),
        sa.Column("option_type", sa.String(length=2), nullable=True),
        sa.Column("isin", sa.String(length=12), nullable=True),
        sa.Column("trading_session", sa.String(length=64), nullable=True),
        sa.Column("search_text", sa.String(length=300), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "(kind = 'OPT') = (strike IS NOT NULL AND option_type IS NOT NULL)",
            name=op.f("ck_instruments_option_terms"),
        ),
        sa.CheckConstraint(
            "(kind IN ('FUT', 'OPT')) = (expires_at IS NOT NULL)",
            name=op.f("ck_instruments_expiry_terms"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instruments")),
        sa.UniqueConstraint("key", name=op.f("uq_instruments_key")),
    )
    op.create_index(
        "ix_instruments_chain", "instruments", ["underlying", "expiry", "strike"], unique=False
    )
    op.create_index(
        "ix_instruments_search",
        "instruments",
        ["search_text"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"search_text": "gin_trgm_ops"},
    )
    op.create_table(
        "users",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("totp_secret_encrypted", sa.LargeBinary(), nullable=False),
        sa.Column("totp_last_step", sa.BigInteger(), nullable=False),
        sa.Column("failed_logins", sa.Integer(), nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("email = lower(email)", name=op.f("ck_users_email_lowercase")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("email", name=op.f("uq_users_email")),
    )
    op.create_table(
        "broker_symbols",
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("broker", sa.String(length=10), nullable=False),
        sa.Column("exchange", sa.String(length=10), nullable=False),
        sa.Column("symbol", sa.String(length=80), nullable=False),
        sa.Column("token", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("conflict", sa.String(length=300), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(status = 'conflict') = (conflict IS NOT NULL)",
            name=op.f("ck_broker_symbols_conflict_reason"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_broker_symbols_instrument_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("instrument_id", "broker", name=op.f("pk_broker_symbols")),
    )
    op.create_index(
        "ix_broker_symbols_status", "broker_symbols", ["broker", "status"], unique=False
    )
    op.create_index(
        "uq_broker_symbols_live_symbol",
        "broker_symbols",
        ["broker", "exchange", "symbol"],
        unique=True,
        postgresql_where=sa.text("status = 'ok'"),
    )
    op.create_table(
        "contract_specs",
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=True),
        sa.Column("lot_size", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("tick_size", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("contract_value", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.CheckConstraint(
            "lot_size > 0 AND tick_size > 0 AND contract_value > 0",
            name=op.f("ck_contract_specs_positive"),
        ),
        sa.CheckConstraint("valid_to > valid_from", name=op.f("ck_contract_specs_valid_range")),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_contract_specs_instrument_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("instrument_id", "valid_from", name=op.f("pk_contract_specs")),
    )
    op.create_index(
        "uq_contract_specs_current",
        "contract_specs",
        ["instrument_id"],
        unique=True,
        postgresql_where=sa.text("valid_to IS NULL"),
    )
    op.create_table(
        "user_sessions",
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_user_sessions_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("token_hash", name=op.f("pk_user_sessions")),
    )
    op.create_index(op.f("ix_user_sessions_user_id"), "user_sessions", ["user_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_user_sessions_user_id"), table_name="user_sessions")
    op.drop_table("user_sessions")
    op.drop_index(
        "uq_contract_specs_current",
        table_name="contract_specs",
        postgresql_where=sa.text("valid_to IS NULL"),
    )
    op.drop_table("contract_specs")
    op.drop_index(
        "uq_broker_symbols_live_symbol",
        table_name="broker_symbols",
        postgresql_where=sa.text("status = 'ok'"),
    )
    op.drop_index("ix_broker_symbols_status", table_name="broker_symbols")
    op.drop_table("broker_symbols")
    op.drop_table("users")
    op.drop_index(
        "ix_instruments_search",
        table_name="instruments",
        postgresql_using="gin",
        postgresql_ops={"search_text": "gin_trgm_ops"},
    )
    op.drop_index("ix_instruments_chain", table_name="instruments")
    op.drop_table("instruments")
    op.drop_index("ix_instrument_syncs_latest", table_name="instrument_syncs")
    op.drop_table("instrument_syncs")
    op.drop_index(op.f("ix_audit_log_at"), table_name="audit_log")
    op.drop_table("audit_log")
    op.execute("DROP FUNCTION reject_audit_change")
