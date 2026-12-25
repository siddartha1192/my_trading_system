"""Intraday trades"""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, column in (("trades", "is_intraday"), ("risk_limits", "prefers_intraday")):
        op.add_column(
            table,
            sa.Column(column, sa.Boolean(), server_default=sa.text("false"), nullable=False),
        )


def downgrade() -> None:
    # The older version would close an intraday trade with a delivery order.
    held = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM trades WHERE is_intraday AND closed_at IS NULL")
    )
    if held:
        raise RuntimeError("Close all intraday trades first")
    op.drop_column("risk_limits", "prefers_intraday")
    op.drop_column("trades", "is_intraday")
