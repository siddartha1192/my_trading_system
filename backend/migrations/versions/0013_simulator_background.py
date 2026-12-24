"""Downloads of the simulator that nobody waits for yet"""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012_waiting"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "simulator_loads",
        sa.Column("is_background", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("simulator_loads", "is_background")
