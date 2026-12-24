"""Open interest: why a strategy traded, and indices to be told about"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

_JSON = postgresql.JSONB(astext_type=sa.Text())
_MOMENT = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("auto_days", sa.Column("signal", _JSON, nullable=True))
    op.create_table(
        "oi_watches",
        sa.Column("underlying", sa.String(20), primary_key=True),
        sa.Column("start", sa.Time(), nullable=False),
        sa.Column("rule", _JSON, nullable=False),
        sa.Column("created_by", sa.String(320), nullable=False),
        sa.Column("created_at", _MOMENT, server_default=sa.func.now(), nullable=False),
        sa.Column("decided_on", sa.Date(), nullable=True),
        sa.Column("outcome", _JSON, nullable=True),
        sa.Column("problem", sa.String(), nullable=True),
        sa.Column("seen_at", _MOMENT, nullable=True),
    )


def downgrade() -> None:
    op.drop_table("oi_watches")
    op.drop_column("auto_days", "signal")
