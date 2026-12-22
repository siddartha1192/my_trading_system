"""risk reports"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

_MONEY = sa.Numeric(precision=24, scale=8)


def upgrade() -> None:
    op.add_column("positions", sa.Column("spot", _MONEY, nullable=True))
    op.add_column("broker_accounts", sa.Column("reported_day", sa.Date(), nullable=True))
    op.create_table(
        "exposure_snapshots",
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delta", _MONEY, nullable=False),
        sa.Column("gamma", _MONEY, nullable=False),
        sa.Column("theta", _MONEY, nullable=False),
        sa.Column("vega", _MONEY, nullable=False),
        sa.Column("gross", _MONEY, nullable=False),
        sa.Column("worst", _MONEY, nullable=False),
        sa.Column("loss_99", _MONEY, nullable=True),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["broker_accounts.id"],
            name=op.f("fk_exposure_snapshots_account_id_broker_accounts"),
        ),
        sa.PrimaryKeyConstraint("account_id", "at", name=op.f("pk_exposure_snapshots")),
    )
    op.create_table(
        "underlying_closes",
        sa.Column("market", sa.String(length=10), nullable=False),
        sa.Column("underlying", sa.String(length=40), nullable=False),
        sa.Column("days", postgresql.ARRAY(sa.Date()), nullable=False),
        sa.Column("closes", postgresql.ARRAY(sa.Double()), nullable=False),
        sa.Column("tried_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("market", "underlying", name=op.f("pk_underlying_closes")),
    )


def downgrade() -> None:
    op.drop_table("underlying_closes")
    op.drop_table("exposure_snapshots")
    op.drop_column("broker_accounts", "reported_day")
    op.drop_column("positions", "spot")
