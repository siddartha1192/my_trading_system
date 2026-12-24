"""Prices of open trades from the live feed

This and the background downloads of the simulator were once both number 0013, and this one
followed 0012 directly. A database that says 0013 can have either one, and the entries that
wait at a price may be missing too, so this adds whichever part is missing.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

_MOMENT = sa.DateTime(timezone=True)
_PRICE = sa.Numeric(precision=20, scale=8)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("live_quotes"):
        _add_live_quotes()
    if not _has(inspector, "lab_live", "waiting"):  # as in 0012_waiting_entries.py
        op.add_column(
            "lab_live",
            sa.Column("waiting", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        )
    if not _has(inspector, "simulator_loads", "is_background"):  # as in 0013
        op.add_column(
            "simulator_loads",
            sa.Column("is_background", sa.Boolean(), server_default=sa.false(), nullable=False),
        )


def _has(inspector: sa.Inspector, table: str, name: str) -> bool:
    return name in {column["name"] for column in inspector.get_columns(table)}


def _add_live_quotes() -> None:
    op.create_table(
        "live_quotes",
        sa.Column("symbol", sa.String(length=80), nullable=False),
        sa.Column("wanted_at", _MOMENT, nullable=False),
        sa.Column("since", _MOMENT, nullable=False),
        sa.Column("price", _PRICE, nullable=True),
        sa.Column("bid", _PRICE, nullable=True),
        sa.Column("ask", _PRICE, nullable=True),
        sa.Column("volume", sa.BigInteger(), nullable=True),
        sa.Column("heard_at", _MOMENT, nullable=True),
        sa.Column("confirmed_at", _MOMENT, nullable=True),
        sa.PrimaryKeyConstraint("symbol", name=op.f("pk_live_quotes")),
    )
    op.add_column("feed_status", sa.Column("quotes_at", _MOMENT, nullable=True))


def downgrade() -> None:
    op.drop_column("feed_status", "quotes_at")
    op.drop_table("live_quotes")
