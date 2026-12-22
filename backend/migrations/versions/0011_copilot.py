"""AI co-pilot"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

_MOMENT = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "copilot_settings",
        sa.Column("id", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("is_on", sa.Boolean(), nullable=False),
        sa.Column("agreed_by", sa.String(length=320), nullable=False),
        sa.Column("agreed_at", _MOMENT, nullable=False),
        sa.Column("daily_tokens", sa.Integer(), nullable=False),
        sa.Column("brief_on", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_copilot_settings")),
    )
    op.create_table(
        "copilot_chats",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("owner", sa.String(length=320), nullable=False),
        sa.Column("title", sa.String(length=80), nullable=False),
        sa.Column("brief_day", sa.Date(), nullable=True),
        sa.Column(
            "created_at",
            _MOMENT,
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("removed_at", _MOMENT, nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_copilot_chats")),
        sa.UniqueConstraint("brief_day", name=op.f("uq_copilot_chats_brief_day")),
    )
    op.create_index("ix_copilot_chats_owner", "copilot_chats", ["owner", "id"])
    op.create_table(
        "copilot_questions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
        sa.Column("page", sa.String(length=300), nullable=True),
        sa.Column("state", sa.String(length=10), nullable=False),
        sa.Column("doing", sa.String(length=200), nullable=True),
        sa.Column("answer", sa.String(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("looked_at", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("unchecked", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column("tokens_in", sa.Integer(), nullable=False),
        sa.Column("tokens_out", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            _MOMENT,
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", _MOMENT, nullable=True),
        sa.ForeignKeyConstraint(
            ["chat_id"],
            ["copilot_chats.id"],
            name=op.f("fk_copilot_questions_chat_id_copilot_chats"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_copilot_questions")),
    )
    op.create_index("ix_copilot_questions_state", "copilot_questions", ["state", "id"])
    op.create_index("ix_copilot_questions_chat", "copilot_questions", ["chat_id", "id"])
    op.create_index("ix_copilot_questions_created_at", "copilot_questions", ["created_at"])
    op.create_table(
        "copilot_drafts",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("question_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("body", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("preview", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            _MOMENT,
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("group_id", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(
            ["question_id"],
            ["copilot_questions.id"],
            name=op.f("fk_copilot_drafts_question_id_copilot_questions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["order_groups.id"],
            name=op.f("fk_copilot_drafts_group_id_order_groups"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_copilot_drafts")),
    )
    op.create_index("ix_copilot_drafts_question", "copilot_drafts", ["question_id"])


def downgrade() -> None:
    op.drop_table("copilot_drafts")
    op.drop_table("copilot_questions")
    op.drop_table("copilot_chats")
    op.drop_table("copilot_settings")
