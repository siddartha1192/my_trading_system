"""Prices of open trades from the live feed"""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

_MOMENT = sa.DateTime(timezone=True)
_PRICE = sa.Numeric(precision=20, scale=8)


def upgrade() -> None:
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
