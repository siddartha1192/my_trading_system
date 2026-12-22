"""market data"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
    op.create_table(
        "api_pace",
        sa.Column("broker", sa.String(length=10), nullable=False),
        sa.Column("next_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("day_count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("broker", name=op.f("pk_api_pace")),
    )
    op.create_table(
        "broker_connections",
        sa.Column("broker", sa.String(length=10), nullable=False),
        sa.Column("app_id", sa.String(length=40), nullable=False),
        sa.Column("secret_encrypted", sa.LargeBinary(), nullable=False),
        sa.Column("plan", sa.String(length=10), nullable=False),
        sa.Column("access_token_encrypted", sa.LargeBinary(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("login_state_hash", sa.LargeBinary(), nullable=True),
        sa.Column("login_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(access_token_encrypted IS NULL) = (token_expires_at IS NULL)",
            name=op.f("ck_broker_connections_token_expiry"),
        ),
        sa.PrimaryKeyConstraint("broker", name=op.f("pk_broker_connections")),
    )
    op.create_table(
        "candle_checks",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("instruments", sa.Integer(), nullable=False),
        sa.Column("compared", sa.Integer(), nullable=False),
        sa.Column("price_differs", sa.Integer(), nullable=False),
        sa.Column("volume_differs", sa.Integer(), nullable=False),
        sa.Column("missing", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("day", name=op.f("pk_candle_checks")),
    )
    op.create_table(
        "feed_status",
        sa.Column("broker", sa.String(length=10), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("detail", sa.String(), nullable=True),
        sa.Column("last_data_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("subscribed", sa.Integer(), nullable=False),
        sa.Column("left_out", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("broker", name=op.f("pk_feed_status")),
    )
    op.create_table(
        "candles_1m",
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("open", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("high", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("low", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("close", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("volume", sa.BigInteger(), nullable=False),
        sa.Column("oi", sa.BigInteger(), nullable=True),
        sa.Column("source", sa.String(length=7), nullable=False),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_candles_1m_instrument_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("instrument_id", "ts", name=op.f("pk_candles_1m")),
    )
    op.create_table(
        "history_jobs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("priority", sa.SmallInteger(), nullable=False),
        sa.Column("from_day", sa.Date(), nullable=False),
        sa.Column("to_day", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column(
            "run_after", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column("rows", sa.Integer(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("to_day >= from_day", name=op.f("ck_history_jobs_day_range")),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_history_jobs_instrument_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_history_jobs")),
    )
    op.create_index(
        "ix_history_jobs_queue", "history_jobs", ["status", "priority", "run_after"], unique=False
    )
    op.create_index(
        "uq_history_jobs_waiting_repair",
        "history_jobs",
        ["instrument_id"],
        unique=True,
        postgresql_where=sa.text("status = 'waiting' AND kind = 'repair'"),
    )
    op.create_table(
        "option_snapshots",
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("spot", sa.Numeric(precision=20, scale=8), nullable=True),
        sa.Column("ltp", sa.Numeric(precision=20, scale=8), nullable=True),
        sa.Column("bid", sa.Numeric(precision=20, scale=8), nullable=True),
        sa.Column("ask", sa.Numeric(precision=20, scale=8), nullable=True),
        sa.Column("volume", sa.BigInteger(), nullable=True),
        sa.Column("oi", sa.BigInteger(), nullable=True),
        sa.Column("iv", sa.Double(), nullable=True),
        sa.Column("delta", sa.Double(), nullable=True),
        sa.Column("gamma", sa.Double(), nullable=True),
        sa.Column("theta", sa.Double(), nullable=True),
        sa.Column("vega", sa.Double(), nullable=True),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_option_snapshots_instrument_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("instrument_id", "ts", name=op.f("pk_option_snapshots")),
    )
    op.create_index("ix_option_snapshots_ts", "option_snapshots", ["ts"], unique=False)
    op.create_table(
        "watched_instruments",
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "added_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_watched_instruments_instrument_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("instrument_id", name=op.f("pk_watched_instruments")),
    )

    # Stored in monthly pieces, compressed once they are unlikely to change.
    for name in ("candles_1m", "option_snapshots"):
        op.execute(f"""
            SELECT create_hypertable('{name}', by_range('ts', INTERVAL '1 month'),
                create_default_indexes => false)""")
        op.execute(f"""
            ALTER TABLE {name} SET (timescaledb.compress,
                timescaledb.compress_segmentby = 'instrument_id',
                timescaledb.compress_orderby = 'ts')""")
        op.execute(f"SELECT add_compression_policy('{name}', INTERVAL '45 days')")
    # The database keeps this up to date, so it always agrees with the one-minute candles.
    # Periods start at 09:15, 09:18 and so on, because 09:15 IST is 03:45 UTC.
    op.execute("""
        CREATE MATERIALIZED VIEW candles_3m
        WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
        SELECT instrument_id, time_bucket(INTERVAL '3 minutes', ts) AS ts,
            first(open, ts) AS open, max(high) AS high, min(low) AS low,
            last(close, ts) AS close, sum(volume)::bigint AS volume, last(oi, ts) AS oi
        FROM candles_1m GROUP BY instrument_id, time_bucket(INTERVAL '3 minutes', ts)
        WITH NO DATA""")
    # No start limit: a repair can change any day, and only changed periods are recalculated.
    op.execute("""
        SELECT add_continuous_aggregate_policy('candles_3m', start_offset => NULL,
            end_offset => INTERVAL '3 minutes', schedule_interval => INTERVAL '1 minute')""")


def downgrade() -> None:
    op.execute("DROP MATERIALIZED VIEW candles_3m")
    op.drop_table("watched_instruments")
    op.drop_index("ix_option_snapshots_ts", table_name="option_snapshots")
    op.drop_table("option_snapshots")
    op.drop_index(
        "uq_history_jobs_waiting_repair",
        table_name="history_jobs",
        postgresql_where=sa.text("status = 'waiting' AND kind = 'repair'"),
    )
    op.drop_index("ix_history_jobs_queue", table_name="history_jobs")
    op.drop_table("history_jobs")
    op.drop_table("candles_1m")
    op.drop_table("feed_status")
    op.drop_table("candle_checks")
    op.drop_table("broker_connections")
    op.drop_table("api_pace")
