"""Company figures for the scanner, and which match comes first"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

_MOMENT = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "company_facts",
        sa.Column("instrument_id", sa.BigInteger(), primary_key=True),
        sa.Column("source", sa.String(10), primary_key=True),
        sa.Column("seen_on", sa.Date(), primary_key=True),
        sa.Column("checked_on", sa.Date(), nullable=False),
        sa.Column("sector", sa.String(120), nullable=True),
        sa.Column("accounts", sa.String(10), nullable=True),
        sa.Column("facts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"]),
    )
    op.create_table(
        "company_checks",
        sa.Column("instrument_id", sa.BigInteger(), primary_key=True),
        sa.Column("tried_at", _MOMENT, nullable=False),
        sa.Column("problem", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"]),
    )
    op.create_table(
        "company_link",
        sa.Column("id", sa.SmallInteger(), primary_key=True, autoincrement=False),
        sa.Column("token_encrypted", sa.LargeBinary(), nullable=False),
        sa.Column("saved_at", _MOMENT, server_default=sa.func.now(), nullable=False),
        sa.Column("problem", sa.String(), nullable=True),
    )
    op.add_column("scan_matches", sa.Column("score", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("scan_matches", "score")
    op.drop_table("company_link")
    op.drop_table("company_checks")
    op.drop_table("company_facts")
